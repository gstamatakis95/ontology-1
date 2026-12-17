"""HTTP routes of the Standards screen: suggestions, decisions, vocabulary lookups and downloads."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from ..export import FORMATS, export
from ..service import Service
from . import vocab as V
from .matcher import search_terms
from .service import Aligner


class Decision(BaseModel):
    id: str  # the class or property
    vocab: str
    action: str  # accept | reject | no_match | reset
    term: str = ""
    relation: str = ""
    note: str = ""
    reviewer: str = "reviewer"


class Bulk(BaseModel):
    min_confidence: float = 0.9
    vocab: str = ""
    kind: str = ""
    reviewer: str = "reviewer"


class Who(BaseModel):
    reviewer: str = "reviewer"


def build_router(svc: Service, dep: list[Any]) -> APIRouter:
    al = Aligner(svc.store)
    r = APIRouter(prefix="/ui/align", dependencies=dep, tags=["alignment"])

    def guard(fn: Any, *a: Any, **kw: Any) -> Any:
        try:
            return fn(*a, **kw)
        except KeyError as e:
            raise HTTPException(404, f"not found: {e}") from e
        except (ValueError, RuntimeError) as e:
            raise HTTPException(400, str(e)) from e

    @r.get("")
    def view() -> dict[str, Any]:
        """Every class and property with, per vocabulary, the accepted mapping or the ranked suggestions."""
        return al.view()

    @r.post("/refresh")
    def refresh(body: Who) -> dict[str, Any]:
        """Run the matcher again. Mappings people accepted, rejected or ruled out are kept."""
        return guard(al.refresh, body.reviewer)

    @r.post("/decide")
    def decide(body: Decision) -> dict[str, Any]:
        return guard(al.decide, body.id, body.vocab, body.action, body.term, body.relation, body.reviewer, body.note)

    @r.post("/bulk")
    def bulk(body: Bulk) -> dict[str, Any]:
        return guard(al.bulk_accept, body.min_confidence, body.vocab, body.kind, body.reviewer)

    @r.get("/terms")
    def terms(q: str, kind: str = "", vocab: str = "", limit: int = 12) -> list[dict[str, Any]]:
        """Find a standard term by name or by words of its definition."""
        return [t.brief() for t in search_terms(q, kind, vocab, min(limit, 40))]

    @r.get("/term")
    def term(id: str) -> dict[str, Any]:
        return guard(al.term, id)

    @r.get("/vocabularies")
    def vocabularies() -> list[dict[str, Any]]:
        return [v.meta() for v in V.registry().values()]

    @r.get("/export")
    def download(format: str = "owl", mappings: str = "accepted", review: bool = True, preview: bool = False) -> Response:
        """The files of the export panel. `preview` returns the text inline instead of as a download."""
        if format not in FORMATS:
            raise HTTPException(400, f"format must be one of {', '.join(FORMATS)}")
        text, mime = guard(export, svc.store.ontology(), format, svc.store, mappings, review)
        name = FORMATS[format][0]
        head = {} if preview else {"content-disposition": f'attachment; filename="{name}"'}
        return Response(text, media_type="text/plain" if preview else mime, headers=head)

    return r
