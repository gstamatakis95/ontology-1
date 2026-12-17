"""Change alerts: tell the right person when something they rely on stops being true (routes under /ui/team/alerts).

Three things raise an alert:

  contradiction  a fact was retired because a newer source denies or replaces it, or two sources disagree and
                 nobody can order them (an open `contradiction` review item that needs a decision);
  expiry         a fact's stated end (`valid_to`) has passed, or will pass within a person's notice period;
  change         something about an entity a person watches changed: a value was replaced, corrected, added or
                 withdrawn, or the entity was renamed, moved to another class or merged.

Who is told:

  watchers       people who watch the entity, its class, the property or the fact itself. A watch can cover
                 everything, only key details (single-valued properties such as the plan or the owner) or a list
                 of properties the person picked;
  reviewers      whoever confirmed or edited the fact that ended, whoever has it (or its entity) assigned, and, for
                 contradictions and expiry, the owner of the entity's class. Each of the three can be switched off.

Nobody is told about their own change. Every alert says why the person got it.

How changes are found. Nothing in the write path knows about alerts. `scan()` reads the append-only `versions`
table from where the last scan stopped and compares each new version of a fact or an entity with the one before
it; that is the whole event source, so a change made by an agent run, a person, a cascade or a script is seen the
same way. Open contradictions and end dates are states, not events, so they are checked on every scan. A scan is
idempotent (one alert per person and event, by a unique key) and runs when someone's workbench asks for their
alert count, on `POST /ui/team/alerts/scan`, or from `ontosvc alerts`. No model is called.

An alert is delivered twice: as a row here (what changed, before and after, the quote, why you) and as an in-app
notification of the team module, so the bell and the inbox count it. The notification holds the read state.
"""
from __future__ import annotations

import datetime as dt
import threading
from collections import Counter, defaultdict
from typing import Any
from urllib.parse import unquote

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import bitemporal as bt
from . import contradiction as C
from . import store as S
from . import team as T
from .service import Service
from .text import new_id

J = sa.JSON
watches = S._t("alert_watches", S._id(), sa.Column("member", sa.String(200), index=True), sa.Column("target_kind", sa.String(12)),
               sa.Column("target_id", sa.String(40), index=True), sa.Column("scope", sa.String(8)),  # all | key | custom
               sa.Column("properties", J), sa.Column("kinds", J),  # custom scope: property ids; kinds: [] means every kind
               sa.Column("created_at", sa.String(40)), sa.UniqueConstraint("member", "target_id"))
alerts = S._t("alerts", S._id(), sa.Column("member", sa.String(200), index=True), sa.Column("kind", sa.String(14), index=True),
              sa.Column("event", sa.String(12)), sa.Column("title", sa.Text), sa.Column("fact_id", sa.String(40), index=True),
              sa.Column("other_fact_id", sa.String(40)), sa.Column("entity_id", sa.String(40), index=True),
              sa.Column("property_id", sa.String(40)), sa.Column("payload", J), sa.Column("why", J),
              sa.Column("dedupe", sa.String(200)), sa.Column("notification_id", sa.String(40)),
              sa.Column("state", sa.String(8), index=True),  # open | done
              sa.Column("snoozed_until", sa.String(40)), sa.Column("event_at", sa.String(40)), sa.Column("created_at", sa.String(40)),
              sa.Column("done_at", sa.String(40)), sa.UniqueConstraint("member", "dedupe"))
prefs = S._t("alert_prefs", sa.Column("member", sa.String(200), primary_key=True), sa.Column("reviewed", sa.Boolean),
             sa.Column("assigned", sa.Boolean), sa.Column("owned", sa.Boolean), sa.Column("soon_days", sa.Integer),
             sa.Column("updated_at", sa.String(40)))

KINDS = ("contradiction", "expiry", "change")
KIND_OF = {"retired": "contradiction", "conflict": "contradiction", "expired": "expiry", "expiring": "expiry",
           "replaced": "change", "ended": "change", "added": "change", "removed": "change", "corrected": "change",
           "restored": "change", "dated": "change", "renamed": "change", "retyped": "change", "merged": "change"}
ENDS_A_FACT = {"retired", "conflict", "expired", "expiring", "replaced", "ended", "removed"}  # reviewers hear about these
ENTITY_EVENTS = {"renamed", "retyped", "merged"}
DEFAULT_PREFS = {"reviewed": True, "assigned": True, "owned": True, "soon_days": 14}
MAX_SOON = 60
EXPIRED_REASON = "expired: its stated end date passed"
CURSOR = "alerts.cursor"
REASON_TEXT = {"denial": "A later source denies it", "replacement": "A later source says it was replaced",
               "single_valued": "A newer value took its place"}


class WatchIn(BaseModel):
    kind: str = Field(description="entity | class | property | fact")
    id: str
    scope: str = "all"  # all | key | custom
    properties: list[str] = Field(default_factory=list)
    kinds: list[str] = Field(default_factory=list)


class WatchPatch(BaseModel):
    scope: str | None = None
    properties: list[str] | None = None
    kinds: list[str] | None = None


class IdsIn(BaseModel):
    ids: list[str] | None = None


class StateIn(BaseModel):
    state: str  # open | done


class SnoozeIn(BaseModel):
    days: int = Field(1, ge=0, le=90)  # 0 wakes it up


class ExtendIn(BaseModel):
    valid_to: str | None = None  # a later day, or nothing: it holds until a source says otherwise


class PrefsIn(BaseModel):
    reviewed: bool | None = None
    assigned: bool | None = None
    owned: bool | None = None
    soon_days: int | None = Field(None, ge=0, le=MAX_SOON)


def _day(v: str) -> dt.date:
    return dt.date.fromisoformat(v[:10])


def _say_day(v: str | None) -> str:
    if not v:
        return ""
    d = _day(v)
    return f"{d.day} {d.strftime('%b %Y')}"


class Alerts:
    def __init__(self, svc: Service, team: T.Team | None = None):
        self.svc, self.st = svc, svc.store
        self.team = team or T.Team(svc)
        S.md.create_all(self.st.engine)
        self._lock = threading.Lock()
        self._seen: tuple[str, str] | None = None  # (newest version, day) at the end of the last scan

    # ---- lookups shared by one scan ------------------------------------------------------------------------
    def _ctx(self) -> dict[str, Any]:
        st = self.st
        ctx = self.team.ex._ctx()
        ctx["docs"] = {}
        ctx["members"] = set(self.team.names())
        ctx["watches"] = st.rows(watches)
        ctx["prefs"] = {p["member"]: p for p in st.rows(prefs)}
        ctx["tagged"] = {t["target_id"]: t for t in st.rows(S.review_tags, S.review_tags.c.tag.in_(["ACCEPTED", "REVIEWED"]))}
        ctx["assigned"] = defaultdict(set)
        for a in st.rows(T.assignments, T.assignments.c.status == "open"):
            ctx["assigned"][a["target_id"]].add(a["assignee"])
        ctx["owners"] = {o["target_id"]: o["owner"] for o in st.rows(T.owners)}
        return ctx

    def prefs_of(self, member: str, ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        row = (ctx["prefs"].get(member) if ctx else None) or (None if ctx else next(iter(self.st.rows(prefs, prefs.c.member == member)), None))
        return {k: (row[k] if row and row[k] is not None else v) for k, v in DEFAULT_PREFS.items()}

    def _class_path(self, cid: str | None, ctx: dict[str, Any]) -> list[str]:
        out, o = [], ctx["o"]
        while cid and cid in o.classes and cid not in out:
            out.append(cid)
            cid = o.classes[cid].parent
        return out

    def _is_key(self, pid: str | None, ctx: dict[str, Any]) -> bool:
        p = ctx["o"].properties.get(pid or "")
        return bool(p and p.cardinality == "one")

    def _card(self, a: dict[str, Any] | None, ctx: dict[str, Any]) -> dict[str, Any] | None:
        """One fact as an alert shows it: the triple, when it holds, and the words it rests on."""
        if a is None:
            return None
        f = self.team.ex._fact(a, ctx)
        value = f["object"]["name"] if f["object"] else ("" if f["value"] is None else str(f["value"]))
        card = {"id": a["id"], "subject": f["subject"], "object": f["object"], "property": f["property"]["label"], "value": value,
                "negated": a["assertion_status"] == "negated", "valid_from": a["valid_from"], "valid_to": a["valid_to"],
                "state": a["status"], "review": f["review"]}
        docs = ctx["docs"]
        for e in self.st.evidence_for(a["id"]):
            if e["doc_id"] not in docs:
                d = self.st.get(S.documents, e["doc_id"])
                docs[e["doc_id"]] = ((d["title"] or d["source_ref"]), (d["meta"] or {}).get("date") or d["created_at"]) if d else ("a source", "")
            title, date = docs[e["doc_id"]]
            if "quote" not in card or (date or "") > (card["quote"]["doc_date"] or ""):  # the most recent source that says it
                card["quote"] = {"text": e["quote"], "speaker": e["speaker"], "doc_id": e["doc_id"], "start": e["start"], "end": e["end"],
                                 "doc_title": title, "doc_date": date}
        return card

    @staticmethod
    def _val(card: dict[str, Any] | None) -> str:
        return "" if card is None else ("not " if card["negated"] else "") + card["value"]

    def _event(self, event: str, ctx: dict[str, Any], fact: dict[str, Any] | None = None, other: dict[str, Any] | None = None,
               entity_id: str | None = None, key: str = "", at: str | None = None, by: str | None = None, **more: Any) -> dict[str, Any]:
        before, after = self._card(fact, ctx), self._card(other, ctx)
        subj = (before or after or {}).get("subject")
        ent = self.team.ex._resolve(ctx["ents"], entity_id) if entity_id else None
        who = (subj or {}).get("name") or (ent or {}).get("name") or "Something"
        say = lambda c: "" if c is None else (f"{who} {c['property']} {c['value']}" if c["object"] else f"{who}: {c['property']} {c['value']}") + (  # noqa: E731
            " (denied)" if c["negated"] else "")
        end, days = _say_day((fact or {}).get("valid_to")), more.get("days", 0)
        title = {
            "retired": f"No longer true: {say(before)}",
            "conflict": f"Sources disagree: {say(before)}",
            "expired": f"Ended on {end}: {say(before)}",
            "expiring": f"Ends {'today' if days <= 0 else 'tomorrow' if days == 1 else f'in {days} days'}: {say(before)}",
            "replaced": f"Changed: {say(after)} (was {self._val(before)})",
            "ended": f"Ended on {end}: {say(before)}",
            "added": f"New: {say(before)}",
            "removed": f"Withdrawn: {say(before)}",
            "corrected": f"Corrected: {say(after)} (was {self._val(before)})",
            "restored": f"Current again: {say(before)}",
            "dated": f"Now ends on {end}: {say(before)}",
        }.get(event) or more.pop("title")
        return {"event": event, "kind": more.pop("kind", None) or KIND_OF[event], "title": title, "fact_id": fact["id"] if fact else None,
                "other_fact_id": other["id"] if other else None, "entity_id": (subj or {}).get("id") or (ent or {}).get("id") or entity_id,
                "object_id": ((before or after or {}).get("object") or {}).get("id"),
                "property_id": (fact or other or {}).get("property_id"), "dedupe": f"{event}:{key}", "at": at or S.now(), "by": by, "_fact": fact,
                "payload": {"before": before, "after": after, "entity": subj or ({"id": ent["id"], "name": ent["name"]} if ent else None), **more}}

    # ---- events from the version log -------------------------------------------------------------------------
    def _version_events(self, ctx: dict[str, Any], since: str | None = None) -> list[dict[str, Any]]:
        st, V = self.st, S.versions
        with st.raw_engine.connect() as c:
            newest = c.execute(sa.select(sa.func.max(V.c.tx_from))).scalar() or ""
            cursor = since if since is not None else st.kv_get(CURSOR)
            if cursor is None:  # the first scan ever: what is already there is the baseline, not news
                st.kv_set(CURSOR, newest)
                return []
            new = [dict(r._mapping) for r in c.execute(sa.select(V).where(V.c.kind.in_(["assertions", "entities"]), V.c.tx_from > cursor)
                                                       .order_by(V.c.tx_from, V.c.vid))]
            prev_ids = [v["prev_vid"] for v in new if v["prev_vid"]]
            prev: dict[str, dict[str, Any]] = {}
            for k in range(0, len(prev_ids), 400):
                prev.update({r.vid: dict(r._mapping) for r in c.execute(sa.select(V).where(V.c.vid.in_(prev_ids[k:k + 400])))})
        out: list[dict[str, Any]] = []
        if new:
            links = {l["b_id"]: l for l in C.links(st)}
            facts = {a["id"]: a for a in st.rows(S.assertions)}
            for v in new:
                p = prev.get(v["prev_vid"] or "")
                if not isinstance(v["data"], dict):
                    continue
                if v["kind"] == "entities":
                    out += self._entity_events(v, p, ctx)
                else:
                    out += self._fact_events(v, p, ctx, links, facts)
        if since is None and newest != cursor:
            st.kv_set(CURSOR, newest)
        return out

    def _fact_events(self, v: dict[str, Any], p: dict[str, Any] | None, ctx: dict[str, Any], links: dict[str, Any],
                     facts: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        d, pd = v["data"], (p["data"] if p and isinstance(p["data"], dict) else None)
        if d.get("property_id") not in ctx["o"].properties or d.get("assertion_status") not in ("asserted", "negated"):
            return []
        st_, was = d["status"], (pd or {}).get("status")
        by = v["author"] if v["author_kind"] == "human" else None
        mk = lambda event, **kw: [self._event(event, ctx, key=f"{d['id']}:{v['vid']}", at=v["tx_from"], by=by, **kw)]  # noqa: E731
        if st_ == "committed" and was not in ("committed", "superseded"):
            return mk("added", fact=d) if was in (None, "pending") else []
        if was == "committed" and st_ == "superseded":
            if v["reason"] == EXPIRED_REASON:
                return []  # raised by the sweep that closed it
            l = links.get(d["id"])
            if l is not None:
                return mk("retired", fact=d, other=facts.get(l["a_id"]), reason=l["reason"], detail=l["detail"], link_id=l["id"])
            same = [a for a in facts.values() if a["id"] != d["id"] and a["subject_id"] == d["subject_id"] and a["property_id"] == d["property_id"]]
            if "denied" in (v["reason"] or ""):
                neg = [a for a in same if a["assertion_status"] == "negated" and (a["object_id"], a["value_norm"]) == (d["object_id"], d["value_norm"])]
                return mk("retired", fact=d, other=max(neg, key=lambda a: a["created_at"]) if neg else None, reason="denial", detail="denied later")
            nxt = [a for a in same if a["assertion_status"] == "asserted" and a["status"] in ("committed", "superseded")
                   and a["valid_from"] and d["valid_to"] and a["valid_from"] >= d["valid_to"]
                   and (a["object_id"], a["value_norm"]) != (d["object_id"], d["value_norm"])]
            if nxt and ctx["o"].properties[d["property_id"]].cardinality == "one":
                return mk("replaced", fact=d, other=min(nxt, key=lambda a: a["valid_from"]))
            recent = bool(d["valid_to"]) and _day(d["valid_to"]) >= _day(v["tx_from"]) - dt.timedelta(days=7)
            return [self._event("ended", ctx, fact=d, key=f"{d['id']}:{d['valid_to']}", at=v["tx_from"], by=by,
                                kind="expiry" if recent else "change")]
        if was == "committed" and st_ in ("retracted", "rejected"):
            return mk("removed", fact=d, how="rejected" if st_ == "rejected" else "source deleted")
        if was == "superseded" and st_ == "committed":
            return mk("restored", fact=d)
        if was == "committed" and st_ == "committed":
            if any(d.get(k) != pd.get(k) for k in ("object_id", "value_norm", "property_id", "assertion_status")):  # type: ignore[union-attr]
                return mk("corrected", fact=pd, other=d)
            if d.get("valid_to") and d.get("valid_to") != pd.get("valid_to") and by:  # type: ignore[union-attr]
                return mk("dated", fact=d)
        return []

    def _entity_events(self, v: dict[str, Any], p: dict[str, Any] | None, ctx: dict[str, Any]) -> list[dict[str, Any]]:
        d, pd = v["data"], (p["data"] if p and isinstance(p["data"], dict) else None)
        if pd is None:
            return []
        o, by = ctx["o"], (v["author"] if v["author_kind"] == "human" else None)
        mk = lambda event, title, **kw: [self._event(event, ctx, entity_id=d["id"], key=f"{d['id']}:{v['vid']}", at=v["tx_from"],  # noqa: E731
                                                     by=by, title=title, **kw)]
        if d.get("status") == "merged" and pd.get("status") != "merged":
            into = self.team.ex._resolve(ctx["ents"], d.get("merged_into"))
            ev = mk("merged", f"{pd['name']} was merged into {into['name'] if into else 'another entity'}", was=pd["name"])
            ev[0]["watch_ids"] = {d["id"]}  # people who watched the name that went away
            return ev
        if d.get("name") != pd.get("name"):
            return mk("renamed", f"{pd['name']} is now called {d['name']}", was=pd["name"], now=d["name"])
        if d.get("class_id") != pd.get("class_id"):
            lab = lambda c: o.classes[c].label if c in o.classes else c  # noqa: E731
            return mk("retyped", f"{d['name']} moved from {lab(pd.get('class_id'))} to {lab(d.get('class_id'))}",
                      was=lab(pd.get("class_id")), now=lab(d.get("class_id")))
        return []

    # ---- states: open contradictions, end dates ---------------------------------------------------------------
    def _conflict_events(self, ctx: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for it in self.st.rows(S.review_items, S.review_items.c.kind == "contradiction", S.review_items.c.status == "open"):
            pair = (it["payload"] or {}).get("pair") or []
            new, old = (self.st.get(S.assertions, i) for i in (pair + [None, None])[:2])
            if old is None:
                continue
            out.append(self._event("conflict", ctx, fact=old, other=new, key=it["id"], at=it["created_at"], item_id=it["id"],
                                   reason=it["payload"].get("reason"), detail=it["payload"].get("detail"), note=it["payload"].get("note")))
        return out

    def _expiry_events(self, ctx: dict[str, Any], today: str | None = None) -> list[dict[str, Any]]:
        st, out = self.st, []
        today = today or bt.today()
        for a in st.rows(S.assertions, S.assertions.c.status == "committed", S.assertions.c.valid_to.isnot(None)):
            if a["property_id"] not in ctx["o"].properties:
                continue
            if a["valid_to"] <= today:
                # the graph still showed it as current: close it the way a replaced fact is closed, and say so
                with st.acting("agent", "alerts", EXPIRED_REASON):
                    st.update(S.assertions, S.assertions.c.id == a["id"], status="superseded")
                st.log_abox({"op": "supersede", "id": a["id"], "valid_to": a["valid_to"], "by": None, "reason": "expired"}, "agent", "alerts")
                out.append(self._event("expired", ctx, fact={**a, "status": "superseded"}, key=f"{a['id']}:{a['valid_to']}"))
            else:
                days = (_day(a["valid_to"]) - _day(today)).days
                if days <= MAX_SOON:
                    out.append(self._event("expiring", ctx, fact=a, key=f"{a['id']}:{a['valid_to']}", days=days))
        return out

    def _tidy(self, events: list[dict[str, Any]], ctx: dict[str, Any]) -> list[dict[str, Any]]:
        """One alert per thing that happened. A fact that arrives as the other half of a change, a denial or an open
        contradiction is not also "new"; a person's edit (the old fact rejected, a new one written) is one correction."""
        follow = {e["other_fact_id"] for e in events if e["event"] in ("replaced", "retired", "conflict") and e["other_fact_id"]}
        events = [e for e in events if not (e["event"] == "added" and e["fact_id"] in follow)]
        for new in [e for e in events if e["event"] == "added" and e["by"]]:
            old = next((e for e in events if e["event"] == "removed" and e["by"] == new["by"] and e["payload"].get("how") == "rejected"
                        and (e["entity_id"], e["property_id"]) == (new["entity_id"], new["property_id"])), None)
            if old is not None:
                fixed = self._event("corrected", ctx, fact=old["_fact"], other=new["_fact"], key=old["dedupe"].split(":", 1)[1], at=new["at"], by=new["by"])
                events = [fixed if e is old else e for e in events if e is not new]
        return events

    # ---- who hears about an event ----------------------------------------------------------------------------
    def audience(self, ev: dict[str, Any], ctx: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = defaultdict(list)
        o, pid, event = ctx["o"], ev["property_id"], ev["event"]
        ent = ctx["ents"].get(ev["entity_id"] or "")
        path = self._class_path(ent["class_id"] if ent else None, ctx)
        ent_ids = ev.get("watch_ids") or {ev["entity_id"]}
        state_event = event in ("conflict", "expiring", "expired")
        for w in ctx["watches"]:
            k, t = w["target_kind"], w["target_id"]
            hit = (k == "entity" and (t in ent_ids or (t == ev.get("object_id") and w["scope"] == "all" and event != "added"))) \
                or (k == "class" and t in path) or (k == "property" and t == pid) or (k == "fact" and t in (ev["fact_id"], ev["other_fact_id"]))
            if not hit or (w["kinds"] and ev["kind"] not in w["kinds"]):
                continue
            if not state_event and (w["created_at"] or "") > ev["at"]:
                continue  # it happened before they started watching
            if event not in ENTITY_EVENTS and k in ("entity", "class"):
                if (w["scope"] == "key" and not self._is_key(pid, ctx)) or (w["scope"] == "custom" and pid not in (w["properties"] or [])):
                    continue
            label = o.get(t).label if k in ("class", "property") and o.get(t) else (ent or {}).get("name") if k == "entity" else "this fact"
            if k == "entity" and t == ev.get("object_id") and t not in ent_ids:
                label = (ctx["ents"].get(t) or {}).get("name")
            out[w["member"]].append({"type": "watch", "watch_id": w["id"], "target_kind": k, "target_id": t,
                                     "text": f"You watch {label}" if k != "class" else f"You watch every {label}"})
        if event in ENDS_A_FACT:
            fid = ev["fact_id"] or ""
            tag = ctx["tagged"].get(fid)
            if tag and tag["by"]:
                out[tag["by"]].append({"type": "reviewed", "text": "You confirmed this fact" if tag["tag"] == "ACCEPTED" else "You edited this fact"})
            for who in ctx["assigned"].get(fid, set()) | ctx["assigned"].get(ev["entity_id"] or "", set()):
                out[who].append({"type": "assigned", "text": "It is assigned to you"})
            if ev["kind"] in ("contradiction", "expiry"):
                for cid in path:
                    if cid in ctx["owners"]:
                        out[ctx["owners"][cid]].append({"type": "owned", "text": f"You own {o.classes[cid].label}"})
                        break
        final = {}
        for m, why in out.items():
            if m not in ctx["members"] or m == ev["by"]:
                continue
            pf = self.prefs_of(m, ctx)
            why = [w for w in why if w["type"] == "watch" or pf[w["type"]]]
            if event == "expiring" and ev["payload"]["days"] > pf["soon_days"]:
                continue
            if why:
                final[m] = why
        return final

    def _deliver(self, events: list[dict[str, Any]], ctx: dict[str, Any]) -> Counter:
        st, made = self.st, Counter()
        todo = [(ev, m, why) for ev in events for m, why in self.audience(ev, ctx).items()]
        if not todo:
            return made
        have = set()
        keys = sorted({ev["dedupe"] for ev, _, _ in todo})
        for k in range(0, len(keys), 300):
            have |= {(a["member"], a["dedupe"]) for a in st.rows(alerts, alerts.c.dedupe.in_(keys[k:k + 300]))}
        for ev, m, why in todo:
            if (m, ev["dedupe"]) in have:
                continue
            have.add((m, ev["dedupe"]))
            aid = new_id("alr")
            nid = st.insert(T.notifications, member=m, kind="alert", text=ev["title"], link=f"#/alerts/{aid}", actor=ev["by"] or "Change alerts", read=False)
            st.insert(alerts, id=aid, member=m, kind=ev["kind"], event=ev["event"], title=ev["title"], fact_id=ev["fact_id"],
                      other_fact_id=ev["other_fact_id"], entity_id=ev["entity_id"], property_id=ev["property_id"],
                      payload={**ev["payload"], "by": ev["by"]}, why=why, dedupe=ev["dedupe"], notification_id=nid, state="open", event_at=ev["at"])
            made[ev["kind"]] += 1
        return made

    # ---- the scan ----------------------------------------------------------------------------------------------
    def _stamp(self) -> tuple[str, str]:
        with self.st.raw_engine.connect() as c:
            return (c.execute(sa.select(sa.func.max(S.versions.c.tx_from))).scalar() or "", bt.today()[:10])

    def scan(self, today: str | None = None, since: str | None = None, skip: tuple[str, ...] = (), force: bool = True) -> dict[str, Any]:
        """Find what changed since the last scan and tell the people concerned. `since` replays the version log from
        a past transaction time (alerts already raised are not raised again); `today` moves the clock for end dates."""
        if S.current_view() is not None:
            return {"skipped": "looking at the past"}
        with self._lock:
            if not force and self._seen == self._stamp():
                return {"skipped": "nothing new"}
            ctx = self._ctx()
            events = self._expiry_events(ctx, today)  # first: closing an expired fact writes a version the log pass then skips
            events += self._version_events(ctx, since)
            events += self._conflict_events(ctx)
            events = [e for e in self._tidy(events, ctx) if e["event"] not in skip]
            made = self._deliver(events, ctx) if ctx["members"] else Counter()
            self._seen = self._stamp()
            return {"events": len(events), "alerts": sum(made.values()), "by_kind": dict(made)}

    # ---- watches ----------------------------------------------------------------------------------------------
    def _target(self, kind: str, tid: str, ctx: dict[str, Any]) -> tuple[str, str]:
        o = ctx["o"]
        ok = (kind in ("class", "property") and o.get(tid) is not None) or (kind == "entity" and tid in ctx["ents"]) \
            or (kind == "fact" and self.st.get(S.assertions, tid) is not None)
        if not ok:
            raise KeyError(tid)
        return self.team._describe(kind, tid, ctx)

    def _key_props(self, kind: str, tid: str, ctx: dict[str, Any]) -> list[dict[str, Any]]:
        """Properties a watch on this entity or class can be narrowed to, the single-valued ones marked as key."""
        o = ctx["o"]
        cid = ctx["ents"][tid]["class_id"] if kind == "entity" and tid in ctx["ents"] else tid if kind == "class" else None
        path = set(self._class_path(cid, ctx))
        used = Counter()
        if kind == "entity":
            used = Counter(a["property_id"] for a in self.st.rows(S.assertions, S.assertions.c.subject_id == tid, S.assertions.c.status.in_(["committed", "superseded"])))
        out = [{"id": p.id, "label": p.label, "key": p.cardinality == "one", "facts": used.get(p.id, 0)}
               for p in o.properties.values() if p.status == "accepted" and (p.domain in path or used.get(p.id))]
        return sorted(out, key=lambda p: (not p["key"], -p["facts"], p["label"]))

    def watching(self, actor: str, kind: str, tid: str) -> dict[str, Any]:
        ctx = self.team.ex._ctx()
        if kind == "entity":
            e = self.team.ex._resolve(ctx["ents"], tid)
            tid = e["id"] if e else tid
        rows = self.st.rows(watches, watches.c.target_id == tid)
        mine = next((w for w in rows if w["member"] == actor), None)
        return {"watch": mine, "others": sorted(w["member"] for w in rows if w["member"] != actor),
                "properties": self._key_props(kind, tid, ctx) if kind in ("entity", "class") else [],
                "member": self.team.member(actor) is not None}

    def watch(self, actor: str, body: WatchIn) -> dict[str, Any]:
        if self.team.member(actor) is None:
            raise PermissionError("Choose who you are first: alerts are sent to a person on the team.")
        if body.kind not in ("entity", "class", "property", "fact") or body.scope not in ("all", "key", "custom"):
            raise ValueError("kind is entity, class, property or fact; scope is all, key or custom")
        ctx = self.team.ex._ctx()
        tid = body.id
        if body.kind == "entity":
            e = self.team.ex._resolve(ctx["ents"], tid)
            tid = e["id"] if e else tid
        label, _ = self._target(body.kind, tid, ctx)
        vals = {"scope": body.scope if body.kind in ("entity", "class") else "all", "properties": body.properties if body.scope == "custom" else [],
                "kinds": [k for k in body.kinds if k in KINDS]}
        old = self.st.rows(watches, watches.c.member == actor, watches.c.target_id == tid)
        if old:
            self.st.update(watches, watches.c.id == old[0]["id"], **vals)
            wid = old[0]["id"]
        else:
            wid = self.st.insert(watches, member=actor, target_kind=body.kind, target_id=tid, **vals)
            self.team.event("watch", actor, f"started watching “{label}”", self.team._describe(body.kind, tid, ctx)[1], tid)
        return {**self.st.get(watches, wid), "label": label}  # type: ignore[dict-item]

    def patch_watch(self, actor: str, wid: str, body: WatchPatch) -> dict[str, Any]:
        w = self.st.get(watches, wid)
        if w is None or w["member"] != actor:
            raise KeyError(wid)
        vals = {k: v for k, v in body.model_dump().items() if v is not None}
        if "scope" in vals and vals["scope"] not in ("all", "key", "custom"):
            raise ValueError("scope is all, key or custom")
        if vals.get("scope", w["scope"]) != "custom":
            vals["properties"] = []
        if "kinds" in vals:
            vals["kinds"] = [k for k in vals["kinds"] if k in KINDS]
        self.st.update(watches, watches.c.id == wid, **vals)
        return self.st.get(watches, wid)  # type: ignore[return-value]

    def unwatch(self, actor: str, wid: str) -> dict[str, Any]:
        w = self.st.get(watches, wid)
        if w is None or w["member"] != actor:
            raise KeyError(wid)
        self.st.delete(watches, watches.c.id == wid)
        return {"removed": wid}

    def my_watches(self, actor: str) -> list[dict[str, Any]]:
        ctx = self.team.ex._ctx()
        o, out = ctx["o"], []
        n = Counter()
        for a in self.st.rows(alerts, alerts.c.member == actor):
            for w in a["why"] or []:
                if w.get("watch_id"):
                    n[w["watch_id"]] += 1
        for w in self.st.rows(watches, watches.c.member == actor, order=watches.c.created_at.desc()):
            try:
                label, link = self._target(w["target_kind"], w["target_id"], ctx)
            except KeyError:
                label, link = "(no longer exists)", "#/alerts"
            hint = ""
            if w["target_kind"] == "entity":
                e = ctx["ents"].get(w["target_id"])
                hint = o.classes[e["class_id"]].label if e and e["class_id"] in o.classes else ""
            props = [o.properties[p].label for p in w["properties"] or [] if p in o.properties]
            out.append({**w, "label": label, "link": link, "hint": hint, "property_labels": props, "alerts": n[w["id"]]})
        return out

    # ---- a person's alerts -------------------------------------------------------------------------------------
    def _read_map(self, rows: list[dict[str, Any]]) -> dict[str, bool]:
        ids = [a["notification_id"] for a in rows if a["notification_id"]]
        out: dict[str, bool] = {}
        for k in range(0, len(ids), 400):
            out.update({n["id"]: bool(n["read"]) for n in self.st.rows(T.notifications, T.notifications.c.id.in_(ids[k:k + 400]))})
        return out

    def list(self, actor: str, kind: str = "", state: str = "open", entity_id: str = "", limit: int = 200) -> dict[str, Any]:
        st, now = self.st, S.now()
        rows = st.rows(alerts, alerts.c.member == actor, order=alerts.c.created_at.desc())
        read = self._read_map(rows)
        for a in rows:
            a["read"] = read.get(a["notification_id"], True)
            a["snoozed"] = bool(a["snoozed_until"] and a["snoozed_until"] > now)
        counts: dict[str, Any] = {"open": Counter(), "unread": 0, "done": 0, "snoozed": 0}
        for a in rows:
            if a["state"] == "done":
                counts["done"] += 1
            elif a["snoozed"]:
                counts["snoozed"] += 1
            else:
                counts["open"][a["kind"]] += 1
                counts["unread"] += not a["read"]
        counts["open"] = {"all": sum(counts["open"].values()), **{k: counts["open"].get(k, 0) for k in KINDS}}
        keep = lambda a: (a["state"] == "done") if state == "done" else a["snoozed"] if state == "snoozed" else (  # noqa: E731
            state == "all" or (a["state"] == "open" and not a["snoozed"]))
        items = [a for a in rows if keep(a) and (not kind or a["kind"] == kind) and (not entity_id or a["entity_id"] == entity_id)]
        return {"items": items[:limit], "total": len(items), "counts": counts, "watches": st.count(watches, watches.c.member == actor),
                "member": self.team.member(actor) is not None}

    def count(self, actor: str) -> dict[str, Any]:
        rows = [a for a in self.st.rows(alerts, alerts.c.member == actor, alerts.c.state == "open", order=alerts.c.created_at.desc())
                if not (a["snoozed_until"] and a["snoozed_until"] > S.now())]
        read = self._read_map(rows)
        unread = [a for a in rows if not read.get(a["notification_id"], True)]
        return {"open": len(rows), "unread": len(unread),
                "latest": [{"id": a["id"], "kind": a["kind"], "title": a["title"], "created_at": a["created_at"]} for a in unread[:5]]}

    def _mine(self, actor: str, aid: str) -> dict[str, Any]:
        a = self.st.get(alerts, aid)
        if a is None or a["member"] != actor:
            raise KeyError(aid)
        return a

    def mark_read(self, actor: str, ids: list[str] | None) -> dict[str, Any]:
        w = [alerts.c.member == actor]
        if ids:
            w.append(alerts.c.id.in_(ids))
        nids = [a["notification_id"] for a in self.st.rows(alerts, *w) if a["notification_id"]]
        n = 0
        for k in range(0, len(nids), 400):
            n += self.st.update(T.notifications, T.notifications.c.id.in_(nids[k:k + 400]) & (T.notifications.c.read == False), read=True)  # noqa: E712
        return {"read": n}

    def set_state(self, actor: str, aid: str, state: str) -> dict[str, Any]:
        if state not in ("open", "done"):
            raise ValueError("state is open or done")
        a = self._mine(actor, aid)
        self.st.update(alerts, alerts.c.id == aid, state=state, done_at=S.now() if state == "done" else None, snoozed_until=None)
        if state == "done":
            self.mark_read(actor, [a["id"]])
        return {"id": aid, "state": state}

    def done_all(self, actor: str, ids: list[str] | None) -> dict[str, Any]:
        w = [alerts.c.member == actor, alerts.c.state == "open"]
        if ids:
            w.append(alerts.c.id.in_(ids))
        self.mark_read(actor, ids)
        return {"done": self.st.update(alerts, sa.and_(*w), state="done", done_at=S.now())}

    def snooze(self, actor: str, aid: str, days: int) -> dict[str, Any]:
        self._mine(actor, aid)
        until = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days)).isoformat(timespec="milliseconds") if days else None
        self.st.update(alerts, alerts.c.id == aid, snoozed_until=until, state="open")
        if days:
            self.mark_read(actor, [aid])
        return {"id": aid, "snoozed_until": until}

    def extend(self, actor: str, aid: str, valid_to: str | None) -> dict[str, Any]:
        """The answer to an expiry alert when the fact still holds: move its end to a later day, or remove the end."""
        a = self._mine(actor, aid)
        m = self.team.member(actor)
        if m is None or T.RANK[m["role"]] < T.RANK["curator"]:
            raise PermissionError("Changing when a fact holds needs the curator role.")
        if a["event"] not in ("expired", "expiring", "ended") or not a["fact_id"]:
            raise ValueError("only a fact that ended or is about to end can be extended")
        st, f = self.st, self.st.get(S.assertions, a["fact_id"])
        if f is None or f["status"] not in ("committed", "superseded"):
            raise ValueError("this fact is no longer on record as it was")
        vt = bt.norm_time(valid_to)
        if vt and (vt <= bt.today() or (f["valid_from"] and vt <= f["valid_from"])):
            raise ValueError("the new end must be a day in the future")
        with st.acting("human", actor, "still holds: end " + (f"moved to {vt}" if vt else "removed")):
            st.update(S.assertions, S.assertions.c.id == f["id"], status="committed", valid_to=vt, locked=True)
        st.log_abox({"op": "reopen" if f["status"] == "superseded" else "edit", "id": f["id"], "valid_to": vt, "was": f["valid_to"]}, "human", actor)
        st.set_tag("assertion", f["id"], "REVIEWED", actor)
        self.set_state(actor, aid, "done")
        return {"fact_id": f["id"], "valid_to": vt}

    def get_prefs(self, actor: str) -> dict[str, Any]:
        return self.prefs_of(actor)

    def set_prefs(self, actor: str, body: PrefsIn) -> dict[str, Any]:
        vals = {k: v for k, v in body.model_dump().items() if v is not None}
        if self.st.rows(prefs, prefs.c.member == actor):
            self.st.update(prefs, prefs.c.member == actor, updated_at=S.now(), **vals)
        else:
            self.st.insert(prefs, member=actor, updated_at=S.now(), **vals)
        return self.prefs_of(actor)


def install(app: Any, svc: Service, dep: list[Any]) -> Alerts:
    """Mount the alert routes. They live under /ui/team so that the team gate names the caller and the workbench
    treats them as present-only (alerts are about now, whatever point in time the screens are looking at)."""
    al = Alerts(svc, getattr(app.state, "team", None))
    app.include_router(build_router(al, dep))
    app.state.alerts = al
    return al


def build_router(al: Alerts, dep: list[Any]) -> APIRouter:
    r = APIRouter(prefix="/ui/team/alerts", dependencies=dep, tags=["alerts"])

    def who(request: Request) -> str:
        return unquote(request.headers.get("x-ontosvc-actor", "")) or "reviewer"

    def guard(fn: Any, *a: Any, **kw: Any) -> Any:
        try:
            return fn(*a, **kw)
        except KeyError as e:
            raise HTTPException(404, f"not found: {e}") from e
        except PermissionError as e:
            raise HTTPException(403, str(e)) from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @r.get("")
    def list_(request: Request, kind: str = "", state: str = "open", entity_id: str = "", limit: int = 200) -> dict[str, Any]:
        """The caller's alerts, newest first, with counts per kind. Looks for new changes first when anything was written."""
        al.scan(force=False)
        return al.list(who(request), kind, state, entity_id, min(limit, 500))

    @r.get("/count")
    def count(request: Request) -> dict[str, Any]:
        """Open and unread alerts of the caller and the newest unread ones. The workbench polls this."""
        al.scan(force=False)
        return al.count(who(request))

    @r.post("/scan")
    def scan(today: str = "") -> dict[str, Any]:
        """Look for changes now. `today` (a day) moves the clock for end dates, to see what a later day would raise."""
        return guard(al.scan, bt.norm_time(today) if today else None)

    @r.post("/read")
    def read(request: Request, body: IdsIn) -> dict[str, Any]:
        return al.mark_read(who(request), body.ids)

    @r.post("/done")
    def done(request: Request, body: IdsIn) -> dict[str, Any]:
        return al.done_all(who(request), body.ids)

    @r.get("/watches")
    def my_watches(request: Request) -> list[dict[str, Any]]:
        return al.my_watches(who(request))

    @r.get("/watching")
    def watching(request: Request, kind: str, id: str) -> dict[str, Any]:  # noqa: A002
        return al.watching(who(request), kind, id)

    @r.post("/watches", status_code=201)
    def watch(request: Request, body: WatchIn) -> dict[str, Any]:
        return guard(al.watch, who(request), body)

    @r.patch("/watches/{wid}")
    def patch_watch(request: Request, wid: str, body: WatchPatch) -> dict[str, Any]:
        return guard(al.patch_watch, who(request), wid, body)

    @r.delete("/watches/{wid}")
    def unwatch(request: Request, wid: str) -> dict[str, Any]:
        return guard(al.unwatch, who(request), wid)

    @r.get("/prefs")
    def get_prefs(request: Request) -> dict[str, Any]:
        return al.get_prefs(who(request))

    @r.put("/prefs")
    def set_prefs(request: Request, body: PrefsIn) -> dict[str, Any]:
        return al.set_prefs(who(request), body)

    @r.post("/{aid}/state")
    def state(request: Request, aid: str, body: StateIn) -> dict[str, Any]:
        return guard(al.set_state, who(request), aid, body.state)

    @r.post("/{aid}/snooze")
    def snooze(request: Request, aid: str, body: SnoozeIn) -> dict[str, Any]:
        return guard(al.snooze, who(request), aid, body.days)

    @r.post("/{aid}/extend")
    def extend(request: Request, aid: str, body: ExtendIn) -> dict[str, Any]:
        return guard(al.extend, who(request), aid, body.valid_to)

    return r


def seed_demo(svc: Service) -> dict[str, Any]:
    """Watches for the demo team, then a few new calls read through the normal pipeline, so the alerts screen opens
    with real alerts in it: a plan change, a denial of a fact someone had confirmed (the agents ask), a denial of one
    nobody had (the agents end it), a new seat count, a subscription with an end date a few days out, and a fact that ended. Does nothing without a team, or when watches already exist."""
    al, st = Alerts(svc), svc.store
    if not al.team.has_members() or st.count(watches):
        return {}
    ctx = al.team.ex._ctx()
    o, ents = ctx["o"], ctx["ents"]
    live = st.rows(S.assertions, S.assertions.c.status.in_(["committed", "superseded"]))
    busy = Counter(a["subject_id"] for a in live if al._is_key(a["property_id"], ctx) and (ents.get(a["subject_id"]) or {}).get("status") == "active")
    prop = lambda *words: next((p for p in o.properties.values() if p.status == "accepted" and any(w in p.label.lower() or w in p.id.lower() for w in words)), None)  # noqa: E731
    plan_p, seat_p, uses_p = prop("subscribes"), prop("seat"), prop("uses", "relies on")
    verb = uses_p.label if uses_p and uses_p.label in ("uses", "relies on") else "uses"
    cur = lambda eid, p: [a for a in live if p and a["subject_id"] == eid and a["property_id"] == p.id and a["status"] == "committed"  # noqa: E731
                          and a["assertion_status"] == "asserted" and a["valid_to"] is None]
    full = [e for e, _ in busy.most_common() if plan_p and cur(e, plan_p) and cur(e, uses_p)]
    top = (full + [e for e, _ in busy.most_common() if e not in full])[:4]
    if not top:
        return {}
    for who, eid, scope in (("George", top[0], "all"), ("George", top[1 % len(top)], "all"), ("George", top[2 % len(top)], "key"),
                            ("Maria Keller", top[0], "all"), ("Tomás Ortiz", top[1 % len(top)], "key"), ("Priya Nair", top[0], "key")):
        if al.team.member(who) and not st.rows(watches, watches.c.member == who, watches.c.target_id == eid):
            al.watch(who, WatchIn(kind="entity", id=eid, scope=scope))
    out: dict[str, Any] = {"watches": st.count(watches)}
    if not (plan_p and uses_p and len(full) >= 1):
        al.scan()
        return out
    a1, a2, a3 = (full + top + top)[:3]
    name = lambda eid: ents[eid]["name"]  # noqa: E731
    used = cur(a1, uses_p)[0]
    svc.review.tag("fact", used["id"], "ACCEPTED", "George")  # a fact George stands behind, about to be denied by a later call
    al.scan()  # baseline: everything up to here is history, not news
    today = dt.date.today()
    day = lambda n: (today + dt.timedelta(days=n)).isoformat()  # noqa: E731
    plans = [e for e in ents.values() if e["status"] == "active" and e["class_id"] == ents[cur(a1, plan_p)[0]["object_id"]]["class_id"]]
    new_plan = next(p for p in sorted(plans, key=lambda e: e["name"], reverse=True) if p["id"] != cur(a1, plan_p)[0]["object_id"])
    calls = [(a1, day(-3), f"Thanks for the update. {name(a1)} is on {new_plan['name']}."),
             (a1, day(-2), f"We checked with their admin. {name(a1)} does not use {ents[used['object_id']]['name']}.")]
    if seat_p and cur(a2, seat_p):
        seats = int(float(cur(a2, seat_p)[0]["value_norm"] or 100)) + 85
        calls.append((a2, day(-2), f"They are growing fast. {name(a2)} has {seats} seats."))
    if cur(a3, plan_p) and a3 != a1:
        calls.append((a3, day(-1), f"{name(a3)} is on {ents[cur(a3, plan_p)[0]['object_id']]['name']} until {day(6)}."))
    f2 = next((a for e in (a2, a3) for a in cur(e, uses_p) if a["id"] != used["id"]), None)
    if f2:
        calls.append((f2["subject_id"], day(-1), f"{name(f2['subject_id'])} {verb} {ents[f2['object_id']]['name']} until {day(0)}."))
    f3 = next((a for e in (a2, a1, a3) for a in cur(e, uses_p) if a["id"] not in (used["id"], (f2 or {}).get("id"))), None)
    if f3:  # nobody confirmed this one, so the later call simply ends it
        calls.insert(2, (f3["subject_id"], day(-2), f"I asked about that. {name(f3['subject_id'])} does not use {ents[f3['object_id']]['name']}."))
    for i, (eid, when, text) in enumerate(calls):
        ref = f"alerts-demo-{i + 1}"
        did = svc.ingest_content({"id": ref, "date": when, "title": f"Call with {name(eid)}",
                                  "turns": [{"speaker": "Dana Agent", "role": "agent", "text": text}]}, "transcript_json", ref)
        svc.run("population", doc_ids=[did])
        al.scan()
    out.update(calls=len(calls), alerts=st.count(alerts))
    return out
