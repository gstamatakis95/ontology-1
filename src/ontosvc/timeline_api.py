"""The film of the graph: every belief about every fact in a slice, so a screen can scrub both time axes.

`GET /temporal/film` answers with a bounded slice of the graph (the most connected entities, or the
neighbourhood of one entity) and, for every fact in it, all of its versions with both intervals. The
timeline screen holds that in memory and works out the graph at any point of the plane itself, which is
what makes dragging a slider smooth: no request per frame. The rule it applies is the rule of
`Store._snapshot`: a fact is part of the world at (valid_at, tx_at) when the version believed at tx_at
is committed, superseded or pending and its valid interval contains valid_at.

The answer also carries `steps`, the knowledge axis cut into the moments worth stopping at: one step
per source the agents read and one per sitting in which a person corrected something. Knowledge tends
to arrive in bursts, so the screen treats the steps as an ordinal axis and shows the clock time as a label.

Read-only, no model call. The log is read through `svc.history()`, so Elasticsearch serves it when it can.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

import sqlalchemy as sa
from fastapi import APIRouter, FastAPI, HTTPException

from . import bitemporal as bt
from . import store as S
from .service import Service

MAX_VERSIONS = 200_000  # versions of facts read for one film; past this the answer says it is cut
MAX_STEPS = 240         # more than this and neighbouring steps are folded together
IN_WORLD = ("committed", "superseded", "pending")
PERSON_GAP_S = 120      # two corrections by one person further apart than this are two sittings


def _secs(ts: str) -> float:
    import datetime as dt

    return dt.datetime.fromisoformat(ts).timestamp()


def _resolver(ents: dict[str, dict[str, Any]]) -> Any:
    """Follow merges to the entity that survives; None when the id leads nowhere."""
    memo: dict[str, str | None] = {}

    def res(eid: str | None) -> str | None:
        if not eid:
            return None
        if eid in memo:
            return memo[eid]
        seen: set[str] = set()
        cur: str | None = eid
        out = None
        while cur and cur in ents and cur not in seen:
            seen.add(cur)
            e = ents[cur]
            if e["status"] != "merged" or not e["merged_into"]:
                out = cur
                break
            cur = e["merged_into"]
        memo[eid] = out
        return out

    return res


def _what(prev: dict[str, Any] | None, v: dict[str, Any]) -> str:
    """What one new version did to our belief about its fact."""
    d = v["data"] or {}
    state, stance = d.get("status"), d.get("assertion_status")
    if prev is None:
        return "held" if state == "pending" else "denied" if stance == "negated" else "learned"
    p = prev["data"] or {}
    if state != p.get("status"):
        if state in ("rejected", "retracted", "merged"):
            return "withdrawn"
        if state == "superseded":
            return "ended"
        if p.get("status") in ("rejected", "retracted"):
            return "learned"
    if (prev["valid_from"], prev["valid_to"]) != (v["valid_from"], v["valid_to"]):
        return "ended" if prev["valid_to"] is None and v["valid_to"] is not None and prev["valid_from"] == v["valid_from"] else "redated"
    if any(p.get(k) != d.get(k) for k in ("object_id", "value", "value_norm", "property_id", "subject_id", "assertion_status")):
        return "edited"
    return "support"  # another source said the same thing, or bookkeeping: nothing a reader of the graph would see


def film(svc: Service, focus: str = "", limit: int = 150) -> dict[str, Any]:
    st = svc.store
    T = svc.history()
    limit = max(2, min(400, limit))
    ents = {e["id"]: e for e in st.raw_rows(S.entities)}
    res = _resolver(ents)
    with S.view():
        o = st.ontology()

    versions = T.range("assertions", limit=MAX_VERSIONS + 1)
    cut = len(versions) > MAX_VERSIONS
    by_fact: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for v in versions[:MAX_VERSIONS]:
        by_fact[v["id"]].append(v)

    # every fact once, with the ends it has in its latest version
    facts: dict[str, dict[str, Any]] = {}
    adj: dict[str, set[str]] = defaultdict(set)
    has_fact: set[str] = set()
    for fid, vs in by_fact.items():
        vs.sort(key=lambda v: (v["tx_from"], bt.lo(v["valid_from"])))
        d = vs[-1]["data"] or {}
        s, ob = res(d.get("subject_id")), res(d.get("object_id"))
        if s is None or (d.get("object_id") and (ob is None or ob == s)):
            continue
        p = o.properties.get(o.resolve(d.get("property_id") or "") or "")
        facts[fid] = {"id": fid, "s": s, "o": ob, "p": d.get("property_id"), "label": p.label if p else d.get("property_id"),
                      "one": bool(p and p.cardinality == "one"), "value": None if ob else d.get("value_norm") or d.get("value"),
                      "stance": d.get("assertion_status") or "asserted", "_vs": vs}
        has_fact.add(s)
        if ob:
            has_fact.add(ob)
            if any((v["data"] or {}).get("status") in IN_WORLD for v in vs):
                adj[s].add(ob)
                adj[ob].add(s)
    degree = {n: len(adj.get(n, ())) for n in has_fact}

    def rank(ids: Any) -> list[str]:
        return sorted(ids, key=lambda n: (-degree.get(n, 0), ents[n]["name"].lower()))

    focus_id = res(focus) if focus else None
    if focus and focus_id is None:
        raise KeyError(focus)
    if focus_id:
        chosen = [focus_id] + rank(adj.get(focus_id, ()))[:limit - 1]
        reachable = 1 + len(adj.get(focus_id, ()))
    else:
        chosen = rank(has_fact)[:limit]
        reachable = len(has_fact)
    shown = set(chosen)
    kept = [f for f in facts.values() if f["s"] in shown and (f["o"] is None or f["o"] in shown)]
    if focus_id:  # the story of one entity: its own facts, and the links among its neighbours for context
        kept = [f for f in kept if focus_id in (f["s"], f["o"]) or f["o"]]
    kept.sort(key=lambda f: f["id"])
    kept_ids = {f["id"] for f in kept}

    # when each entity first entered the record
    born: dict[str, str] = {}
    for v in T.range("entities", limit=MAX_VERSIONS):
        r = res(v["id"])
        if r in shown and (r not in born or v["tx_from"] < born[r]):
            born[r] = v["tx_from"]

    # which source stands behind which belief: evidence rows, by the moment they were recorded
    docs = {d["id"]: d for d in st.raw_rows(S.documents)}
    ev: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for v in T.range("evidence", limit=MAX_VERSIONS):
        d = v["data"] or {}
        if d.get("target_id") in kept_ids and d.get("doc_id"):
            ev[d["target_id"]].append((v["tx_from"], d["doc_id"], v["reason"] or ""))

    # ---- the knowledge axis, cut into steps ---------------------------------------------------------------
    events: list[dict[str, Any]] = []
    for f in kept:
        prev = None
        vs = f["_vs"]
        starts = {v["tx_from"] for v in vs}
        for v in vs:
            events.append({"at": v["tx_from"], "fact": f["id"], "what": _what(prev, v), "who": v["author_kind"], "by": v["author"], "why": v["reason"] or ""})
            prev = v
        for v in vs:  # a version closed with nothing in its place: the row was deleted
            if v["tx_to"] and v["tx_to"] not in starts and not any(x["tx_from"] > v["tx_from"] and bt.overlaps(x["valid_from"], x["valid_to"], v["valid_from"], v["valid_to"]) for x in vs):
                events.append({"at": v["tx_to"], "fact": f["id"], "what": "withdrawn", "who": "system", "by": "", "why": "deleted"})
    events.sort(key=lambda e: (e["at"], e["fact"], e["what"]))  # ties broken the same way whichever reader served the log
    steps: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    def key_of(e: dict[str, Any]) -> tuple[str, str] | None:
        return ("person", e["by"]) if e["who"] == "human" else ("run", e["why"]) if e["why"].startswith("run ") else None

    ahead: list[dict[str, Any] | None] = [None] * len(events)  # the next event that names its run or its person
    nxt = None
    for i in range(len(events) - 1, -1, -1):
        ahead[i] = nxt
        if key_of(events[i]) is not None:
            nxt = events[i]
    for i, e in enumerate(events):
        person = e["who"] == "human"
        key = key_of(e)
        nx = ahead[i]
        if key is None and cur is not None and nx is not None and key_of(nx) != cur["_key"] \
                and _secs(nx["at"]) - _secs(e["at"]) < _secs(e["at"]) - _secs(cur["at"]):
            key = key_of(nx)  # bookkeeping written just before a run's first fact belongs to that run, not to the one before
            person = key is not None and key[0] == "person"
        new = cur is None or (key is not None and key != cur["_key"]) or (key is None and cur["_key"][0] == "person") \
            or (person and _secs(e["at"]) - _secs(cur["at"]) > PERSON_GAP_S)
        if new:
            cur = {"_key": key or ("auto", ""), "from": e["at"], "at": e["at"], "kind": "person" if person else "source", "by": key[1] if person and key else None,
                   "tally": defaultdict(int), "_facts": set(), "_runs": set(), "why": set()}
            steps.append(cur)
        assert cur is not None
        cur["at"] = max(cur["at"], e["at"])
        if e["what"] != "support":
            cur["tally"][e["what"]] += 1
        cur["_facts"].add(e["fact"])
        if e["why"].startswith("run "):
            cur["_runs"].add(e["why"])
        if e["who"] == "human" and e["why"]:
            cur["why"].add(e["why"])
    out_steps = []
    for s_ in steps:
        if not s_["tally"]:
            continue  # nothing a reader would see changed: fold it into the next step by leaving it out
        seen_docs: list[str] = []
        for fid in sorted(s_["_facts"]):
            for at, doc_id, run in sorted(ev.get(fid, ())):  # the evidence written by the same run; without a run, by the same moment
                same = run in s_["_runs"] if s_["_runs"] else abs(_secs(at) - _secs(s_["at"])) <= 2 and s_["kind"] != "person"
                if same and doc_id not in seen_docs:
                    seen_docs.append(doc_id)
        n = sum(s_["tally"].values())
        src = [{"id": i, "title": (docs[i]["title"] or docs[i]["source_ref"] or "Untitled source") if i in docs else "a source deleted since",
                "date": ((docs[i].get("meta") or {}).get("date") if i in docs else None), "gone": i not in docs} for i in seen_docs[:6]]
        if s_["kind"] == "person":
            label = f"{s_['by'] or 'A person'} corrected {n} fact{'' if n == 1 else 's'}"
        elif len(seen_docs) == 1:
            label = f"Read {src[0]['title']}"
        elif seen_docs:
            label = f"Read {len(seen_docs)} sources"
        else:
            label = f"The agents revised {n} fact{'' if n == 1 else 's'}"
        out_steps.append({"at": s_["at"], "from": s_["from"], "kind": s_["kind"], "by": s_["by"], "label": label, "sources": src,
                          "n_sources": len(seen_docs), "tally": dict(s_["tally"]), "why": sorted(s_["why"])[:3], "folded": 1})
    if len(out_steps) > MAX_STEPS:  # fold neighbours so the axis stays usable; the last step always ends at the latest belief
        k = -(-len(out_steps) // MAX_STEPS)
        folded = []
        for i in range(0, len(out_steps), k):
            g = out_steps[i:i + k]
            tally: dict[str, int] = defaultdict(int)
            for x in g:
                for a, b in x["tally"].items():
                    tally[a] += b
            people = sorted({x["by"] for x in g if x["by"]})
            ns = sum(x["n_sources"] for x in g)
            folded.append({"at": g[-1]["at"], "from": g[0]["from"], "kind": "person" if all(x["kind"] == "person" for x in g) else "source",
                           "by": ", ".join(people) or None, "label": f"{len(g)} moments: {ns} source{'' if ns == 1 else 's'} read" + (f", corrections by {', '.join(people)}" if people else ""),
                           "sources": [s for x in g for s in x["sources"]][:6], "n_sources": ns, "tally": dict(tally), "why": [], "folded": len(g)})
        out_steps = folded

    # ---- statements that answer each other: a denial of something asserted, and what the contradiction pass linked ---
    pairs = []
    by_triple: dict[tuple[Any, Any, Any], list[dict[str, Any]]] = defaultdict(list)
    for f in kept:
        by_triple[(f["s"], f["p"], f["o"] or f["value"])].append(f)
    for fs in by_triple.values():
        for neg in (f for f in fs if f["stance"] == "negated"):
            for pos in (f for f in fs if f["stance"] == "asserted"):
                pairs.append({"a": neg["id"], "b": pos["id"], "reason": "denial"})
    try:
        from .contradiction import fact_links

        for l in st.raw_rows(fact_links):
            if l["status"] == "applied" and l["a_id"] in kept_ids and l["b_id"] in kept_ids and not any(p["a"] == l["a_id"] and p["b"] == l["b_id"] for p in pairs):
                pairs.append({"a": l["a_id"], "b": l["b_id"], "reason": l["reason"] or l["kind"]})
    except (sa.exc.SQLAlchemyError, ImportError):  # the table is created by the knowledge pass; without it there is nothing to add
        pass

    def ver(v: dict[str, Any]) -> dict[str, Any]:
        d = v["data"] or {}
        return {"vf": v["valid_from"], "vt": v["valid_to"], "tf": v["tx_from"], "tt": v["tx_to"], "state": d.get("status"),
                "who": v["author_kind"], "by": v["author"], "why": v["reason"], "locked": bool(d.get("locked")), "conf": d.get("confidence"),
                "phrase": ((d.get("features") or {}).get("temporal") or {}).get("phrase")}

    valid = [x for f in kept for v in f["_vs"] for x in (v["valid_from"], v["valid_to"]) if x]
    nodes = []
    for n in chosen:
        e = ents[n]
        c = o.classes.get(e["class_id"])
        nodes.append({"id": n, "name": e["name"], "class_id": e["class_id"], "class": c.label if c else None, "degree": degree.get(n, 0),
                      "known_from": born.get(n), "focus": n == focus_id})
    return {"focus": {"id": focus_id, "name": ents[focus_id]["name"]} if focus_id else None,
            "nodes": nodes, "facts": [{**{k: v for k, v in f.items() if k != "_vs"}, "versions": [ver(v) for v in f["_vs"]]} for f in kept],
            "steps": out_steps, "pairs": pairs,
            "valid": {"min": min(valid)[:10] if valid else None, "max": max(valid)[:10] if valid else None},
            "now": bt.today(), "total": {"entities": reachable, "versions": sum(len(f["_vs"]) for f in kept)},
            "truncated": len(chosen) < reachable, "log_cut": cut}


def seed_story(svc: Service) -> dict[str, Any]:
    """Three things on top of the temporal demo, so the timeline has more to show than the agents reading in order:
    a late source that disagrees with what another source said about the same day (the pipeline holds the newcomer
    back, and the two statements stand side by side until someone decides), a start date moved by a steward who
    checked the contract, and the least certain link rejected."""
    from .temporal_api import ValidityIn, set_fact_validity

    st = svc.store
    done: dict[str, Any] = {}
    rows = sorted(st.rows(S.assertions), key=lambda a: a["id"])
    seats = next((a for a in rows if a["status"] == "committed" and a["property_id"] == "seatCount" and a["valid_from"] and not a["valid_to"]
                  and str(a["value_norm"] or a["value"]).isdigit()), None)
    if seats is not None:
        who = st.entity(seats["subject_id"])
        n = int(seats["value_norm"] or seats["value"]) + 35
        ref = "tcall-recount"
        did = svc.ingest_content({"id": ref, "date": seats["valid_from"][:10], "title": ref,
                                  "turns": [{"speaker": "Sam Customer", "role": "customer", "text": f"{who['name']} has {n} seats."}]}, "transcript_json", ref)
        svc.run("population", doc_ids=[did])
        done["disputed"] = seats["id"]
        rows = sorted(st.rows(S.assertions), key=lambda a: a["id"])
    redate = next((a for a in rows if a["status"] == "superseded" and a["object_id"] and a["valid_from"] and a["valid_to"]
                   and a["assertion_status"] == "asserted" and a["valid_from"] < a["valid_to"]), None)
    if redate is not None:
        import datetime as dt

        start = (dt.date.fromisoformat(redate["valid_from"][:10]) - dt.timedelta(days=9)).isoformat()
        set_fact_validity(svc, redate["id"], ValidityIn(valid_from=start, valid_to=redate["valid_to"], reviewer="Maria Keller",
                                                        reason="start date checked against the signed order form"))
        done["redated"] = redate["id"]
    o = st.ontology()
    live = [a for a in rows if a["status"] == "committed" and a["object_id"] and a["assertion_status"] == "asserted" and a["id"] != done.get("redated")
            and not (o.properties.get(a["property_id"]) and o.properties[a["property_id"]].cardinality == "one")]
    doubt = min(live, key=lambda a: (a["confidence"] if a["confidence"] is not None else 1.0, a["id"]), default=None)
    if doubt is not None:
        with st.acting("human", "Tomás Ortiz", "the speaker was talking about a different account"):
            svc.review.tag("fact", doubt["id"], "REJECTED", "Tomás Ortiz")
        done["rejected"] = doubt["id"]
    return done


def install(app: FastAPI, svc: Service, dep: list[Any]) -> None:
    r = APIRouter(prefix="/temporal", dependencies=dep, tags=["temporal"])

    @r.get("/film")
    def film_(focus: str = "", limit: int = 150) -> dict[str, Any]:
        """Every version of every fact in a slice of the graph, plus the steps of the knowledge axis: what a screen
        needs to show the graph at any (valid_at, tx_at) without asking again. `focus` is an entity id."""
        with S.view():  # always the whole record, whatever point the caller is looking at
            try:
                return film(svc, focus, limit)
            except KeyError as e:
                raise HTTPException(404, f"no such entity: {e}") from e

    app.include_router(r)
