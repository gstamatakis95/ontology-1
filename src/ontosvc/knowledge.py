"""The passes that run over the whole knowledge base after population, and their HTTP routes.

    population  ->  entity resolution  ->  contradiction handling  ->  entity summaries

Each pass is idempotent and reads the store as it finds it, so they can also be run on their own, in any order, at any
time (eventual consistency: a later run brings everything in line). None of them calls a model unless it is switched
to `model` mode in the environment:

    ONTOSVC_RESOLUTION     auto (merge strong pairs, suggest the rest) | suggest (never merge) | off
    ONTOSVC_CONTRADICTION  rules | model | off
    ONTOSVC_SUMMARIES      template | model | off
"""
from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from . import contradiction as C
from . import resolution as R
from . import store as S
from . import summaries as M


def modes() -> dict[str, str]:
    return {"resolution": os.environ.get("ONTOSVC_RESOLUTION", "auto"),
            "contradiction": os.environ.get("ONTOSVC_CONTRADICTION", "rules"),
            "summaries": os.environ.get("ONTOSVC_SUMMARIES", "template")}


def after_population(store: S.Store, backend: Any = None, only: list[str] | None = None) -> dict[str, Any]:
    """Run the passes in order. Returns one stats dict per pass."""
    m, out = modes(), {}
    todo = only or ["resolution", "contradiction", "summaries"]
    if "resolution" in todo and m["resolution"] != "off":
        out["resolution"] = R.Resolver(store, R.ResParams(auto_merge=m["resolution"] == "auto")).run()
    if "contradiction" in todo and m["contradiction"] != "off":
        out["contradiction"] = C.Contradictions(store, backend, m["contradiction"]).run()
    if "summaries" in todo and m["summaries"] != "off":
        out["summaries"] = M.Summaries(store, backend, m["summaries"]).refresh()
    return out


def describe_item(store: S.Store, item: dict[str, Any]) -> dict[str, Any]:
    """What the review queue shows for a `duplicate` or `contradiction` item."""
    p = item["payload"] or {}
    if item["kind"] == "duplicate":
        o = store.ontology()
        ents = [store.entity(i) for i in p.get("pair", [])]
        return {"pair": [{"id": e["id"], "name": e["name"], "aliases": e["aliases"], "class_id": e["class_id"],
                          "class": o.classes[e["class_id"]].label if e["class_id"] in o.classes else None}
                         for e in ents if e], "evidence": p.get("evidence", {}),
                "resolved": len({e["id"] for e in ents if e}) < 2}
    if item["kind"] == "contradiction":
        o = store.ontology()
        facts = []
        for aid in p.get("pair", []):
            a = store.get(S.assertions, aid)
            if a is None:
                continue
            s, ob = store.entity(a["subject_id"]), (store.entity(a["object_id"]) if a["object_id"] else None)
            pr = o.properties.get(a["property_id"])
            facts.append({"id": a["id"], "subject": s["name"] if s else None, "property": pr.label if pr else a["property_id"],
                          "object": ob["name"] if ob else (a["value_norm"] or a["value"]), "assertion_status": a["assertion_status"],
                          "valid_from": a["valid_from"], "valid_to": a["valid_to"], "locked": a["locked"],
                          "quotes": [e["quote"] for e in store.evidence_for(a["id"])[:2]]})
        return {"newer": facts[0] if facts else None, "older": facts[1] if len(facts) > 1 else None, "reason": p.get("reason"),
                "detail": p.get("detail"), "note": p.get("note"), "valid_to": p.get("valid_to")}
    return {}


class SummaryText(BaseModel):
    text: str
    reviewer: str = "reviewer"


class Who(BaseModel):
    reviewer: str = "reviewer"


def build_knowledge_router(svc: Any, dep: list[Any]) -> APIRouter:
    r = APIRouter(dependencies=dep, tags=["knowledge"])
    st = svc.store

    def guard(fn: Any, *a: Any, **kw: Any) -> Any:
        try:
            return fn(*a, **kw)
        except KeyError as e:
            raise HTTPException(404, f"not found: {e}") from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    def summ() -> M.Summaries:
        return M.Summaries(st, svc.backend, modes()["summaries"] if modes()["summaries"] != "off" else "template")

    @r.post("/knowledge/run")
    def run(only: str = "") -> dict[str, Any]:
        """Run entity resolution, contradiction handling and the summary refresh now (all three, or `only=a,b`)."""
        return after_population(st, svc.backend, [x for x in only.split(",") if x] or None)

    # ---- summaries -------------------------------------------------------------------------
    @r.get("/entities/{eid}/summary")
    def summary(eid: str) -> dict[str, Any]:
        if st.entity(eid) is None:
            raise HTTPException(404, "no such entity")
        return summ().get(eid) or {"entity_id": eid, "text": "", "sentences": [], "proof_count": 0, "fact_count": 0, "version": 0,
                                   "stale": False, "locked": False}

    @r.get("/entities/{eid}/summary/history")
    def summary_history(eid: str) -> list[dict[str, Any]]:
        return summ().history(eid)

    @r.post("/entities/{eid}/summary/refresh")
    def summary_refresh(eid: str) -> dict[str, Any]:
        e = st.entity(eid)
        if e is None:
            raise HTTPException(404, "no such entity")
        s = summ()
        s.refresh([e["id"]])
        return s.get(e["id"]) or {"entity_id": e["id"], "text": "", "sentences": []}

    @r.put("/entities/{eid}/summary")
    def summary_write(eid: str, body: SummaryText) -> dict[str, Any]:
        return guard(summ().write, eid, body.text, body.reviewer)

    @r.post("/entities/{eid}/summary/release")
    def summary_release(eid: str, body: Who) -> dict[str, Any]:
        return guard(summ().release, eid, body.reviewer) or {}

    # ---- entity resolution -----------------------------------------------------------------
    @r.get("/resolution/candidates")
    def candidates(limit: int = 100) -> list[dict[str, Any]]:
        """Scored pairs with the evidence for each, and what a run would do with them. Changes nothing."""
        res = R.Resolver(st)
        out = []
        for ev in res.candidates()[:limit]:
            out.append({**ev, "names": [res.ents[ev["a"]]["name"], res.ents[ev["b"]]["name"]], "decision": res.decision(ev)})
        return out

    @r.get("/resolution/merges")
    def merges(status: str = "", entity_id: str = "") -> list[dict[str, Any]]:
        S.md.create_all(st.engine)
        w = [R.entity_merges.c.status == status] if status else []
        if entity_id:
            w.append((R.entity_merges.c.target_id == entity_id) | (R.entity_merges.c.source_id == entity_id))
        rows = st.rows(R.entity_merges, *w, order=R.entity_merges.c.created_at.desc(), limit=200)
        names = {e["id"]: e["name"] for e in st.rows(S.entities, S.entities.c.id.in_([x for m in rows for x in (m["source_id"], m["target_id"])]))} if rows else {}
        return [{**m, "source_name": names.get(m["source_id"]), "target_name": names.get(m["target_id"])} for m in rows]

    @r.post("/resolution/merges/{merge_id}/undo")
    def merge_undo(merge_id: str, body: Who) -> dict[str, Any]:
        out = guard(R.undo_merge, st, merge_id, body.reviewer)
        summ().refresh()
        return out

    # ---- contradictions --------------------------------------------------------------------
    @r.get("/contradictions")
    def contradictions(assertion_id: str = "", entity_id: str = "", status: str = "applied") -> list[dict[str, Any]]:
        """Facts whose validity was ended by a newer fact, with both facts and the wording that decided."""
        out = []
        mine = None
        if entity_id:
            mine = {a["id"] for a in st.rows(S.assertions, (S.assertions.c.subject_id == entity_id) | (S.assertions.c.object_id == entity_id))}
        for l in C.links(st, assertion_id or None, status or None):
            if mine is not None and l["b_id"] not in mine:
                continue
            d = describe_item(st, {"kind": "contradiction", "payload": {"pair": [l["a_id"], l["b_id"]], "reason": l["reason"],
                                                                         "detail": l["detail"], "valid_to": l["ended_at"]}})
            out.append({**l, "newer": d["newer"], "older": d["older"]})
        return out

    @r.post("/contradictions/{link_id}/undo")
    def contradiction_undo(link_id: str, body: Who) -> dict[str, Any]:
        out = guard(C.undo, st, link_id, body.reviewer)
        summ().refresh()
        return out

    return r
