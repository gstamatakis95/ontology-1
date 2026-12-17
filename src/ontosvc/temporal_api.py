"""The two time axes over HTTP.

Two things live here. `TimeTravel` is a middleware: any GET with `valid_at` and/or `tx_at` in its query
string (or the `X-Valid-At` / `X-Tx-At` headers) is answered as of that point of the plane, by every
existing route, with no change to the route. `valid_at` is a day or instant in the world, `tx_at` an
instant of our own knowledge. A write sent with either is refused: the past is read-only.

The `/temporal` routes are the queries that need more than one point: history of one thing, ranges on
either axis, what was learned in a window, the difference between two points, an entity's timeline and
the valid-by-transaction plane of one property. They also carry the writes that are about time itself:
setting a valid interval by hand, deleting a source with its cascade, and merging duplicate facts.
"""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qsl

from fastapi import APIRouter, FastAPI, HTTPException, Response
from pydantic import BaseModel

from . import bitemporal as bt
from . import store as S
from .cascade import delete_document
from .dedupe import find_duplicates, merge_duplicates
from .service import Service

NO_VIEW = ("/ui/team/pulse", "/ui/team/me", "/ui/team/notifications", "/temporal/diff", "/app/", "/health")


class TimeTravel:
    def __init__(self, app: Any, svc: Any = None):
        self.app, self.svc = app, svc

    def history(self) -> Any:
        """With Elasticsearch configured, the past is read from its version index and the write database is left alone."""
        search = getattr(self.svc, "search", None)
        return search.history if search is not None and search.enabled else None

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        qs = dict(parse_qsl(scope.get("query_string", b"").decode()))
        hd = {k.decode().lower(): v.decode("latin-1") for k, v in scope["headers"]}
        valid_at, tx_at = qs.get("valid_at") or hd.get("x-valid-at"), qs.get("tx_at") or hd.get("x-tx-at")
        path = scope.get("path", "")
        if not (valid_at or tx_at) or path.startswith(NO_VIEW):
            return await self.app(scope, receive, send)
        try:
            point = bt.Point.of(valid_at, tx_at)
        except ValueError as e:
            return await _reply(send, 400, {"detail": f"valid_at and tx_at must be ISO-8601 dates or instants: {e}"})
        if scope["method"] not in ("GET", "HEAD", "OPTIONS") and not path.startswith("/temporal/sparql"):
            return await _reply(send, 409, {"detail": "this request names a point in time (valid_at / tx_at); the past is read-only"})
        with S.view(point.valid_at, point.tx_at, history=self.history()):
            await self.app(scope, receive, send)


async def _reply(send: Any, status: int, body: dict[str, Any]) -> None:
    raw = json.dumps(body).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode())]})
    await send({"type": "http.response.body", "body": raw})


class ValidityIn(BaseModel):
    valid_from: str | None = None
    valid_to: str | None = None
    reviewer: str = "reviewer"
    reason: str = ""


class SparqlIn(BaseModel):
    query: str
    history: bool = False  # also load every version of every fact as a statement with its two intervals


class Labels:
    """Names for ids, read from current belief so that an old version still shows a readable label."""

    def __init__(self, store: S.Store):
        self.ents = {e["id"]: e for e in store.raw_rows(S.entities)}
        with S.view():
            self.o = store.ontology()

    def ent(self, eid: str | None) -> str | None:
        seen: set[str] = set()
        while eid and eid in self.ents and eid not in seen:
            seen.add(eid)
            e = self.ents[eid]
            if e["status"] != "merged" or not e["merged_into"]:
                return e["name"]
            eid = e["merged_into"]
        return None

    def prop(self, pid: str) -> str:
        p = self.o.properties.get(self.o.resolve(pid) or pid)
        return p.label if p else pid

    def fact(self, d: dict[str, Any]) -> dict[str, Any]:
        return {"id": d.get("id"), "subject_id": d.get("subject_id"), "subject": self.ent(d.get("subject_id")),
                "property_id": d.get("property_id"), "property": self.prop(d.get("property_id") or ""),
                "object_id": d.get("object_id"), "value": self.ent(d["object_id"]) if d.get("object_id") else d.get("value_norm") or d.get("value"),
                "assertion_status": d.get("assertion_status"), "state": d.get("status"), "confidence": d.get("confidence"),
                "origin": d.get("origin"), "locked": bool(d.get("locked")), "merged_into": d.get("merged_into"),
                "temporal": (d.get("features") or {}).get("temporal")}

    def describe(self, kind: str, d: dict[str, Any]) -> str:
        if kind == "assertions":
            f = self.fact(d)
            return f"{f['subject']} · {f['property']} · {f['value']}"
        if kind in ("class", "property"):
            return d.get("label") or d.get("id") or ""
        return str(d.get("name") or d.get("title") or d.get("label") or d.get("quote") or d.get("tag") or d.get("text") or d.get("id") or "")[:140]


def _version(v: dict[str, Any], lab: Labels, data: bool = True) -> dict[str, Any]:
    out = {k: v[k] for k in ("vid", "kind", "id", "valid_from", "valid_to", "tx_from", "tx_to", "author_kind", "author", "reason", "prev_vid")}
    out["label"] = lab.describe(v["kind"], v["data"] or {})
    if v["kind"] == "assertions":
        out["fact"] = lab.fact(v["data"] or {})
    if "changed" in v:
        out["changed"] = v["changed"]
    if data:
        out["data"] = v["data"]
    return out


def timeline(store: S.Store, entity_id: str, tx_at: str | None = None, T: Any = None) -> dict[str, Any]:
    """An entity along valid time, as believed at `tx_at`: one lane per property, one bar per fact."""
    T, lab = T or store.temporal, Labels(store)
    tx_at = bt.norm_time(tx_at)
    slices = [v for v in T.snapshot("entities", None, tx_at) if v["id"] == entity_id]
    if not slices:
        hist = T.history("entities", entity_id)
        if not hist:
            raise KeyError(entity_id)
    lanes: dict[str, dict[str, Any]] = {}
    marks: set[str] = set()
    for v in T.facts_of(entity_id):
        d = v["data"]
        marks.add(v["tx_from"])
        if v["tx_to"]:
            marks.add(v["tx_to"])
        if not ((tx_at is None and v["tx_to"] is None) or (tx_at is not None and bt.contains(v["tx_from"], v["tx_to"], tx_at))):
            continue
        if d.get("status") in ("merged",):
            continue
        inverse = d.get("object_id") == entity_id and d.get("subject_id") != entity_id
        key = d["property_id"] + ("~" if inverse else "")
        p = lab.o.properties.get(lab.o.resolve(d["property_id"]) or "")
        lane = lanes.setdefault(key, {"property_id": d["property_id"], "property": lab.prop(d["property_id"]), "inverse": inverse,
                                      "cardinality": p.cardinality if p else None, "bars": []})
        f = lab.fact(d)
        lane["bars"].append({"id": v["id"], "vid": v["vid"], "valid_from": v["valid_from"], "valid_to": v["valid_to"],
                             "tx_from": v["tx_from"], "value": f["subject"] if inverse else f["value"], "state": f["state"],
                             "assertion_status": f["assertion_status"], "origin": f["origin"], "locked": f["locked"],
                             "confidence": f["confidence"], "author_kind": v["author_kind"], "temporal": f["temporal"]})
    for lane in lanes.values():
        lane["bars"].sort(key=lambda b: (bt.lo(b["valid_from"]), b["tx_from"]))
    return {"entity": {"id": entity_id, "name": lab.ent(entity_id),
                       "slices": [{"valid_from": v["valid_from"], "valid_to": v["valid_to"], "name": v["data"].get("name"),
                                   "class_id": v["data"].get("class_id"), "status": v["data"].get("status"), "tx_from": v["tx_from"]}
                                  for v in sorted(slices, key=lambda v: bt.lo(v["valid_from"]))]},
            "tx_at": tx_at, "lanes": sorted(lanes.values(), key=lambda x: (x["inverse"], x["property"])),
            "tx_marks": sorted(marks)}


def plane(store: S.Store, entity_id: str, property_id: str, T: Any = None) -> dict[str, Any]:
    """Every version of every fact of one subject and property, as rectangles of the valid-by-transaction plane."""
    lab = Labels(store)
    rects = []
    for v in (T or store.temporal).facts_of(entity_id, property_id, as_subject=True):
        d = v["data"]
        f = lab.fact(d)
        rects.append({"id": v["id"], "vid": v["vid"], "value": f["value"], "state": f["state"], "assertion_status": f["assertion_status"],
                      "valid_from": v["valid_from"], "valid_to": v["valid_to"], "tx_from": v["tx_from"], "tx_to": v["tx_to"],
                      "author_kind": v["author_kind"], "author": v["author"], "reason": v["reason"]})
    return {"entity": lab.ent(entity_id), "property": lab.prop(property_id), "rects": rects}


def set_fact_validity(svc: Service, fid: str, body: ValidityIn) -> dict[str, Any]:
    """A person states when a fact held. The fact is locked, so no later run moves the interval."""
    st = svc.store
    a = st.get(S.assertions, fid)
    if a is None:
        raise KeyError(fid)
    vf, vt = bt.norm_time(body.valid_from), bt.norm_time(body.valid_to)
    if vf and vt and vf >= vt:
        raise ValueError("valid_from must be before valid_to")
    with st.acting("human", body.reviewer, body.reason or "valid interval set by hand", atomic=True):
        vals: dict[str, Any] = {"valid_from": vf, "valid_to": vt, "locked": True}
        if a["status"] in ("committed", "superseded"):
            vals["status"] = "superseded" if vt and vt <= bt.today() else "committed"
        st.update(S.assertions, S.assertions.c.id == fid, **vals)
        st.set_tag("fact", fid, "REVIEWED", body.reviewer)
        st.log_abox({"op": "set_validity", "id": fid, "valid_from": vf, "valid_to": vt, "reason": body.reason}, "human", body.reviewer)
        p = st.ontology().properties.get(a["property_id"])
        if p is not None and p.cardinality == "one" and a["assertion_status"] == "asserted":
            from .cascade import retime

            retime(st, a["subject_id"], a["property_id"])
    return {"id": fid, "valid_from": vf, "valid_to": vt}


def install(app: FastAPI, svc: Service, dep: list[Any]) -> None:
    st = svc.store

    class _Log:
        """The version log as the read routes see it: from Elasticsearch when it serves it, else from the table."""
        def __getattr__(self, name: str) -> Any:
            return getattr(st.temporal if name == "check" else svc.history(), name)

    T: Any = _Log()
    r = APIRouter(prefix="/temporal", dependencies=dep, tags=["temporal"])

    def guard(fn: Any, *a: Any, **kw: Any) -> Any:
        try:
            return fn(*a, **kw)
        except KeyError as e:
            raise HTTPException(404, f"not found: {e}") from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    def point() -> bt.Point:
        return S.current_view() or bt.Point()

    @r.get("/axes")
    def axes() -> dict[str, Any]:
        """Extent of both axes and the moments belief changed."""
        return {**T.axes(), "now": bt.today()}

    @r.get("/snapshot/{kind}")
    def snapshot(kind: str, limit: int = 1000, world: bool = True) -> dict[str, Any]:
        """Versions of `kind` believed at tx_at and true at valid_at (both from the query string; default now)."""
        p, lab = point(), Labels(st)
        vs = T.snapshot(kind, p.valid_at, p.tx_at, valid_filter=world)
        return {"kind": kind, "valid_at": p.valid_at, "tx_at": p.tx_at, "total": len(vs), "items": [_version(v, lab) for v in vs[:limit]]}

    @r.get("/history/{kind}/{id_}")
    def history(kind: str, id_: str) -> dict[str, Any]:
        """Every version of one thing: what we believed, from when to when, who changed it and why."""
        lab = Labels(st)
        vs = T.history({"fact": "assertions", "entity": "entities"}.get(kind, kind), id_)
        if not vs:
            raise HTTPException(404, "no versions")
        return {"kind": kind, "id": id_, "versions": [_version(v, lab) for v in vs]}

    @r.get("/range")
    def range_(kind: str | None = None, valid_from: str | None = None, valid_to: str | None = None,
               tx_from: str | None = None, tx_to: str | None = None, limit: int = 1000) -> dict[str, Any]:
        """Versions overlapping a valid-time range and a transaction-time range."""
        lab = Labels(st)
        vs = guard(lambda: T.range(kind, bt.norm_time(valid_from), bt.norm_time(valid_to), bt.norm_time(tx_from), bt.norm_time(tx_to), limit))
        return {"total": len(vs), "items": [_version(v, lab, data=False) for v in vs]}

    @r.get("/learned")
    def learned(tx_from: str | None = None, tx_to: str | None = None, kind: str | None = None, limit: int = 500) -> dict[str, Any]:
        """What was discovered, corrected or retired in a window of transaction time."""
        lab = Labels(st)
        vs = guard(lambda: T.learned(bt.norm_time(tx_from), bt.norm_time(tx_to), kind, limit))
        return {"total": len(vs), "items": [_version(v, lab, data=False) for v in vs]}

    @r.get("/diff")
    def diff(kind: str = "assertions", from_valid: str | None = None, from_tx: str | None = None,
             to_valid: str | None = None, to_tx: str | None = None) -> dict[str, Any]:
        """What differs between two points of the plane. Same tx, two valid times: how the world changed.
        Same valid time, two tx: what we learned or corrected about that moment."""
        lab = Labels(st)
        a, b = guard(bt.Point.of, from_valid, from_tx), guard(bt.Point.of, to_valid, to_tx)
        d = T.diff({"fact": "assertions", "entity": "entities"}.get(kind, kind), a, b)
        if kind in ("assertions", "fact"):  # a fact that is merged, retracted or rejected is not part of either world
            dead = ("merged", "retracted", "rejected")
            d["added"] = [v for v in d["added"] if v["data"].get("status") not in dead]
            d["removed"] = [v for v in d["removed"] if v["data"].get("status") not in dead]
        return {"kind": kind, "from": a.__dict__, "to": b.__dict__,
                "added": [_version(v, lab, data=False) for v in d["added"]],
                "removed": [_version(v, lab, data=False) for v in d["removed"]],
                "changed": [{**{k: c[k] for k in ("id", "fields", "author_kind", "author", "reason")},
                             "label": lab.describe({"fact": "assertions"}.get(kind, kind), c["data"])} for c in d["changed"]]}

    @r.get("/timeline/{entity_id}")
    def timeline_(entity_id: str) -> dict[str, Any]:
        return guard(timeline, st, entity_id, point().tx_at, svc.history())

    @r.get("/plane/{entity_id}/{property_id}")
    def plane_(entity_id: str, property_id: str) -> dict[str, Any]:
        return plane(st, entity_id, property_id, svc.history())

    @r.get("/check")
    def check() -> dict[str, Any]:
        """The structural invariants of the version log. Empty lists mean they hold."""
        bad = T.check([t for t in S.md.sorted_tables if st.versioned(t)])
        return {"ok": not any(bad.values()), "violations": {k: v[:50] for k, v in bad.items()}}

    @r.post("/facts/{fid}/validity")
    def fact_validity(fid: str, body: ValidityIn) -> dict[str, Any]:
        return guard(set_fact_validity, svc, fid, body)

    @r.post("/entities/{eid}/validity")
    def entity_validity(eid: str, body: ValidityIn) -> dict[str, Any]:
        """When the entity itself existed in the world."""
        e = st.entity(eid)
        if e is None:
            raise HTTPException(404, "no such entity")
        vf, vt = guard(bt.norm_time, body.valid_from), guard(bt.norm_time, body.valid_to)
        with st.acting("human", body.reviewer, body.reason or "valid interval set by hand"):
            st.update(S.entities, S.entities.c.id == e["id"], valid_from=vf, valid_to=vt, locked=True)
            st.set_tag("entity", e["id"], "REVIEWED", body.reviewer)
        return {"id": e["id"], "valid_from": vf, "valid_to": vt}

    @r.get("/duplicates")
    def duplicates() -> list[dict[str, Any]]:
        lab = Labels(st)
        return [{"survivor": lab.fact(g[0]), "duplicates": [lab.fact(x) for x in g[1:]]} for g in find_duplicates(st)]

    @r.post("/duplicates/merge")
    def merge_dupes(reviewer: str = "reviewer") -> dict[str, Any]:
        with st.acting("human", reviewer, "merge near-duplicate facts"):
            return merge_duplicates(st, reason="near-duplicate facts")

    @r.post("/sparql")
    def sparql(body: SparqlIn) -> dict[str, Any]:
        """Read-only SPARQL over the knowledge base at the viewed point. With `history`, every version of every
        fact is also present as an rdf:Statement carrying bt:validFrom, bt:validTo, bt:txFrom and bt:txTo."""
        from .export import kb_graph, kb_history_graph

        if not body.query.lstrip().lower().startswith(("select", "prefix", "ask")):
            raise HTTPException(400, "only SELECT and ASK queries are allowed")
        g = kb_graph(st, st.ontology())
        if body.history:
            g += kb_history_graph(st)
        try:
            res = g.query(body.query)
        except Exception as e:
            raise HTTPException(400, str(e)[:400]) from e
        if res.type == "ASK":
            return {"ask": bool(res.askAnswer)}
        return {"vars": [str(v) for v in res.vars or []], "rows": [[None if x is None else str(x) for x in row] for row in list(res)[:1000]]}

    @r.get("/export")
    def export_history(format: str = "turtle") -> Response:
        """The whole bitemporal knowledge base as RDF: schema element versions and fact versions with both intervals."""
        from .export import kb_history_graph, schema_history_graph

        g = schema_history_graph(st) + kb_history_graph(st)
        from .export import instance_review

        instance_review(g, st)  # the review status of each fact, on its current version
        return Response(g.serialize(format="trig" if format == "trig" else "turtle"), media_type="text/turtle")

    @r.get("/es")
    def es() -> dict[str, Any]:
        """Mapping and query shape for serving these reads from Elasticsearch (one document per version)."""
        sample = T.range("assertions", limit=1)
        return {"mapping": bt.ES_MAPPING, "example_document": bt.es_doc(sample[0]) if sample else None,
                "example_query": bt.es_query("assertions", "2026-05-01", "2026-06-05T00:00:00+00:00")}

    app.include_router(r)

    @app.delete("/documents/{doc_id}", dependencies=dep, tags=["temporal"])
    def remove_document(doc_id: str, reviewer: str = "reviewer", purge: bool = False) -> dict[str, Any]:
        """Delete a source and cascade: its evidence and mentions leave current belief, facts with no other source
        are retracted, cut timelines are rejoined. History stays unless `purge` erases the stored text."""
        return guard(delete_document, st, doc_id, reviewer, "human", purge)

    app.add_middleware(TimeTravel, svc=svc)
