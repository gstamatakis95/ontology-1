"""MCP server: lets an agent read the ontology and knowledge base and propose edits.

Agents get read tools and proposal tools only. A proposal lands in the same review queue as the
pipeline's own proposals; nothing an agent sends over MCP changes the accepted ontology directly.
Run with `ontosvc mcp` (stdio) and point an MCP client at it.

Every read tool takes `valid_at` (a day or instant in the world) and `tx_at` (an instant of our own knowledge)
and answers as of that point; left out, they mean now and latest belief. The temporal tools answer what a
single point cannot: the history of a fact, an entity's timeline, what changed between two points, and what
was learned in a window.
"""
from __future__ import annotations

from typing import Any

from . import store as S
from .service import Service


def build_server(service: Service | None = None) -> Any:
    try:
        from mcp.server.mcpserver import MCPServer  # mcp >= 2
    except ModuleNotFoundError:  # mcp 1.x
        from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[no-redef]

    svc = service or Service()
    st = svc.store
    server = MCPServer("ontology", instructions="Read the governed ontology and knowledge base. Edits are proposals for human review.")

    def at(fn: Any) -> Any:
        """Run a read tool at the (valid_at, tx_at) point it was called with."""
        import functools

        @functools.wraps(fn)
        def wrapped(*a: Any, valid_at: str | None = None, tx_at: str | None = None, **kw: Any) -> Any:
            try:
                with S.view(valid_at, tx_at, history=svc.search.history if svc.search.enabled else None):
                    return fn(*a, **kw)
            except ValueError as e:
                return {"error": str(e)}
        import inspect

        sig = inspect.signature(fn)
        extra = [inspect.Parameter(n, inspect.Parameter.KEYWORD_ONLY, default=None, annotation=str | None) for n in ("valid_at", "tx_at")]
        wrapped.__signature__ = sig.replace(parameters=[*sig.parameters.values(), *extra])  # type: ignore[attr-defined]
        wrapped.__annotations__ = {**fn.__annotations__, "valid_at": str | None, "tx_at": str | None}
        return wrapped

    @server.tool()
    @at
    def get_ontology(version: str | None = None) -> dict[str, Any]:
        """The accepted ontology: classes with parents and definitions, relations and attributes with domain and range.
        valid_at / tx_at: the ontology as it applied on a day in the world, as we had it at an instant."""
        o = st.ontology(version)
        v = svc.ontology_view(version)
        rv = {e["id"]: e["review"] for e in [*v["classes"], *v["properties"]]}
        lab = lambda i: o.classes[i].label if i in o.classes else i  # noqa: E731
        return {"version": o.version_str,
                "classes": [{"id": c.id, "label": c.label, "parent": lab(c.parent) if c.parent else None, "definition": c.definition,
                             "aliases": c.aliases, "locked": c.locked, "valid_from": c.valid_from, "valid_to": c.valid_to, "review": rv.get(c.id, "UNREVIEWED")} for c in o.active_classes()],
                "properties": [{"id": p.id, "label": p.label, "kind": p.kind, "domain": lab(p.domain), "range": lab(p.range),
                                "cardinality": p.cardinality, "definition": p.definition, "aliases": p.aliases, "review": rv.get(p.id, "UNREVIEWED")}
                               for p in o.active_properties()]}

    @server.tool()
    @at
    def search_entities(query: str, limit: int = 20) -> list[dict[str, Any]]:
        """Find entities by name. Returns id, name, class and aliases."""
        o = st.ontology()
        rows = st.rows(S.entities, S.entities.c.status == "active", S.entities.c.name.ilike(f"%{query}%"), limit=limit)
        return [{"id": e["id"], "name": e["name"], "class": o.classes[e["class_id"]].label if e["class_id"] in o.classes else None,
                 "aliases": e["aliases"]} for e in rows]

    @server.tool()
    @at
    def get_entity(entity_id: str) -> dict[str, Any]:
        """Everything known about one entity: a summary whose sentences cite source quotes, then its facts, their status
        and the source quotes that support them. Each fact carries valid_from / valid_to. With valid_at only the facts
        that held on that day are returned; with tx_at, what we believed at that instant."""
        v = svc.entity_view(entity_id)
        if v is None:
            return {"error": "no such entity"}
        sm = v.get("summary") or {}
        return {"id": v["id"], "name": v["name"], "class": v["class"], "review": v["review"],
                "summary": {"text": sm.get("text", ""), "proof_count": sm.get("proof_count", 0), "stale": sm.get("stale", False),
                            "sentences": [{"text": s["text"], "proof_count": s["proof_count"], "quotes": [q["quote"] for q in s["quotes"]]}
                                          for s in sm.get("sentences", [])]},
                "facts": [{"subject": a["subject"], "property": a["property"], "object": a["object"] or a["value_norm"],
                           "state": a["status"], "review": a["review"], "assertion_status": a["assertion_status"], "valid_from": a["valid_from"],
                           "valid_to": a["valid_to"], "confidence": a["confidence"],
                           "evidence": [e["quote"] for e in a["evidence"][:3]]} for a in v["assertions"] if a["status"] not in ("rejected", "merged", "retracted")]}

    @server.tool()
    @at
    def sparql(query: str, history: bool = False) -> dict[str, Any]:
        """Run a read-only SPARQL SELECT over the committed knowledge base: the facts that hold at valid_at as
        believed at tx_at (default: now). With history=true every version of every fact is also loaded as an
        rdf:Statement with bt:validFrom, bt:validTo, bt:txFrom, bt:txTo (prefix bt: <https://ontosvc.example/bitemporal#>),
        so a query can range over both time axes."""
        from .export import kb_graph, kb_history_graph

        if not query.lstrip().lower().startswith(("select", "prefix", "ask")):
            return {"error": "only SELECT and ASK queries are allowed"}
        try:
            g = kb_graph(st, st.ontology())
            if history:
                g += kb_history_graph(st)
            res = g.query(query)
            return {"rows": [[str(x) for x in row] for row in list(res)[:200]]}
        except Exception as e:
            return {"error": str(e)[:400]}

    @server.tool()
    def fact_history(fact_id: str) -> dict[str, Any]:
        """Every version of one fact, oldest belief first: its valid interval, when we believed it (tx_from, tx_to),
        who changed it, why, and which fields changed."""
        from .temporal_api import Labels, _version

        lab = Labels(st)
        vs = svc.history().history("assertions", fact_id)
        return {"id": fact_id, "versions": [_version(v, lab, data=False) for v in vs]} if vs else {"error": "no such fact"}

    @server.tool()
    def entity_timeline(entity_id: str, tx_at: str | None = None) -> dict[str, Any]:
        """One entity along valid time: for each property, the values it had and from when to when, as believed at tx_at."""
        from .temporal_api import timeline

        try:
            return timeline(st, entity_id, tx_at)
        except KeyError:
            return {"error": "no such entity"}

    @server.tool()
    def diff_points(from_valid: str | None = None, from_tx: str | None = None, to_valid: str | None = None,
                    to_tx: str | None = None, kind: str = "assertions") -> dict[str, Any]:
        """What differs between two points in time. Vary valid time to see how the world changed; vary tx time to see
        what we learned or corrected. kind: assertions, entities, class, property, evidence, review_tags."""
        from .temporal_api import Labels, _version

        lab = Labels(st)
        try:
            d = svc.history().diff(kind, S.bt.Point.of(from_valid, from_tx), S.bt.Point.of(to_valid, to_tx))
        except ValueError as e:
            return {"error": str(e)}
        return {"added": [_version(v, lab, data=False) for v in d["added"][:200]],
                "removed": [_version(v, lab, data=False) for v in d["removed"][:200]],
                "changed": [{"id": c["id"], "label": lab.describe(kind, c["data"]), "fields": c["fields"], "by": c["author"],
                             "reason": c["reason"]} for c in d["changed"][:200]]}

    @server.tool()
    def what_changed(tx_from: str, tx_to: str | None = None, kind: str | None = "assertions", limit: int = 100) -> list[dict[str, Any]]:
        """Versions that began in a window of transaction time: what was discovered, corrected or retired then."""
        from .temporal_api import Labels, _version

        lab = Labels(st)
        return [_version(v, lab, data=False) for v in svc.history().learned(S.bt.norm_time(tx_from), S.bt.norm_time(tx_to), kind, limit)]

    @server.tool()
    def facts_in_range(valid_from: str | None = None, valid_to: str | None = None, tx_from: str | None = None,
                       tx_to: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """Fact versions whose valid interval overlaps [valid_from, valid_to) and whose belief interval overlaps [tx_from, tx_to)."""
        from .temporal_api import Labels, _version

        lab = Labels(st)
        n = S.bt.norm_time
        return [_version(v, lab, data=False) for v in svc.history().range("assertions", n(valid_from), n(valid_to), n(tx_from), n(tx_to), limit)]

    @server.tool()
    def propose_edit(request: str, author: str = "agent") -> dict[str, Any]:
        """Propose an ontology edit in plain language (rename, merge, split, move under, add class, define).
        Creates a draft change set for a human to approve; returns the parsed operations and a diff."""
        return svc.review.curator(request, f"mcp:{author}")

    @server.tool()
    def review_queue(limit: int = 20) -> list[dict[str, Any]]:
        """Facts waiting for human review, most useful first."""
        return [{"id": i["id"], "kind": i["kind"], "confidence": i["confidence"], "fact": i.get("fact"), "payload": i["payload"]}
                for i in svc.review_queue("open", None, limit)]

    @server.tool()
    def service_metrics() -> dict[str, Any]:
        """Counts and review-effort numbers."""
        return svc.metrics()

    from .search.api import register_tools

    register_tools(server, svc)  # hybrid search, fact search with a token budget and a trace, neighbours, time travel
    from .ask import register_tools as register_ask

    register_ask(server, svc)  # a question in plain words, answered with numbered facts and their quotes
    return server


def main() -> None:
    build_server().run("stdio")
