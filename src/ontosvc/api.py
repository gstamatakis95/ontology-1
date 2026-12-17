"""HTTP API. Every write that changes the ontology goes through the review module, so the same
locks and rules apply whether the caller is the UI, a script or an agent over MCP."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import sqlalchemy as sa
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from . import store as S
from .export import export
from .ontology import OpError, diff
from .service import Service
from .validate import validate_all


class DocumentIn(BaseModel):
    format: str = Field(description="transcript_json | vtt | srt | transcript_text | confluence_storage")
    content: Any
    ref: str = Field(description="Stable id of the source (call id, page id). A new upload with the same ref is a new revision.")
    title: str = ""
    meta: dict[str, Any] = Field(default_factory=dict)


class SyncIn(BaseModel):
    kind: str = "directory"  # directory | confluence
    path: str | None = None
    base_url: str | None = None
    email: str | None = None
    api_token: str | None = None
    space_id: str | None = None
    since: str | None = None


class RunIn(BaseModel):
    doc_ids: list[str] | None = None
    only_new: bool = False
    commit_threshold: float | None = None
    wait: bool = False


class Decision(BaseModel):
    op_id: str
    action: str  # accept | reject | edit
    op: dict[str, Any] | None = None
    reason: str | None = None
    note: str | None = None


class TagIn(BaseModel):
    kind: str  # fact | entity | class | property
    id: str
    review: str  # UNREVIEWED | REVIEWED | ACCEPTED | REJECTED
    reviewer: str = "reviewer"


class TagsIn(BaseModel):
    items: list[TagIn]


class DecisionsIn(BaseModel):
    decisions: list[Decision] = Field(default_factory=list)
    accept_rest: bool = False
    reviewer: str = "reviewer"
    repopulate: bool = False  # after correcting a live change set, extract again with the corrected schema


class ItemDecision(BaseModel):
    action: str  # accept | reject | edit | defer
    reason: str | None = None
    edit: dict[str, Any] | None = None
    reviewer: str = "reviewer"


class OpsIn(BaseModel):
    ops: list[dict[str, Any]]
    reviewer: str = "reviewer"
    rationale: str = ""


class RuleIn(BaseModel):
    kind: str
    payload: dict[str, Any]
    reviewer: str = "reviewer"


class QuestionIn(BaseModel):
    text: str
    sparql: str
    expected: list[str] | None = None


class CuratorIn(BaseModel):
    message: str
    reviewer: str = "reviewer"


class MergeIn(BaseModel):
    source: str
    target: str
    reviewer: str = "reviewer"


def create_app(service: Service | None = None) -> FastAPI:
    svc = service or Service()
    st = svc.store
    app = FastAPI(title="Ontology service", version=__version__,
                  description="Agent-proposed, human-governed ontology and knowledge base built from call transcripts and wiki pages.")

    def auth(authorization: str | None = Header(default=None)) -> None:
        if svc.settings.api_token and authorization != f"Bearer {svc.settings.api_token}":
            raise HTTPException(401, "missing or wrong bearer token")

    def guard(fn: Any, *a: Any, **kw: Any) -> Any:
        try:
            return fn(*a, **kw)
        except KeyError as e:
            raise HTTPException(404, f"not found: {e}") from e
        except (ValueError, OpError, RuntimeError) as e:
            raise HTTPException(409 if isinstance(e, OpError) else 400, str(e)) from e

    dep = [Depends(auth)]

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "version": __version__, "backend": svc.backend.name, "ontology_version": st.ontology().version_str}

    static = Path(__file__).parent / "static"

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def ui() -> str:
        """The workbench: browse, search, correct. Its data comes from the /ui routes in explore.py."""
        return (static / "app" / "index.html").read_text(encoding="utf-8")

    @app.get("/classic", response_class=HTMLResponse, include_in_schema=False)
    def classic_ui() -> str:
        return (static / "index.html").read_text(encoding="utf-8")

    app.mount("/app", StaticFiles(directory=static / "app"), name="app")
    from .explore import build_router

    app.include_router(build_router(svc, dep))
    from .graphview import build_router as build_graph_router
    app.include_router(build_graph_router(svc, dep))
    from .knowledge import build_knowledge_router

    app.include_router(build_knowledge_router(svc, dep))
    from .uploads import build_router as build_upload_router

    upload_router, app.state.uploads = build_upload_router(svc, dep)  # files dropped on the workbench: read and extracted in the background
    app.include_router(upload_router)
    from .align.api import build_router as build_align_router

    app.include_router(build_align_router(svc, dep))  # mappings to schema.org, FIBO and other standard vocabularies
    from .team import install as install_team

    install_team(app, svc, dep)  # people, roles, discussion, assignment; also the gate that enforces roles
    from .active import install as install_active

    install_active(app, svc, dep)  # the review order learns from every verdict; the Learning screen
    from .temporal_api import install as install_temporal

    install_temporal(app, svc, dep)  # both time axes: time-travel reads on every route, history, ranges, diffs
    from .alerts import install as install_alerts

    install_alerts(app, svc, dep)  # watches and change alerts: contradicted, expired and changed facts, per person
    from .timeline_api import install as install_timeline

    install_timeline(app, svc, dep)  # the film behind the timeline screen: every belief about a slice of the graph
    from .search.api import SyncMarker
    from .search.api import build_router as build_search_router

    app.include_router(build_search_router(svc, dep))  # hybrid search, time travel, index status
    from .ask import install as install_ask

    install_ask(app, svc, dep)  # ask the graph: answers with cited facts and quotes, on both time axes
    app.add_middleware(SyncMarker, svc=svc)  # read-your-own-writes when the reads come from Elasticsearch

    # ---- sources -----------------------------------------------------------------------
    @app.post("/documents", dependencies=dep, status_code=201)
    def add_document(body: DocumentIn) -> dict[str, Any]:
        doc_id = guard(svc.ingest_content, body.content, body.format, body.ref, body.title, body.meta)
        return {"id": doc_id, "revision": st.get(S.documents, doc_id)["revision"]}  # type: ignore[index]

    @app.post("/sources/sync", dependencies=dep)
    def sync(body: SyncIn) -> dict[str, Any]:
        if body.kind == "directory" and body.path:
            ids = guard(svc.sync_directory, body.path)
        elif body.kind == "confluence" and body.base_url and body.email and body.api_token and body.space_id:
            ids = guard(svc.sync_confluence, body.base_url, body.email, body.api_token, body.space_id, body.since)
        else:
            raise HTTPException(400, "directory needs path; confluence needs base_url, email, api_token, space_id")
        return {"documents": ids}

    @app.get("/documents", dependencies=dep)
    def documents(limit: int = 200) -> list[dict[str, Any]]:
        return [{k: d[k] for k in ("id", "source_type", "source_ref", "title", "revision", "status", "created_at")}
                for d in st.rows(S.documents, order=S.documents.c.created_at.desc(), limit=limit)]

    @app.get("/documents/{doc_id}", dependencies=dep)
    def document(doc_id: str) -> dict[str, Any]:
        d = st.get(S.documents, doc_id)
        if d is None:
            raise HTTPException(404, "no such document")
        return {**d, "segments": st.rows(S.segments, S.segments.c.doc_id == doc_id, order=S.segments.c.idx)}

    # ---- ontology ----------------------------------------------------------------------
    @app.get("/ontology", dependencies=dep)
    def ontology(version: str | None = None) -> dict[str, Any]:
        return guard(svc.ontology_view, version)

    @app.get("/ontology/versions", dependencies=dep)
    def versions() -> list[dict[str, Any]]:
        return st.versions()

    @app.get("/ontology/diff", dependencies=dep)
    def ontology_diff(frm: str = Query(alias="from"), to: str | None = None) -> dict[str, Any]:
        return diff(guard(st.ontology, frm), guard(st.ontology, to))

    @app.get("/ontology/export", dependencies=dep)
    def ontology_export(format: str = "owl", version: str | None = None, mappings: str = "accepted", review: bool = True) -> Response:
        """owl | shacl | linkml | jsonschema | json | sssom | jsonld-context | instances | instances-jsonld. The OWL export carries
        the review status of every class and property and the accepted mappings to standard vocabularies."""
        text, mime = guard(export, guard(st.ontology, version), format, st, mappings, review)
        return Response(text, media_type=mime)

    @app.post("/ontology/ops", dependencies=dep)
    def ontology_ops(body: OpsIn) -> dict[str, Any]:
        """Direct human edits. Applied at once; every element they touch becomes locked against agent changes."""
        return guard(svc.review.human_ops, body.ops, body.reviewer, body.rationale)

    @app.post("/ontology/pin/{target}", dependencies=dep)
    def pin(target: str, reviewer: str = "reviewer") -> dict[str, Any]:
        return guard(svc.review.pin, target, reviewer)

    @app.get("/validate", dependencies=dep)
    def validate(shacl: bool = True) -> dict[str, Any]:
        return validate_all(st, shacl=shacl)

    # ---- runs --------------------------------------------------------------------------
    def _run(kind: str, body: RunIn, bg: BackgroundTasks) -> dict[str, Any]:
        params = {k: v for k, v in body.model_dump().items() if k != "wait" and v is not None}
        run_id = svc.start_run(kind, params)
        if body.wait:
            return svc.execute_run(run_id)
        bg.add_task(svc.execute_run, run_id)
        return st.get(S.runs, run_id)  # type: ignore[return-value]

    @app.post("/runs/discovery", dependencies=dep, status_code=202)
    def run_discovery(body: RunIn, bg: BackgroundTasks) -> dict[str, Any]:
        """Read documents, propose schema changes as a change set. Nothing changes until it is reviewed."""
        return _run("discovery", body, bg)

    @app.post("/runs/population", dependencies=dep, status_code=202)
    def run_population(body: RunIn, bg: BackgroundTasks) -> dict[str, Any]:
        """Extract facts against the accepted ontology. Confident facts commit, the rest go to the review queue."""
        return _run("population", body, bg)

    @app.get("/runs", dependencies=dep)
    def runs(limit: int = 50) -> list[dict[str, Any]]:
        return st.rows(S.runs, order=S.runs.c.started_at.desc(), limit=limit)

    @app.get("/runs/{run_id}", dependencies=dep)
    def run(run_id: str) -> dict[str, Any]:
        r = st.get(S.runs, run_id)
        if r is None:
            raise HTTPException(404, "no such run")
        return r

    # ---- change sets -------------------------------------------------------------------
    @app.get("/changesets", dependencies=dep)
    def changesets(status: str | None = None) -> list[dict[str, Any]]:
        where = [S.change_sets.c.status == status] if status else []
        return st.rows(S.change_sets, *where, order=S.change_sets.c.created_at.desc(), limit=200)

    @app.get("/changesets/{cs_id}", dependencies=dep)
    def changeset(cs_id: str) -> dict[str, Any]:
        cs = st.get(S.change_sets, cs_id)
        if cs is None:
            raise HTTPException(404, "no such change set")
        return {**cs, "ops": st.rows(S.change_ops, S.change_ops.c.changeset_id == cs_id, order=S.change_ops.c.idx)}

    @app.post("/changesets/{cs_id}/decisions", dependencies=dep)
    def decide(cs_id: str, body: DecisionsIn) -> dict[str, Any]:
        res = guard(svc.review.decide_changeset, cs_id, [d.model_dump(exclude_none=True) for d in body.decisions],
                    body.reviewer, body.accept_rest)
        if body.repopulate and res.get("applied") and "revalidation" in res:
            res["repopulation"] = svc.run("population")["stats"]
        return res

    @app.post("/changesets/{cs_id}/revert", dependencies=dep)
    def revert(cs_id: str, reviewer: str = "reviewer", force: bool = False) -> dict[str, Any]:
        return guard(svc.review.revert_changeset, cs_id, reviewer, force)

    # ---- review queue ------------------------------------------------------------------
    @app.get("/review/items", dependencies=dep)
    def review_items(status: str = "open", kind: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return svc.review_queue(status, kind, limit)

    @app.post("/review/items/{item_id}/decision", dependencies=dep)
    def decide_item(item_id: str, body: ItemDecision) -> dict[str, Any]:
        return guard(svc.review.decide_item, item_id, body.action, body.reviewer, body.reason, body.edit)

    @app.post("/review/calibrate", dependencies=dep)
    def calibrate() -> dict[str, Any]:
        return svc.refit_calibrator()

    # ---- knowledge base ----------------------------------------------------------------
    @app.get("/entities", dependencies=dep)
    def entities(class_id: str | None = None, q: str | None = None, review: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        where: list[Any] = [S.entities.c.status == "active"]
        if class_id:
            o = st.ontology()
            where.append(S.entities.c.class_id.in_([class_id, *o.descendants(class_id)]))
        if q:
            where.append(S.entities.c.name.ilike(f"%{q}%"))
        tags = st.tags("entity")
        rows = [{**e, "review": st.tag_of(e, tags)} for e in st.rows(S.entities, *where, order=S.entities.c.name)]
        return [e for e in rows if not review or e["review"] == review.upper()][:limit]

    @app.get("/entities/{eid}", dependencies=dep)
    def entity(eid: str) -> dict[str, Any]:
        e = svc.entity_view(eid)
        if e is None:
            raise HTTPException(404, "no such entity")
        return e

    @app.post("/entities/merge", dependencies=dep)
    def merge(body: MergeIn) -> dict[str, Any]:
        guard(svc.review.merge_entities, body.source, body.target, body.reviewer)
        return {"merged": body.source, "into": body.target}

    @app.post("/entities/{eid}/retype", dependencies=dep)
    def retype(eid: str, class_id: str, reviewer: str = "reviewer") -> dict[str, Any]:
        guard(svc.review.retype_entity, eid, class_id, reviewer)
        return {"id": eid, "class_id": class_id}

    @app.get("/assertions", dependencies=dep)
    def assertions(subject_id: str | None = None, property_id: str | None = None, status: str | None = None,
                   review: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        where = [c == v for c, v in ((S.assertions.c.subject_id, subject_id), (S.assertions.c.property_id, property_id),
                                     (S.assertions.c.status, status)) if v]
        tags = st.tags("fact")
        rows = [{**a, "review": st.tag_of(a, tags)} for a in st.rows(S.assertions, *where)]
        rows = [a for a in rows if not review or a["review"] == review.upper()][:limit]
        return [{**a, "evidence": st.evidence_for(a["id"])} for a in rows]

    @app.post("/review/tags", dependencies=dep)
    def set_review_tag(body: TagIn) -> dict[str, Any]:
        """Tag a fact, entity, class or property as UNREVIEWED, REVIEWED, ACCEPTED or REJECTED."""
        return guard(svc.review.tag, body.kind, body.id, body.review.upper(), body.reviewer)

    @app.post("/review/tags/bulk", dependencies=dep)
    def set_review_tags(body: TagsIn) -> dict[str, Any]:
        """Tag many targets in one call. Each item succeeds or fails on its own."""
        done, failed = [], []
        for it in body.items:
            try:
                done.append(svc.review.tag(it.kind, it.id, it.review.upper(), it.reviewer))
            except (KeyError, ValueError, OpError) as e:
                failed.append({"kind": it.kind, "id": it.id, "error": str(e)})
        return {"tagged": len(done), "failed": failed}

    # ---- guidance ----------------------------------------------------------------------
    @app.get("/rules", dependencies=dep)
    def rules(kind: str | None = None) -> list[dict[str, Any]]:
        return st.active_rules(kind)

    @app.post("/rules", dependencies=dep, status_code=201)
    def add_rule(body: RuleIn) -> dict[str, Any]:
        return {"id": st.add_rule(body.kind, body.payload, body.reviewer, "api")}

    @app.delete("/rules/{rule_id}", dependencies=dep)
    def delete_rule(rule_id: str) -> dict[str, Any]:
        return {"deactivated": st.update(S.rules, S.rules.c.id == rule_id, active=False)}

    @app.get("/competency-questions", dependencies=dep)
    def questions() -> list[dict[str, Any]]:
        return st.rows(S.competency_questions)

    @app.post("/competency-questions", dependencies=dep, status_code=201)
    def add_question(body: QuestionIn) -> dict[str, Any]:
        return {"id": st.insert(S.competency_questions, text=body.text, sparql=body.sparql, expected=body.expected, status="active")}

    @app.post("/competency-questions/run", dependencies=dep)
    def run_questions() -> list[dict[str, Any]]:
        return svc.run_competency_questions()

    @app.post("/curator", dependencies=dep)
    def curator(body: CuratorIn) -> dict[str, Any]:
        """A plain-language edit request becomes a draft change set with a diff. Apply it with /curator/{id}/apply."""
        return guard(svc.review.curator, body.message, body.reviewer)

    @app.post("/curator/{cs_id}/apply", dependencies=dep)
    def curator_apply(cs_id: str, reviewer: str = "reviewer") -> dict[str, Any]:
        return guard(svc.review.apply_curator, cs_id, reviewer)

    @app.get("/metrics", dependencies=dep)
    def metrics() -> dict[str, Any]:
        return svc.metrics()

    @app.get("/log", dependencies=dep)
    def log(after: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        """The append-only operation log, for audit and for downstream consumers that want to follow changes."""
        return st.rows(S.oplog, S.oplog.c.seq > after, order=S.oplog.c.seq, limit=limit)

    _ = sa  # keep the import for type checkers that follow re-exports
    return app
