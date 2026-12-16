"""Contradiction handling for any fact, not only values of single-valued properties.

Population already retires the old value of a single-valued property when a newer one arrives. This pass covers what
that leaves current although the sources say it has ended:

  denial        the same statement is both asserted and denied ("Acme uses SSO", later "Acme no longer uses SSO").
                The later statement wins: the earlier one's validity is ended at the later one's date.
  single value  a single-valued property left with two dated current values (an entity merge can do that): newest stays.
  replacement   a many-valued property where the wording of a newer fact says it replaces an older one
                ("moved from Slack to Teams", "Teams instead of Slack", "Slack was replaced by Teams").

Nothing is deleted. The retired fact keeps its row, gets `valid_to` and the status `superseded`, and a row in
`fact_links` records which fact ended it and why. A person can take any of this back; the pair is then left alone.
A fact a person confirmed or edited is never retired by the agent, and a pair that cannot be ordered in time is not
guessed at: both cases open a `contradiction` review item that proposes the change.

The judgement "does the new fact end the old one" is a backend step. The rules below are the offline implementation;
a model backend can supply `contradicts(new, old)` and is only asked about pairs whose wording signals a change.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Any

import sqlalchemy as sa

from . import store as S
from .store import Store, now

fact_links = S._t("fact_links", S._id(), sa.Column("kind", sa.String(20), index=True),  # contradicts
                  sa.Column("a_id", sa.String(40), index=True),  # the fact that ends the other one
                  sa.Column("b_id", sa.String(40), index=True),  # the fact whose validity was ended
                  sa.Column("reason", sa.String(40)), sa.Column("detail", sa.Text), sa.Column("confidence", sa.Float),
                  sa.Column("ended_at", sa.String(40)),  # the valid_to given to fact b
                  sa.Column("status", sa.String(12), index=True),  # applied | undone
                  sa.Column("author_kind", sa.String(10)), sa.Column("author", sa.String(200)),
                  sa.Column("undone_by", sa.String(200)), sa.Column("undone_at", sa.String(40)),
                  sa.Column("created_at", sa.String(40)))

# Wording that says something changed. Group "old" (when present) is where the replaced value is named.
CHANGE_CUES = [
    re.compile(r"\b(?:moved|switched|migrated|changed|upgraded|downgraded|transferred|went|converted)\b[^.?!]*?\b(?:from|off|away from)\s+(?P<old>[^.?!]*?)\s+\b(?:to|onto|over to|for)\b", re.I),
    re.compile(r"\b(?:instead of|rather than|in place of|replac(?:es|ed|ing)|superseded?s?|dropp(?:ed|ing)|retir(?:ed|ing)|no longer (?:on|uses?|using|with|has|have)|stopped using|got rid of|cancell?ed)\s+(?P<old>[^.?!]*)", re.I),
    re.compile(r"(?P<old>[^.?!]*?)\s+\b(?:was|were|has been|have been|is being|got)\s+(?:replaced|superseded|swapped out|retired|dropped)\b", re.I),
    re.compile(r"\b(?:used to|formerly|previously|originally|until recently)\b(?P<old>[^.?!]*)", re.I),
]
ANY_CUE = re.compile(r"\b(?:moved|switched|migrated|changed|upgraded|downgraded|transferred|instead of|rather than|in place of|"
                     r"replac\w+|supersed\w+|dropped|retired|no longer|stopped|used to|formerly|previously|originally|cancell?ed)\b", re.I)


def close_fact(st: Store, assertion_id: str, valid_to: str, by_id: str | None, reason: str, author_kind: str, author: str) -> None:
    """End the valid interval of one fact. The only place this module changes an assertion."""
    if hasattr(st, "close_valid"):  # the bitemporal store's own call, when it is there
        st.close_valid(S.assertions, assertion_id, valid_to, reason=reason, by_id=by_id)  # type: ignore[attr-defined]
        return
    st.update(S.assertions, S.assertions.c.id == assertion_id, status="superseded", valid_to=valid_to)
    st.log_abox({"op": "supersede", "id": assertion_id, "valid_to": valid_to, "by": by_id, "reason": reason}, author_kind, author)


def rule_contradicts(new: dict[str, Any], old: dict[str, Any]) -> tuple[str, float, str]:
    """('contradicts' | 'compatible', confidence, the wording that decided). `new` and `old` carry subject, property,
    value (the name or literal), names (every name the value goes by) and quotes (evidence text of the fact)."""
    names = sorted({n.lower() for n in old.get("names", []) if n and len(n) >= 2}, key=len, reverse=True)
    if not names:
        return "compatible", 0.0, ""
    for q in new.get("quotes", []):
        for rx in CHANGE_CUES:
            for m in rx.finditer(q):
                span = m.group("old").lower()
                if any(re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", span) for n in names):
                    return "contradicts", 0.85, m.group(0).strip()[:200]
    return "compatible", 0.0, ""


class Contradictions:
    def __init__(self, store: Store, backend: Any = None, mode: str = "rules"):
        """mode: rules (no model call) | model (ask the backend about pairs whose wording signals a change) | off."""
        self.st, self.backend, self.mode = store, backend, mode
        S.md.create_all(store.engine)
        self.stats: Counter = Counter()

    def _judge(self, new: dict[str, Any], old: dict[str, Any]) -> tuple[str, float, str]:
        verdict = rule_contradicts(new, old)
        if verdict[0] == "contradicts" or self.mode != "model" or not hasattr(self.backend, "contradicts"):
            return verdict
        if not any(ANY_CUE.search(q) for q in new.get("quotes", [])):
            return verdict  # nothing in the wording suggests a change: not worth a model call
        self.stats["model_calls"] += 1
        v, conf = self.backend.contradicts(new, old)
        return (v, conf, "model") if v == "contradicts" and conf >= 0.7 else ("compatible", conf, "")

    def run(self, author: str = "contradiction") -> dict[str, Any]:
        self.stats = Counter()
        if self.mode == "off":
            return {}
        st = self.st
        o = st.ontology()
        live = [a for a in st.rows(S.assertions, S.assertions.c.status == "committed")
                if a["valid_to"] is None and a["assertion_status"] in ("asserted", "negated") and a["property_id"] in o.properties]
        ents = {e["id"]: e for e in st.rows(S.entities)}
        settled = {(l["a_id"], l["b_id"]) for l in st.rows(fact_links)}
        settled |= {tuple(i["payload"]["pair"]) for i in st.rows(S.review_items, S.review_items.c.kind == "contradiction")}
        keep = {frozenset((r["payload"]["a"], r["payload"]["b"])) for r in st.active_rules("not_contradiction")}

        def val(a: dict[str, Any]) -> str:
            return a["object_id"] or a["value_norm"] or str(a["value"])

        def done(new: dict[str, Any], old: dict[str, Any]) -> bool:
            return (new["id"], old["id"]) in settled or frozenset((new["id"], old["id"])) in keep

        # 1. the same statement asserted and denied
        same: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
        for a in live:
            same[(a["subject_id"], a["property_id"], val(a))].append(a)
        closed: set[str] = set()
        for group in same.values():
            pos = [a for a in group if a["assertion_status"] == "asserted"]
            neg = [a for a in group if a["assertion_status"] == "negated"]
            for p in pos:
                for n in neg:
                    if p["id"] in closed or n["id"] in closed:
                        continue
                    dp, dn = p["valid_from"], n["valid_from"]
                    new, old = (n, p) if (dn or "") >= (dp or "") else (p, n)
                    if done(new, old) or done(old, new):
                        continue
                    detail = "denied later" if new is n else "asserted again after a denial"
                    if dp and dn and dp != dn:
                        self._apply(new, old, "denial", detail, 0.9, closed, author)
                    else:
                        self._ask(new, old, "denial", "asserted and denied with no dates to order them", 0.5)
        # 2. a single-valued property left with several current values (population orders them as they arrive; an entity
        #    merge can put two together afterwards): the newest dated value stays, older dated ones end when it starts
        one: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
        for a in live:
            if a["assertion_status"] == "asserted" and o.properties[a["property_id"]].cardinality == "one" and a["id"] not in closed:
                one[(a["subject_id"], a["property_id"])].append(a)
        for group in one.values():
            dated = sorted((a for a in group if a["valid_from"]), key=lambda a: a["valid_from"])
            if len({val(a) for a in group}) < 2 or len(dated) < 2:
                continue
            for old, new in zip(dated, dated[1:]):
                if val(old) != val(new) and old["valid_from"] < new["valid_from"] and not done(new, old):
                    self._apply(new, old, "single_valued", "a newer value of a property that holds one value", 0.9, closed, author)
        # 3. a many-valued property whose newer value says it replaces an older one
        by_sp: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
        for a in live:
            if a["assertion_status"] == "asserted" and o.properties[a["property_id"]].cardinality != "one" and a["id"] not in closed:
                by_sp[(a["subject_id"], a["property_id"])].append(a)
        for (s_id, pid), group in by_sp.items():
            if len(group) < 2:
                continue
            ev = {a["id"]: st.evidence_for(a["id"]) for a in group}

            def card(a: dict[str, Any]) -> dict[str, Any]:
                e = ents.get(a["object_id"] or "")
                names = [e["name"], *(e["aliases"] or [])] if e else [str(a["value"]), a["value_norm"] or ""]
                return {"id": a["id"], "subject": (ents.get(s_id) or {}).get("name", s_id), "property": o.properties[pid].label,
                        "value": names[0], "names": names, "date": a["valid_from"],
                        "quotes": [x for r in ev[a["id"]] for x in (r["quote"], r.get("context") or "") if x]}

            cards = {a["id"]: card(a) for a in group}
            for new in group:
                for old in group:
                    if new["id"] == old["id"] or val(new) == val(old) or old["id"] in closed or new["id"] in closed or done(new, old):
                        continue
                    if new["valid_from"] and old["valid_from"] and new["valid_from"] < old["valid_from"]:
                        continue  # an older document cannot replace what a newer one says
                    verdict, conf, wording = self._judge(cards[new["id"]], cards[old["id"]])
                    if verdict != "contradicts":
                        continue
                    if new["valid_from"] and old["valid_from"] and new["valid_from"] > old["valid_from"]:
                        self._apply(new, old, "replacement", wording, conf, closed, author)
                    else:
                        self._ask(new, old, "replacement", wording, conf)
        return dict(self.stats)

    def _apply(self, new: dict[str, Any], old: dict[str, Any], reason: str, detail: str, conf: float, closed: set[str], author: str) -> None:
        if old["locked"]:  # a person stands behind the older fact: propose, do not act
            self._ask(new, old, reason, detail, conf, "a person confirmed or edited the fact that would be retired")
            return
        close_fact(self.st, old["id"], new["valid_from"], new["id"], reason, "agent", author)
        self.st.insert(fact_links, kind="contradicts", a_id=new["id"], b_id=old["id"], reason=reason, detail=detail,
                       confidence=conf, ended_at=new["valid_from"], status="applied", author_kind="agent", author=author)
        closed.add(old["id"])
        self.stats["retired"] += 1
        self.stats[f"retired_{reason}"] += 1

    def _ask(self, new: dict[str, Any], old: dict[str, Any], reason: str, detail: str, conf: float, why: str = "") -> None:
        self.st.insert(S.review_items, kind="contradiction", target_id=old["id"], status="open", confidence=conf, priority=0.7,
                       payload={"pair": [new["id"], old["id"]], "reason": reason, "detail": detail, "note": why,
                                "valid_to": new["valid_from"] or None, "available": True})
        self.stats["asked"] += 1


def links(st: Store, assertion_id: str | None = None, status: str | None = "applied") -> list[dict[str, Any]]:
    S.md.create_all(st.engine)
    w = [fact_links.c.kind == "contradicts"]
    if status:
        w.append(fact_links.c.status == status)
    if assertion_id:
        w.append((fact_links.c.a_id == assertion_id) | (fact_links.c.b_id == assertion_id))
    return st.rows(fact_links, *w, order=fact_links.c.created_at)


def undo(st: Store, link_id: str, reviewer: str) -> dict[str, Any]:
    """Take a retirement back: the fact is current again and the pair is never retired by the agent again."""
    S.md.create_all(st.engine)
    l = st.get(fact_links, link_id)
    if l is None:
        raise KeyError(link_id)
    if l["status"] != "applied":
        raise ValueError(f"link is already {l['status']}")
    a = st.get(S.assertions, l["b_id"])
    if a and a["status"] == "superseded" and a["valid_to"] == l["ended_at"]:
        st.update(S.assertions, S.assertions.c.id == a["id"], status="committed", valid_to=None, locked=True)
        st.log_abox({"op": "reopen", "id": a["id"], "was_closed_by": l["a_id"]}, "human", reviewer)
        st.set_tag("assertion", a["id"], "REVIEWED", reviewer)
    st.update(fact_links, fact_links.c.id == link_id, status="undone", undone_by=reviewer, undone_at=now())
    st.add_rule("not_contradiction", {"a": l["a_id"], "b": l["b_id"]}, reviewer, "review")
    return {"reopened": l["b_id"]}


def decide(st: Store, item: dict[str, Any], action: str, reviewer: str, edit: dict[str, Any] | None = None) -> dict[str, Any]:
    """A reviewer's answer to a `contradiction` item: accept retires the older fact (at the proposed date, or the one
    given in `edit.valid_to`), reject keeps both current for good."""
    S.md.create_all(st.engine)
    new_id, old_id = item["payload"]["pair"]
    if action == "reject":
        st.add_rule("not_contradiction", {"a": new_id, "b": old_id}, reviewer, "review")
        return {"kept": [new_id, old_id]}
    old = st.get(S.assertions, old_id)
    when = (edit or {}).get("valid_to") or item["payload"].get("valid_to") or now()[:10]
    if old is None or old["valid_to"]:
        return {"note": "already retired"}
    close_fact(st, old_id, when, new_id, item["payload"].get("reason", "contradiction"), "human", reviewer)
    st.insert(fact_links, kind="contradicts", a_id=new_id, b_id=old_id, reason=item["payload"].get("reason"),
              detail=item["payload"].get("detail"), confidence=1.0, ended_at=when, status="applied", author_kind="human", author=reviewer)
    return {"retired": old_id, "valid_to": when}


def on_facts_removed(st: Store, assertion_ids: list[str], author: str = "cascade") -> int:
    """When the fact that ended another one goes away (its source document was deleted), the other one is current again."""
    S.md.create_all(st.engine)
    n = 0
    for l in st.rows(fact_links, fact_links.c.a_id.in_(assertion_ids), fact_links.c.status == "applied"):
        a = st.get(S.assertions, l["b_id"])
        if a and a["status"] == "superseded" and a["valid_to"] == l["ended_at"]:
            st.update(S.assertions, S.assertions.c.id == a["id"], status="committed", valid_to=None)
            st.log_abox({"op": "reopen", "id": a["id"], "was_closed_by": l["a_id"], "why": "the closing fact was removed"}, "agent", author)
            n += 1
        st.update(fact_links, fact_links.c.id == l["id"], status="undone", undone_by=author, undone_at=now())
    return n
