"""Use cases shared by the HTTP API, the CLI and the MCP server."""
from __future__ import annotations

import os
import traceback
from collections import Counter
from typing import Any

from . import ingest as I
from . import store as S
from .config import Settings, make_backend
from .discovery import Discovery
from .discovery import Params as DParams
from .export import kb_graph
from .population import Population, PopParams, fit_calibrator_from_reviews
from .review import WEIGHTS, Review
from .store import Store, now


class Service:
    def __init__(self, store: Store | None = None, backend: Any = None, settings: Settings | None = None):
        self.settings = settings or Settings.from_env()
        self.store = store or Store(self.settings.database_url)
        self.backend = backend or make_backend(self.settings.backend)
        self.review = Review(self.store, self.backend)
        self.redactor = I.RegexRedactor()
        self._search: Any = None
        if self.settings.es_url:
            self.search  # noqa: B018  (builds the search layer now, so that time travel is served from it from the first request)

    @property
    def search(self) -> Any:
        """Search and the Elasticsearch read models (see search/). Built on first use; in-process when ES is not configured."""
        if self._search is None:
            from .search.core import Search

            self._search = Search(self.store, es_url=self.settings.es_url or "")
            if self._search.enabled and os.environ.get("ONTOSVC_ES_TIME_TRAVEL", "1").lower() not in ("0", "false", "no", "off"):
                from .search.history import EsTemporal

                self.store.reader = EsTemporal(self.store, self._search)  # reads of the past come from the versions index
        return self._search

    # ---- ingestion -----------------------------------------------------------------------
    def ingest_content(self, content: Any, fmt: str, ref: str, title: str = "", meta: dict[str, Any] | None = None) -> str:
        meta = meta or {}
        if fmt == "transcript_json":
            raw = I.parse_transcript_json(content, ref)
        elif fmt in ("vtt", "srt"):
            raw = I.parse_vtt_srt(content, ref, title, meta)
        elif fmt == "transcript_text":
            raw = I.parse_transcript_text(content, ref, title, meta)
        elif fmt == "confluence_storage":
            raw = I.parse_confluence_storage(content, ref, title, meta)
        else:
            raise ValueError(f"unknown format {fmt!r} (transcript_json, vtt, srt, transcript_text, confluence_storage)")
        return I.ingest(self.store, raw, self.redactor)

    def sync_directory(self, path: str) -> list[str]:
        return I.sync(self.store, I.DirectoryConnector(path), redactor=self.redactor)

    def sync_confluence(self, base_url: str, email: str, api_token: str, space_id: str, since: str | None = None) -> list[str]:
        return I.sync(self.store, I.ConfluenceConnector(base_url, email, api_token, space_id), since, self.redactor)

    def _latest_docs(self, doc_ids: list[str] | None, only_new: bool = False) -> list[str]:
        if doc_ids:
            return doc_ids
        latest: dict[str, dict[str, Any]] = {}
        for d in self.store.rows(S.documents):
            if d["status"] != "superseded" and (d["source_ref"] not in latest or d["revision"] > latest[d["source_ref"]]["revision"]):
                latest[d["source_ref"]] = d
        return [d["id"] for d in latest.values() if not only_new or d["status"] != "extracted"]

    # ---- runs ----------------------------------------------------------------------------
    def start_run(self, kind: str, params: dict[str, Any]) -> str:
        return self.store.insert(S.runs, kind=kind, status="queued", params=params, stats={}, started_at=now())

    def execute_run(self, run_id: str) -> dict[str, Any]:
        run = self.store.get(S.runs, run_id)
        assert run is not None
        self.store.update(S.runs, S.runs.c.id == run_id, status="running")
        try:
            p = run["params"] or {}
            gated = self.settings.review_mode == "gated"
            if run["kind"] == "discovery":
                stats = Discovery(self.store, self.backend, DParams(auto_apply=not gated)).run(self._latest_docs(p.get("doc_ids")), run_id)
            elif run["kind"] == "population":
                pp = PopParams(commit_threshold=p.get("commit_threshold", self.settings.commit_threshold), hold_low_confidence=gated)
                stats = Population(self.store, self.backend, pp).run(self._latest_docs(p.get("doc_ids"), p.get("only_new", False)), run_id)
                if p.get("knowledge", True):  # entity resolution, contradiction handling, summaries (knowledge.py)
                    from .knowledge import after_population

                    stats = {**stats, "knowledge": after_population(self.store, self.backend)}
            else:
                raise ValueError(f"unknown run kind {run['kind']}")
            stats = {**stats, "usage": self.backend.usage.model_dump()}
            self.store.update(S.runs, S.runs.c.id == run_id, status="done", stats=stats, finished_at=now())
        except Exception as e:  # the run row is the error report
            self.store.update(S.runs, S.runs.c.id == run_id, status="failed", error=f"{e}\n{traceback.format_exc()[-1500:]}",
                              finished_at=now())
        return self.store.get(S.runs, run_id)  # type: ignore[return-value]

    def run(self, kind: str, **params: Any) -> dict[str, Any]:
        return self.execute_run(self.start_run(kind, params))

    # ---- reads ---------------------------------------------------------------------------
    def entity_view(self, eid: str) -> dict[str, Any] | None:
        e = self.store.entity(eid)
        if e is None:
            return None
        o = self.store.ontology()
        tags = self.store.tags()
        facts = []
        for a in self.store.rows(S.assertions, (S.assertions.c.subject_id == e["id"]) | (S.assertions.c.object_id == e["id"])):
            p = o.properties.get(a["property_id"])
            other = self.store.entity(a["object_id"]) if a["object_id"] else None
            subj = self.store.entity(a["subject_id"])
            facts.append({**a, "review": self.store.tag_of(a, tags), "property": p.label if p else a["property_id"], "subject": subj["name"] if subj else None,
                          "object": other["name"] if other else None, "evidence": self.store.evidence_for(a["id"])})
        cls = o.classes.get(e["class_id"])
        from .summaries import Summaries

        return {**e, "review": self.store.tag_of(e, tags), "class": cls.label if cls else None, "assertions": facts,
                "summary": Summaries(self.store).get(e["id"])}

    def ontology_view(self, version: str | None = None) -> dict[str, Any]:
        """The ontology with a review tag on every class and property."""
        d, tags = self.store.ontology(version).to_dict(), self.store.tags()
        for el in [*d["classes"], *d["properties"]]:
            el["review"] = tags.get(el["id"]) or ("REVIEWED" if el["origin"] in ("human", "seed") else "UNREVIEWED")
        return d

    def review_counts(self) -> dict[str, dict[str, int]]:
        from .search.views import Views, time_travelling

        if self.search.enabled and not time_travelling():  # four aggregations instead of loading every fact and entity

            n, o = Views(self).counts(), self.ontology_view()
            return {"facts": n["fact_review_kept"], "entities": n["entity_review"], "classes": dict(Counter(c["review"] for c in o["classes"])),
                    "properties": dict(Counter(p["review"] for p in o["properties"]))}
        tags, o = self.store.tags(), self.ontology_view()
        return {"facts": dict(Counter(self.store.tag_of(a, tags) for a in self.store.rows(S.assertions) if a["status"] != "retracted")),
                "entities": dict(Counter(self.store.tag_of(e, tags) for e in self.store.rows(S.entities) if e["status"] != "merged")),
                "classes": dict(Counter(c["review"] for c in o["classes"])),
                "properties": dict(Counter(p["review"] for p in o["properties"]))}

    def review_queue(self, status: str = "open", kind: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        where = [S.review_items.c.status == status] + ([S.review_items.c.kind == kind] if kind else [])
        o = self.store.ontology()
        out = []
        for it in self.store.rows(S.review_items, *where, order=S.review_items.c.priority.desc(), limit=limit):
            view = dict(it)
            a = self.store.get(S.assertions, it["target_id"]) if it["kind"] not in ("retype", "lock_conflict", "duplicate") else None
            if a:
                p, s = o.properties.get(a["property_id"]), self.store.entity(a["subject_id"])
                ob = self.store.entity(a["object_id"]) if a["object_id"] else None
                view["fact"] = {"subject": s["name"] if s else None, "property": p.label if p else None,
                                "object": ob["name"] if ob else a["value_norm"], "assertion_status": a["assertion_status"], "state": a["status"],
                                "evidence": self.store.evidence_for(a["id"])[:3]}
            elif it["kind"] == "retype":
                e = self.store.entity(it["target_id"])
                view["entity"] = {"name": e["name"], "class": o.classes[e["class_id"]].label} if e else None
                sug = o.classes.get((it["payload"] or {}).get("suggested", ""))
                view["suggested_class"] = sug.label if sug else None
            if it["kind"] in ("duplicate", "contradiction"):
                from .knowledge import describe_item

                view["detail"] = describe_item(self.store, it)
            out.append(view)
        return out

    def run_competency_questions(self) -> list[dict[str, Any]]:
        g = kb_graph(self.store, self.store.ontology())
        out = []
        for q in self.store.rows(S.competency_questions, S.competency_questions.c.status == "active"):
            try:
                got = sorted({" | ".join(str(x) for x in row) for row in g.query(q["sparql"])})
                ok = None if q["expected"] is None else sorted(q["expected"]) == got
                out.append({"id": q["id"], "text": q["text"], "runs": True, "answers": got[:50], "matches_expected": ok})
            except Exception as e:
                out.append({"id": q["id"], "text": q["text"], "runs": False, "error": str(e)[:300]})
        return out

    def refit_calibrator(self) -> dict[str, Any]:
        cal = fit_calibrator_from_reviews(self.store)
        return {"fitted": cal.w is not None, "weights": cal.w.tolist() if cal.w is not None else None}

    def metrics(self) -> dict[str, Any]:
        """Live tier 5 numbers from the review log, plus counts."""
        st = self.store
        ops = [r for r in st.rows(S.change_ops) if r["status"] in ("accepted", "edited", "rejected")]
        agent_sets = {c["id"] for c in st.rows(S.change_sets) if c["kind"] == "discovery"}
        ops = [r for r in ops if r["changeset_id"] in agent_sets]
        cost = sum(WEIGHTS.get(r["reason"] or "", 1) if r["status"] == "edited" else WEIGHTS["delete"] if r["status"] == "rejected" else 0 for r in ops)
        items = [i for i in st.rows(S.review_items) if i["status"] in ("accepted", "rejected", "edited")
                 and i["kind"] in ("assertion", "audit", "conflict", "violation")]
        icost = sum({"accepted": 0, "rejected": WEIGHTS["delete"], "edited": WEIGHTS["rename"]}[i["status"]] for i in items)
        n = None
        from .search.views import Views, time_travelling

        if self.search.enabled and not time_travelling():
            n = Views(self).counts()
        by = Counter(n["fact_states"]) if n else Counter(a["status"] for a in st.rows(S.assertions))
        return {"ontology_version": st.ontology().version_str,
                "counts": {"documents": n["documents"] if n else st.count(S.documents), "entities": n["entities"] if n else len(st.active_entities()),
                           "assertions": dict(by),
                           "open_review_items": st.count(S.review_items, S.review_items.c.status == "open"),
                           "proposed_changesets": st.count(S.change_sets, S.change_sets.c.status == "proposed"),
                           "unreviewed_applied_changesets": st.count(S.change_sets, S.change_sets.c.status.in_(["applied", "partially_reviewed"])),
                           "rules": len(st.active_rules())},
                "review_status": self.review_counts(),
                "schema_review": {"decided_ops": len(ops), "accepted_unchanged": sum(1 for r in ops if r["status"] == "accepted"),
                                  "wec_per_10_ops": round(10 * cost / len(ops), 2) if ops else None},
                "fact_review": {"decided_items": len(items), "accepted_unchanged": sum(1 for i in items if i["status"] == "accepted"),
                                "wec_at_100_reviewed": round(100 * icost / len(items), 2) if items else None},
                "usage": self.backend.usage.model_dump()}
