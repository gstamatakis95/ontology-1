"""HTTP routes, the freshness middleware and the agent tools for search."""
from __future__ import annotations

from typing import Any

import anyio
from fastapi import APIRouter, HTTPException

from . import cdc
from .core import WANT_SEQ, When

COOKIE = "onto_sync"


def _when(valid_at: str | None, tx_at: str | None, valid_from: str | None, valid_to: str | None, tx_from: str | None, tx_to: str | None) -> When:
    try:
        return When(valid_at, tx_at, valid_from, valid_to, tx_from, tx_to)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


def _filters(class_id: str | None = None, review: str | None = None, property_id: str | None = None, entity_id: str | None = None,
             doc_id: str | None = None) -> dict[str, dict[str, Any]]:
    """Per read model, the exact-match filters that make sense for it."""
    rv = [r for r in (review or "").upper().split(",") if r]
    f: dict[str, dict[str, Any]] = {"entities": {}, "facts": {}, "chunks": {}, "schema": {}, "documents": {}}
    if class_id:
        f["entities"]["class_path"] = class_id
        f["facts"]["classes"] = class_id
    if rv:
        f["entities"]["review"] = f["facts"]["review"] = f["schema"]["review"] = rv
    if property_id:
        f["facts"]["property_id"] = property_id
    if entity_id:
        f["facts"]["ends"] = entity_id
    if doc_id:
        f["facts"]["doc_ids"] = doc_id
        f["chunks"]["doc_id"] = doc_id
    return f


def run_search(svc: Any, q: str, kinds: list[str] | None, mode: str, limit: int, filters: dict[str, dict[str, Any]], when: When,
               budget_tokens: int | None, trace: bool) -> dict[str, Any]:
    """One hybrid search per kind (filters differ by kind), merged into one ranked list."""
    kinds = kinds or ["entities", "facts", "chunks", "schema"]
    s = svc.search
    if when.travels and s.enabled:
        return s.search(q, ["versions"], mode, limit, None, when, budget_tokens, trace)
    parts = [s.search(q, [k], mode, limit, filters.get(k) or None, when, None, trace) for k in kinds]
    merged = sorted((r for p in parts for r in p["results"]), key=lambda r: (-r["score"], r["id"]))[:limit]
    out: dict[str, Any] = {"query": q.strip(), "results": merged, "by_kind": {k: v for p in parts for k, v in p["by_kind"].items()}}
    if budget_tokens:
        used, kept = 0, []
        for r in merged:
            cost = max(1, len((r.get("text") or "") + (r.get("label") or "")) // 4)
            if kept and used + cost > budget_tokens:
                break
            kept.append(r)
            used += cost
        out.update(results=kept, tokens=used, budget_tokens=budget_tokens)
    if trace:
        out["trace"] = {**parts[0]["trace"], "retrievers": [x for p in parts for x in p["trace"]["retrievers"]],
                        "took_ms": round(sum(p["trace"].get("took_ms", 0) for p in parts), 1)} if parts and "trace" in parts[0] else {}
    return out


def build_router(svc: Any, dep: list[Any]) -> APIRouter:
    r = APIRouter(prefix="/search", dependencies=dep, tags=["search"])

    def views() -> Any:
        if not svc.search.enabled:
            raise HTTPException(409, "This needs Elasticsearch (set ONTOSVC_ES_URL).")
        from .views import Views

        return Views(svc)

    @r.get("")
    def search(q: str, kinds: str = "", mode: str = "hybrid", limit: int = 10, class_id: str | None = None, review: str | None = None,
               property_id: str | None = None, entity_id: str | None = None, doc_id: str | None = None, valid_at: str | None = None,
               tx_at: str | None = None, valid_from: str | None = None, valid_to: str | None = None, tx_from: str | None = None,
               tx_to: str | None = None, budget_tokens: int | None = None, trace: bool = False) -> dict[str, Any]:
        """Hybrid search over entities, facts, source passages and the schema: BM25 and vector retrieval fused by reciprocal rank.
        `valid_*` and `tx_*` restrict by valid time and transaction time, as a point (`_at`) or a period (`_from`, `_to`)."""
        try:
            return run_search(svc, q, [k for k in kinds.split(",") if k] or None, mode, max(1, min(limit, 200)),
                              _filters(class_id, review, property_id, entity_id, doc_id), _when(valid_at, tx_at, valid_from, valid_to, tx_from, tx_to),
                              budget_tokens, trace)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @r.get("/status")
    def status() -> dict[str, Any]:
        """Which engine answers, index and row counts per read model, and how far the change stream has got."""
        return svc.search.status()

    @r.post("/reindex")
    def reindex(kinds: str = "") -> dict[str, int]:
        """Rebuild read models from the database into new indices and switch over."""
        views()
        return svc.search.reindex([k for k in kinds.split(",") if k] or None)

    @r.get("/asof/{kind}")
    def as_of(kind: str, q: str = "", valid_at: str | None = None, tx_at: str | None = None, valid_from: str | None = None,
              valid_to: str | None = None, tx_from: str | None = None, tx_to: str | None = None, subject_id: str | None = None,
              property_id: str | None = None, logical_id: str | None = None, offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """Beliefs of one kind (assertions, entities, evidence, review_tags) at a point or over a period of either time axis."""
        f = {k: v for k, v in (("subject_id", subject_id), ("property_id", property_id), ("logical_id", logical_id)) if v}
        return views().as_of(kind, _when(valid_at, tx_at, valid_from, valid_to, tx_from, tx_to), q, f, offset, limit)

    @r.get("/similar/{entity_id}")
    def similar(entity_id: str, limit: int = 10) -> list[dict[str, Any]]:
        """Entities that may be the same thing as this one."""
        v = views()
        d = v._entity_doc(entity_id)
        if d is None:
            raise HTTPException(404, f"not found: {entity_id}")
        return v.duplicates(d, svc.store.ontology(), limit)

    return r


class SyncMarker:
    """ASGI middleware for read-your-own-writes over an eventually consistent index.

    After a successful write it commits a numbered marker row; the number goes back to the caller in a cookie and a header.
    The marker flows through the change stream behind the write, so when the projector has applied marker n, the write is
    in Elasticsearch. A later read that carries n waits (ONTOSVC_SYNC_WAIT_MS at most) for it. A read with the header
    `x-onto-sync: now` waits for everything committed up to that moment. Nothing else ever waits."""

    def __init__(self, app: Any, svc: Any):
        self.app, self.svc = app, svc
        self._active: bool | None = None

    def active(self) -> bool:
        if self._active is None:
            st = self.svc.store
            self._active = bool(self.svc.search.enabled and cdc.is_postgres(st) and "cdc_marks" in __import__("sqlalchemy").inspect(st.engine).get_table_names())
        return self._active

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not self.active():
            return await self.app(scope, receive, send)
        if scope["method"] in ("GET", "HEAD", "OPTIONS"):
            want = ("", 0)
            for k, v in scope["headers"]:
                if k == b"x-onto-sync" and v == b"now":  # a script that wants to see everything committed so far
                    want = await anyio.to_thread.run_sync(cdc.bump_marker, self.svc.store)
                    break
                if k == b"x-onto-sync":
                    want = max(want, _mark(v.decode("latin-1")))
                elif k == b"cookie":
                    for part in v.decode("latin-1").split(";"):
                        name, _, val = part.strip().partition("=")
                        if name == COOKIE:
                            want = max(want, _mark(val))
            token = WANT_SEQ.set(want)
            try:
                return await self.app(scope, receive, send)
            finally:
                WANT_SEQ.reset(token)

        async def marked(msg: dict[str, Any]) -> None:
            if msg["type"] == "http.response.start" and msg["status"] < 400:
                try:
                    epoch, seq = await anyio.to_thread.run_sync(cdc.bump_marker, self.svc.store)
                    mark = f"{epoch}.{seq}"
                    msg = {**msg, "headers": [*msg.get("headers", []), (b"x-onto-sync", mark.encode()),
                                              (b"set-cookie", f"{COOKIE}={mark}; Path=/; SameSite=Lax".encode())]}
                except Exception:  # the marker is a courtesy; a write must not fail because of it
                    pass
            await send(msg)

        await self.app(scope, receive, marked)


def _mark(v: str) -> tuple[str, int]:
    epoch, _, seq = v.partition(".")
    return (epoch, int(seq)) if seq.isdigit() else ("", 0)


def register_tools(server: Any, svc: Any) -> None:
    """Retrieval tools for agents on the MCP server."""

    @server.tool()
    def search(query: str, kinds: list[str] | None = None, mode: str = "hybrid", limit: int = 10, budget_tokens: int | None = None,
               valid_at: str | None = None, tx_at: str | None = None, trace: bool = False) -> dict[str, Any]:
        """Hybrid search (keywords and meaning, fused by reciprocal rank) over entities, facts, source passages and the schema.
        kinds: any of entities, facts, chunks, schema, documents. budget_tokens caps the size of the answer.
        valid_at: only what held in the world at that time. tx_at: what the system believed at that time. trace: show which retriever found what."""
        return run_search(svc, query, kinds, mode, max(1, min(limit, 50)), {}, When(valid_at=valid_at, tx_at=tx_at), budget_tokens, trace)

    @server.tool()
    def search_facts(query: str, entity_id: str | None = None, property_id: str | None = None, class_id: str | None = None,
                     review: str | None = None, valid_at: str | None = None, limit: int = 15, budget_tokens: int | None = None,
                     trace: bool = False) -> dict[str, Any]:
        """Find facts by meaning or wording, each with confidence, review status, both time axes and up to three source quotes.
        Narrow by entity, property, class or review status (comma-separated: ACCEPTED, REVIEWED, UNREVIEWED)."""
        return run_search(svc, query, ["facts"], "hybrid", max(1, min(limit, 50)), _filters(class_id, review, property_id, entity_id),
                          When(valid_at=valid_at), budget_tokens, trace)

    @server.tool()
    def neighbours(entity_id: str, depth: int = 1, limit: int = 40) -> dict[str, Any]:
        """The entities linked to this one and the facts that link them, up to two steps away."""
        from ..graphview import GraphView

        g = GraphView(svc).graph(focus=entity_id, depth=depth, limit=max(2, min(limit, 200)))
        names = {n["id"]: n["name"] for n in g["nodes"]}
        return {"nodes": [{"id": n["id"], "name": n["name"], "class": n["class"], "more_neighbours": n["more"]} for n in g["nodes"]],
                "edges": [{"subject": names.get(e["source"]), "property": e["label"], "object": names.get(e["target"]), "facts": e["count"],
                           "confidence": e["confidence"], "review": e["review"]} for e in g["edges"]], "truncated": g["truncated"]}

    @server.tool()
    def facts_as_of(valid_at: str | None = None, tx_at: str | None = None, subject_id: str | None = None, property_id: str | None = None,
                    query: str = "", limit: int = 30) -> dict[str, Any]:
        """Time travel: the facts as the system believed them at tx_at (transaction time) that held in the world at valid_at (valid time).
        Leave tx_at out for the current belief. Needs Elasticsearch."""
        if not svc.search.enabled:
            return {"error": "time travel over search needs Elasticsearch"}
        from .views import Views

        f = {k: v for k, v in (("subject_id", subject_id), ("property_id", property_id)) if v}
        return Views(svc).as_of("assertions", When(valid_at=valid_at, tx_at=tx_at), query, f, 0, max(1, min(limit, 200)))
