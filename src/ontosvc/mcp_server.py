"""MCP server: lets an agent read the ontology and knowledge base and propose edits.

Agents get read tools and proposal tools only. A proposal lands in the same review queue as the
pipeline's own proposals; nothing an agent sends over MCP changes the accepted ontology directly.
Run with `ontosvc mcp` (stdio) and point an MCP client at it.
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

    @server.tool()
    def get_ontology(version: str | None = None) -> dict[str, Any]:
        """The accepted ontology: classes with parents and definitions, relations and attributes with domain and range."""
        o = st.ontology(version)
        v = svc.ontology_view(version)
        rv = {e["id"]: e["review"] for e in [*v["classes"], *v["properties"]]}
        lab = lambda i: o.classes[i].label if i in o.classes else i  # noqa: E731
        return {"version": o.version_str,
                "classes": [{"id": c.id, "label": c.label, "parent": lab(c.parent) if c.parent else None, "definition": c.definition,
                             "aliases": c.aliases, "locked": c.locked, "review": rv.get(c.id, "UNREVIEWED")} for c in o.active_classes()],
                "properties": [{"id": p.id, "label": p.label, "kind": p.kind, "domain": lab(p.domain), "range": lab(p.range),
                                "cardinality": p.cardinality, "definition": p.definition, "aliases": p.aliases, "review": rv.get(p.id, "UNREVIEWED")}
                               for p in o.active_properties()]}

    @server.tool()
    def search_entities(query: str, limit: int = 20) -> list[dict[str, Any]]:
        """Find entities by name. Returns id, name, class and aliases."""
        o = st.ontology()
        rows = st.rows(S.entities, S.entities.c.status == "active", S.entities.c.name.ilike(f"%{query}%"), limit=limit)
        return [{"id": e["id"], "name": e["name"], "class": o.classes[e["class_id"]].label if e["class_id"] in o.classes else None,
                 "aliases": e["aliases"]} for e in rows]

    @server.tool()
    def get_entity(entity_id: str) -> dict[str, Any]:
        """Everything known about one entity: a summary whose sentences cite source quotes, then its facts, their status
        and the source quotes that support them."""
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
                           "evidence": [e["quote"] for e in a["evidence"][:3]]} for a in v["assertions"] if a["status"] != "rejected"]}

    @server.tool()
    def sparql(query: str) -> dict[str, Any]:
        """Run a read-only SPARQL SELECT over the committed knowledge base (current facts only)."""
        from .export import kb_graph

        if not query.lstrip().lower().startswith(("select", "prefix", "ask")):
            return {"error": "only SELECT and ASK queries are allowed"}
        try:
            res = kb_graph(st, st.ontology()).query(query)
            return {"rows": [[str(x) for x in row] for row in list(res)[:200]]}
        except Exception as e:
            return {"error": str(e)[:400]}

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
    return server


def main() -> None:
    build_server().run("stdio")
