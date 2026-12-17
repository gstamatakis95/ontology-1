"""Read models and small write helpers behind the workbench UI (routes under /ui).

The core API returns rows; a screen needs rows joined with labels, counted, filtered and paged. Those joins
live here so the UI stays a thin client, and so scripts can use the same endpoints. Every write goes through
the review module or the store helpers, so locks, rules and the audit log behave exactly as for the core API.

Reads load the entity and assertion tables once per request and join in memory. That is fine up to some tens
of thousands of facts; past that the filters here should move into SQL.
"""
from __future__ import annotations

import difflib
from collections import Counter, defaultdict
from typing import Any, Callable

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from . import bitemporal as bt
from . import store as S
from .ontology import Ontology, OpError
from .service import Service
from .extraction import name_key
from .text import norm_name
from .values import normalize

LIVE_FACT_STATES = ("committed", "pending")


class EntityPatch(BaseModel):
    name: str | None = None
    aliases: list[str] | None = None
    effective: str | None = Field(default=None, description="The day the change happened in the world. Leave empty when "
                                  "correcting what was wrong all along.")
    reviewer: str = "reviewer"


class FactEdit(BaseModel):
    edit: dict[str, Any] = Field(description="Any of property_id, object_id, value, assertion_status, subject_class")
    reason: str | None = None
    reviewer: str = "reviewer"


class FactNew(BaseModel):
    subject_id: str
    property_id: str
    object_id: str | None = None
    value: Any = None
    assertion_status: str = "asserted"
    note: str = ""
    valid_from: str | None = Field(default=None, description="When the fact started to hold (default: today)")
    valid_to: str | None = None
    reviewer: str = "reviewer"


class EntityNew(BaseModel):
    name: str
    class_id: str
    aliases: list[str] = Field(default_factory=list)
    valid_from: str | None = None
    valid_to: str | None = None
    reviewer: str = "reviewer"


class MergeMany(BaseModel):
    target: str
    sources: list[str]
    reviewer: str = "reviewer"


class RetypeMany(BaseModel):
    ids: list[str]
    class_id: str
    reviewer: str = "reviewer"


class NotDuplicate(BaseModel):
    a: str
    b: str
    reviewer: str = "reviewer"


def describe_op(op: dict[str, Any], label: Callable[[Any], str]) -> str:
    """One plain sentence for a log entry."""
    k = op.get("op", "")
    t = label(op.get("target") or op.get("id") or op.get("source"))
    if k == "add_class":
        return f"Added class “{op.get('label')}”" + (f" under “{label(op['parent'])}”" if op.get("parent") else "")
    if k == "add_property":
        rng = label(op.get("range")) if op.get("kind", "object") == "object" else op.get("range")
        return f"Added property “{op.get('label')}” from “{label(op.get('domain'))}” to {rng}"
    if k == "rename":
        return f"Renamed “{t}” to “{op.get('label')}”"
    if k == "set_definition":
        return f"Rewrote the definition of “{t}”"
    if k in ("add_alias", "remove_alias"):
        return f"{'Added' if k == 'add_alias' else 'Removed'} alias “{op.get('alias')}” {'to' if k == 'add_alias' else 'from'} “{t}”"
    if k == "set_parent":
        return f"Moved “{t}” under “{label(op['parent'])}”" if op.get("parent") else f"Made “{t}” a top-level class"
    if k == "merge":
        return f"Merged “{label(op.get('source'))}” into “{label(op.get('target'))}”"
    if k == "split":
        return f"Split “{label(op.get('source'))}” into " + ", ".join(f"“{p.get('label')}”" for p in op.get("into", []))
    if k == "deprecate":
        return f"Retired “{t}”"
    if k == "set_domain_range":
        return f"Changed what “{t}” connects"
    if k == "set_cardinality":
        return f"Set “{t}” to hold {'one value' if op.get('cardinality') == 'one' else 'many values'}"
    if k == "set_disjoint":
        return f"Declared “{label(op.get('a'))}” and “{label(op.get('b'))}” mutually exclusive"
    if k == "set_key":
        return f"Set the identifying property of “{t}”"
    if k in ("lock", "unlock"):
        return f"{'Locked' if k == 'lock' else 'Unlocked'} “{t}”"
    if k == "_restore":
        return "Undid an earlier change"
    if k == "add_entity":
        return f"Added entity “{op.get('name')}”"
    if k == "merge_entities":
        return f"Merged entity “{label(op.get('source'))}” into “{label(op.get('target'))}”"
    if k == "retype_entity":
        return f"Changed the class of “{t}” from “{label(op.get('from'))}” to “{label(op.get('to'))}”"
    if k == "rename_entity":
        return f"Renamed entity “{op.get('from')}” to “{op.get('to')}”"
    if k == "set_aliases":
        return f"Changed the aliases of “{t}”"
    if k == "assert":
        return "Corrected a fact" if op.get("corrects") else "Recorded a fact"
    if k == "approve":
        return "Accepted a fact"
    if k == "retract":
        return "Rejected a fact" + (f" ({str(op['reason']).replace('_', ' ')})" if op.get("reason") not in (None, "other") else "")
    if k == "supersede":
        return "Replaced an older value with a newer one"
    return k.replace("_", " ").capitalize()


class Explorer:
    def __init__(self, svc: Service):
        self.svc = svc
        self.st = svc.store

    def _es(self) -> Any:
        """The Elasticsearch read views when the service has them (search/views.py); None means answer from the database."""
        search = getattr(self.svc, "search", None)
        if search is None or not search.enabled:
            return None
        from .search.views import Views, time_travelling

        return None if time_travelling() else Views(self.svc)

    # ---- shared lookups ------------------------------------------------------------------
    def _ctx(self) -> dict[str, Any]:
        st = self.st
        o = st.ontology()
        ents = {e["id"]: e for e in st.rows(S.entities)}
        return {"o": o, "ents": ents, "tags": st.tags()}

    @staticmethod
    def _resolve(ents: dict[str, dict[str, Any]], eid: str | None) -> dict[str, Any] | None:
        seen: set[str] = set()
        while eid and eid in ents and eid not in seen:
            seen.add(eid)
            e = ents[eid]
            if e["status"] != "merged" or not e["merged_into"]:
                return e
            eid = e["merged_into"]
        return None

    def _label(self, ctx: dict[str, Any]) -> Callable[[Any], str]:
        o, ents = ctx["o"], ctx["ents"]

        def lab(x: Any) -> str:
            if not isinstance(x, str):
                return str(x)
            el = o.get(x)
            if el is not None:
                return el.label
            if x in ents:
                return ents[x]["name"]
            return x

        return lab

    def _fact(self, a: dict[str, Any], ctx: dict[str, Any], evidence: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        o, ents = ctx["o"], ctx["ents"]
        p = o.properties.get(a["property_id"])
        s = self._resolve(ents, a["subject_id"])
        ob = self._resolve(ents, a["object_id"]) if a["object_id"] else None

        def ent(e: dict[str, Any] | None) -> dict[str, Any] | None:
            if e is None:
                return None
            c = o.classes.get(e["class_id"])
            return {"id": e["id"], "name": e["name"], "class_id": e["class_id"], "class": c.label if c else None}

        f = a.get("features") or {}
        out = {"id": a["id"], "subject": ent(s), "object": ent(ob),
               "property": {"id": a["property_id"], "label": p.label if p else a["property_id"], "kind": p.kind if p else None,
                            "range": p.range if p else None, "cardinality": p.cardinality if p else None},
               "value": a["value"] if a["value"] is not None else a["value_norm"], "value_norm": a["value_norm"],
               "assertion_status": a["assertion_status"], "confidence": a["confidence"], "state": a["status"],
               "review": self.st.tag_of(a, ctx["tags"]), "flagged": bool(f.get("flagged")), "violations": f.get("violations") or [],
               "support": f.get("support"), "locked": bool(a["locked"]), "origin": a["origin"], "speaker": a["speaker"],
               "valid_from": a["valid_from"], "valid_to": a["valid_to"], "created_at": a["created_at"]}
        if evidence is not None:
            out["evidence"] = evidence[:4]
            out["evidence_count"] = len(evidence)
        return out

    def _evidence_index(self, ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = defaultdict(list)
        if not ids:
            return out
        docs = {d["id"]: d["title"] or d["source_ref"] for d in self.st.rows(S.documents)}
        for i in range(0, len(ids), 500):
            for ev in self.st.rows(S.evidence, S.evidence.c.target_id.in_(ids[i:i + 500]), order=S.evidence.c.start):
                out[ev["target_id"]].append({**ev, "doc_title": docs.get(ev["doc_id"], ev["doc_id"])})
        return out

    # ---- overview ------------------------------------------------------------------------
    def summary(self) -> dict[str, Any]:
        st, ctx = self.st, self._ctx()
        m = self.svc.metrics()
        open_items = Counter(i["kind"] for i in st.rows(S.review_items, S.review_items.c.status == "open"))
        sets = [{k: c[k] for k in ("id", "status", "kind", "author", "version_after", "rationale", "created_at")}
                for c in st.rows(S.change_sets, S.change_sets.c.status.in_(["applied", "partially_reviewed", "proposed"]),
                                 order=S.change_sets.c.created_at.desc(), limit=5)]
        review = dict(m["review_status"])  # count only what is live, so the numbers match the lists
        if (v := self._es()) is not None:
            review["facts"] = v.counts()["fact_review_shown"]
        else:
            review["facts"] = dict(Counter(st.tag_of(a, ctx["tags"]) for a in st.rows(S.assertions)
                                           if a["status"] in LIVE_FACT_STATES or a["status"] == "rejected"))
        return {"ontology_version": m["ontology_version"], "backend": self.svc.backend.name, "counts": m["counts"],
                "review": review, "open_items": dict(open_items), "changesets_to_review": sets,
                "review_mode": self.svc.settings.review_mode,
                "recent": self.history(limit=8, humans_only=True, ctx=ctx)["items"],
                "runs": [{k: r[k] for k in ("id", "kind", "status", "started_at", "finished_at")}
                         for r in st.rows(S.runs, order=S.runs.c.started_at.desc(), limit=4)]}

    # ---- ontology ------------------------------------------------------------------------
    def graph(self, version: str | None = None) -> dict[str, Any]:
        st = self.st
        d = self.svc.ontology_view(version)
        if (v := self._es()) is not None:
            n = v.counts()
            inst, facts = Counter(n["instances"]), Counter(n["facts_by_property"])
        else:
            inst = Counter(e["class_id"] for e in st.rows(S.entities, S.entities.c.status == "active"))
            facts = Counter(a["property_id"] for a in st.rows(S.assertions, S.assertions.c.status.in_(LIVE_FACT_STATES)))
        for c in d["classes"]:
            c["instances"] = inst.get(c["id"], 0)
        labels = {c["id"]: c["label"] for c in d["classes"]}
        for p in d["properties"]:
            p["facts"] = facts.get(p["id"], 0)
            p["domain_label"] = labels.get(p["domain"], "")
            p["range_label"] = labels.get(p["range"], p["range"]) if p["kind"] == "object" else p["range"]
        d["latest"] = st.ontology().version_str
        return d

    def element(self, eid: str) -> dict[str, Any]:
        st, ctx = self.st, self._ctx()
        o: Ontology = ctx["o"]
        el = o.get(eid)
        if el is None:
            raise KeyError(eid)
        view = next(x for x in [*self.svc.ontology_view()["classes"], *self.svc.ontology_view()["properties"]] if x["id"] == eid)
        lab = self._label(ctx)
        hist = []
        for r in st.rows(S.oplog, S.oplog.c.layer == "tbox", order=S.oplog.c.seq.desc()):
            op = r["op"]
            if eid in (op.get("id"), op.get("target"), op.get("source"), op.get("a"), op.get("b")):
                hist.append({"seq": r["seq"], "text": describe_op(op, lab), "author": r["author"], "author_kind": r["author_kind"],
                             "version": r["version"], "at": r["created_at"], "changeset_id": r["changeset_id"]})
        evidence: list[dict[str, Any]] = []
        for co in st.rows(S.change_ops):
            if co["op"].get("id") == eid and co["op"]["op"] in ("add_class", "add_property"):
                docs = {d["id"]: d["title"] for d in st.rows(S.documents)}
                evidence = [{**ev, "doc_title": docs.get(ev["doc_id"], "")} for ev in (co["evidence"] or [])[:6]]
                view["proposal"] = {"confidence": co["confidence"], "support": co["support"], "changeset_id": co["changeset_id"],
                                    "op_id": co["id"], "status": co["status"]}
                break
        out: dict[str, Any] = {"element": view, "history": hist[:30], "evidence": evidence}
        if el.__class__.__name__ == "ClassDef":
            line = [eid, *o.ancestors(eid)]
            props = []
            for p in o.active_properties():
                if p.domain in line or (p.kind == "object" and p.range in line):
                    props.append({"id": p.id, "label": p.label, "kind": p.kind, "domain": p.domain, "domain_label": lab(p.domain),
                                  "range": p.range, "range_label": lab(p.range) if p.kind == "object" else p.range,
                                  "cardinality": p.cardinality, "inherited": (p.domain != eid and p.domain in line),
                                  "incoming": p.kind == "object" and p.range in line and p.domain not in line,
                                  "review": ctx["tags"].get(p.id) or ("REVIEWED" if p.origin in ("human", "seed") else "UNREVIEWED"),
                                  "locked": p.locked})
            ids = [eid, *o.descendants(eid)]
            members = [e for e in ctx["ents"].values() if e["status"] == "active" and e["class_id"] in ids]
            out.update(kind="class", ancestors=[{"id": a, "label": lab(a)} for a in reversed(o.ancestors(eid))],
                       children=[{"id": c, "label": lab(c)} for c in o.children(eid)], properties=props,
                       instance_count=len(members),
                       instances=[{"id": e["id"], "name": e["name"], "review": st.tag_of(e, ctx["tags"])}
                                  for e in sorted(members, key=lambda e: e["name"])[:24]])
        else:
            rows = st.rows(S.assertions, S.assertions.c.property_id == eid, S.assertions.c.status.in_(LIVE_FACT_STATES), limit=12)
            ev = self._evidence_index([a["id"] for a in rows])
            out.update(kind="property", domain_label=lab(view["domain"]),
                       range_label=lab(view["range"]) if view["kind"] == "object" else view["range"],
                       fact_count=st.count(S.assertions, S.assertions.c.property_id == eid, S.assertions.c.status.in_(LIVE_FACT_STATES)),
                       facts=[self._fact(a, ctx, ev[a["id"]]) for a in rows])
        return out

    # ---- entities ------------------------------------------------------------------------
    def entities(self, q: str = "", class_id: str = "", review: str = "", sort: str = "name", offset: int = 0,
                 limit: int = 50) -> dict[str, Any]:
        if (v := self._es()) is not None:
            return v.entities(q, class_id, review, sort, offset, limit)
        st, ctx = self.st, self._ctx()
        o, tags = ctx["o"], ctx["tags"]
        nfacts: Counter[str] = Counter()
        for a in st.rows(S.assertions, S.assertions.c.status.in_(LIVE_FACT_STATES)):
            nfacts[a["subject_id"]] += 1
            if a["object_id"]:
                nfacts[a["object_id"]] += 1
        ndocs: dict[str, set[str]] = defaultdict(set)
        for m in st.rows(S.mentions):
            ndocs[m["entity_id"]].add(m["doc_id"])
        want = {r for r in review.upper().split(",") if r}
        classes = {class_id, *o.descendants(class_id)} if class_id else None
        ql = q.strip().lower()
        rows, by_review, by_class = [], Counter(), Counter()
        for e in ctx["ents"].values():
            if e["status"] == "merged":
                continue
            if ql and ql not in e["name"].lower() and not any(ql in a.lower() for a in e["aliases"] or []):
                continue
            tag = st.tag_of(e, tags)
            in_class = classes is None or e["class_id"] in classes
            in_review = not want or tag in want
            if in_class:
                by_review[tag] += 1
            if in_review:
                by_class[e["class_id"]] += 1
            if not (in_class and in_review):
                continue
            c = o.classes.get(e["class_id"])
            rows.append({"id": e["id"], "name": e["name"], "aliases": e["aliases"] or [], "class_id": e["class_id"],
                         "class": c.label if c else None, "status": e["status"], "review": tag, "locked": bool(e["locked"]),
                         "origin": e["origin"], "facts": nfacts.get(e["id"], 0), "documents": len(ndocs.get(e["id"], ())),
                         "created_at": e["created_at"]})
        keys = {"name": lambda r: r["name"].lower(), "facts": lambda r: -r["facts"], "class": lambda r: (r["class"] or "", r["name"].lower()),
                "documents": lambda r: -r["documents"], "recent": lambda r: r["created_at"] or ""}
        rows.sort(key=keys.get(sort, keys["name"]), reverse=sort == "recent")
        return {"total": len(rows), "items": rows[offset:offset + limit],
                "facets": {"review": dict(by_review), "class": [{"id": k, "label": o.classes[k].label if k in o.classes else k, "n": n}
                                                               for k, n in by_class.most_common()]}}

    def entity(self, eid: str) -> dict[str, Any]:
        if (v := self._es()) is not None:
            return v.entity(eid)
        st, ctx = self.st, self._ctx()
        e = self._resolve(ctx["ents"], eid)
        if e is None:
            raise KeyError(eid)
        o, lab = ctx["o"], self._label(ctx)
        rows = st.rows(S.assertions, (S.assertions.c.subject_id == e["id"]) | (S.assertions.c.object_id == e["id"]))
        ev = self._evidence_index([a["id"] for a in rows])
        facts = [self._fact(a, ctx, ev[a["id"]]) for a in rows]
        facts.sort(key=lambda f: (f["state"] not in LIVE_FACT_STATES, f["property"]["label"], f["valid_from"] or ""))
        docs: dict[str, dict[str, Any]] = {}
        titles = {d["id"]: d for d in st.rows(S.documents)}
        for m in st.rows(S.mentions, S.mentions.c.entity_id == e["id"], order=S.mentions.c.start):
            d = docs.setdefault(m["doc_id"], {"id": m["doc_id"], "title": (titles.get(m["doc_id"]) or {}).get("title", ""),
                                              "source_type": (titles.get(m["doc_id"]) or {}).get("source_type"), "mentions": 0,
                                              "first": m["start"], "surface": set()})
            d["mentions"] += 1
            d["surface"].add(m["text"])
        for d in docs.values():
            d["surface"] = sorted(d["surface"])
        no_dup = {frozenset((r["payload"]["a"], r["payload"]["b"])) for r in st.active_rules("cannot_link")}
        dup = []
        for other in ctx["ents"].values():
            if other["id"] == e["id"] or other["status"] != "active":
                continue
            if frozenset((name_key(e["name"]), other["id"])) in no_dup or frozenset((name_key(other["name"]), e["id"])) in no_dup:
                continue
            names_a, names_b = [e["name"], *(e["aliases"] or [])], [other["name"], *(other["aliases"] or [])]
            score = max(difflib.SequenceMatcher(None, x.lower(), y.lower()).ratio() for x in names_a for y in names_b)
            related = o.is_a(other["class_id"], e["class_id"]) or o.is_a(e["class_id"], other["class_id"])
            if score >= (0.72 if related else 0.9):
                dup.append({"id": other["id"], "name": other["name"], "class": lab(other["class_id"]), "score": round(score, 2)})
        hist = []
        fact_ids = {a["id"] for a in rows}
        for r in st.rows(S.oplog, S.oplog.c.layer == "abox", order=S.oplog.c.seq.desc()):
            op = r["op"]
            if e["id"] in (op.get("id"), op.get("target"), op.get("source")) or (r["author_kind"] == "human" and op.get("id") in fact_ids):
                hist.append({"seq": r["seq"], "text": describe_op(op, lab), "author": r["author"], "author_kind": r["author_kind"],
                             "at": r["created_at"]})
        tag = next((t for t in st.rows(S.review_tags, S.review_tags.c.target_id == e["id"])), None)
        c = o.classes.get(e["class_id"])
        return {"id": e["id"], "name": e["name"], "aliases": e["aliases"] or [], "class_id": e["class_id"], "class": c.label if c else None,
                "class_path": [{"id": a, "label": lab(a)} for a in [*reversed(o.ancestors(e["class_id"])), e["class_id"]]] if c else [],
                "status": e["status"], "review": st.tag_of(e, ctx["tags"]), "reviewed_by": tag["by"] if tag else None,
                "reviewed_at": tag["at"] if tag else None, "locked": bool(e["locked"]), "origin": e["origin"],
                "created_at": e["created_at"], "facts": facts, "documents": sorted(docs.values(), key=lambda d: -d["mentions"]),
                "possible_duplicates": sorted(dup, key=lambda d: -d["score"])[:6], "history": hist[:40],
                "merged_from": [{"id": x["id"], "name": x["name"]} for x in ctx["ents"].values() if x["merged_into"] == e["id"]]}

    def patch_entity(self, eid: str, body: EntityPatch) -> dict[str, Any]:
        st = self.st
        e = st.entity(eid)
        if e is None:
            raise KeyError(eid)
        vals: dict[str, Any] = {}
        if body.name is not None and body.name.strip() and body.name.strip() != e["name"]:
            name = body.name.strip()
            aliases = list(body.aliases if body.aliases is not None else e["aliases"] or [])
            if norm_name(e["name"]) != norm_name(name) and e["name"] not in aliases:
                aliases.append(e["name"])  # the old name keeps resolving to this entity
            vals.update(name=name, norm=norm_name(name), aliases=[a for a in aliases if norm_name(a) != norm_name(name)])
            st.log_abox({"op": "rename_entity", "id": e["id"], "from": e["name"], "to": name}, "human", body.reviewer)
            st.add_rule("must_link", {"name": name, "entity_id": e["id"]}, body.reviewer, "review")
        elif body.aliases is not None and list(body.aliases) != list(e["aliases"] or []):
            clean = list(dict.fromkeys(a.strip() for a in body.aliases if a.strip() and norm_name(a) != e["norm"]))
            vals.update(aliases=clean)
            st.log_abox({"op": "set_aliases", "id": e["id"], "aliases": clean}, "human", body.reviewer)
            for a in clean:
                st.add_rule("must_link", {"name": a, "entity_id": e["id"]}, body.reviewer, "review")
        if not vals:
            return {"id": e["id"], "changed": False}
        with st.acting("human", body.reviewer, "rename entity" if "name" in vals else "set aliases"):
            st.update(S.entities, S.entities.c.id == e["id"], _effective=body.effective, locked=True, **vals)
        st.set_tag("entity", e["id"], "REVIEWED", body.reviewer)
        return {"id": e["id"], "changed": True}

    def add_entity(self, body: EntityNew) -> dict[str, Any]:
        st = self.st
        o = st.ontology()
        if body.class_id not in o.classes or not body.name.strip():
            raise ValueError("a name and an existing class are required")
        for e in st.active_entities():
            if e["norm"] == norm_name(body.name) and e["class_id"] == body.class_id:
                raise ValueError(f"“{e['name']}” already exists in this class")
        eid = st.add_entity(body.class_id, body.name.strip(), "human", body.aliases, o.version_str, body.reviewer,
                            valid_from=bt.norm_time(body.valid_from), valid_to=bt.norm_time(body.valid_to))
        st.add_rule("type_example", {"name": body.name.strip(), "class": body.class_id}, body.reviewer, "review")
        return {"id": eid}

    def merge_many(self, body: MergeMany) -> dict[str, Any]:
        done = []
        for src in body.sources:
            if src != body.target:
                self.svc.review.merge_entities(src, body.target, body.reviewer)
                done.append(src)
        return {"merged": done, "into": body.target}

    def retype_many(self, body: RetypeMany) -> dict[str, Any]:
        for eid in body.ids:
            self.svc.review.retype_entity(eid, body.class_id, body.reviewer)
        return {"retyped": len(body.ids), "class_id": body.class_id}

    def not_duplicate(self, body: NotDuplicate) -> dict[str, Any]:
        a, b = self.st.entity(body.a), self.st.entity(body.b)
        if a is None or b is None:
            raise KeyError(body.a if a is None else body.b)
        self.svc.review.forbid_link(a["name"], b["id"], body.reviewer)
        self.svc.review.forbid_link(b["name"], a["id"], body.reviewer)
        return {"kept_apart": [a["id"], b["id"]]}

    # ---- facts ---------------------------------------------------------------------------
    def facts(self, q: str = "", review: str = "", state: str = "live", property_id: str = "", class_id: str = "",
              entity_id: str = "", doc_id: str = "", flagged: bool | None = None, min_conf: float | None = None,
              max_conf: float | None = None, sort: str = "recent", offset: int = 0, limit: int = 50) -> dict[str, Any]:
        if (v := self._es()) is not None:
            return v.facts(q, review, state, property_id, class_id, entity_id, doc_id, flagged, min_conf, max_conf, sort, offset, limit)
        st, ctx = self.st, self._ctx()
        o = ctx["o"]
        where: list[Any] = []
        if property_id:
            where.append(S.assertions.c.property_id == property_id)
        if entity_id:
            where.append((S.assertions.c.subject_id == entity_id) | (S.assertions.c.object_id == entity_id))
        if doc_id:
            ids = {ev["target_id"] for ev in st.rows(S.evidence, S.evidence.c.doc_id == doc_id)}
            where.append(S.assertions.c.id.in_(ids))
        want = {r for r in review.upper().split(",") if r}
        states = {"live": set(LIVE_FACT_STATES), "all": None}.get(state, {state})
        if "REJECTED" in want and state == "live":
            states = None
        classes = {class_id, *o.descendants(class_id)} if class_id else None
        ql = q.strip().lower()
        out, by_review, by_prop = [], Counter(), Counter()
        for a in st.rows(S.assertions, *where):
            if states is not None and a["status"] not in states:
                continue
            f = self._fact(a, ctx)
            if classes is not None and not ((f["subject"] and f["subject"]["class_id"] in classes) or
                                            (f["object"] and f["object"]["class_id"] in classes)):
                continue
            if flagged is not None and f["flagged"] != flagged:
                continue
            c = f["confidence"] if f["confidence"] is not None else 0.0
            if (min_conf is not None and c < min_conf) or (max_conf is not None and c > max_conf):
                continue
            if ql:
                hay = " ".join(str(x) for x in ((f["subject"] or {}).get("name"), f["property"]["label"],
                                                (f["object"] or {}).get("name"), f["value"]) if x).lower()
                if ql not in hay:
                    continue
            by_review[f["review"]] += 1
            if want and f["review"] not in want:
                continue
            by_prop[a["property_id"]] += 1
            out.append(f)
        keys = {"recent": lambda f: f["created_at"] or "", "confidence": lambda f: f["confidence"] or 0,
                "subject": lambda f: ((f["subject"] or {}).get("name") or "").lower(), "property": lambda f: f["property"]["label"]}
        out.sort(key=keys.get(sort.lstrip("-"), keys["recent"]), reverse=sort in ("recent", "-confidence"))
        page = out[offset:offset + limit]
        ev = self._evidence_index([f["id"] for f in page])
        items = {i["target_id"]: i for i in st.rows(S.review_items, S.review_items.c.status == "open",
                                                    S.review_items.c.target_id.in_([f["id"] for f in page]))} if page else {}
        for f in page:
            f["evidence"], f["evidence_count"] = ev[f["id"]][:4], len(ev[f["id"]])
            it = items.get(f["id"])
            f["open_item"] = {"id": it["id"], "kind": it["kind"]} if it else None
        return {"total": len(out), "items": page,
                "facets": {"review": dict(by_review), "property": [{"id": k, "label": o.properties[k].label if k in o.properties else k, "n": n}
                                                                  for k, n in by_prop.most_common()]}}

    def fact(self, fid: str) -> dict[str, Any]:
        a = self.st.get(S.assertions, fid)
        if a is None:
            raise KeyError(fid)
        ctx = self._ctx()
        f = self._fact(a, ctx, self._evidence_index([fid])[fid])
        f["evidence_count"] = len(f["evidence"])
        return f

    def edit_fact(self, fid: str, body: FactEdit) -> dict[str, Any]:
        st = self.st
        a = st.get(S.assertions, fid)
        if a is None:
            raise KeyError(fid)
        if a["status"] in ("rejected", "retracted", "superseded"):
            raise ValueError(f"this fact is {a['status']} and can no longer be edited")
        edit = dict(body.edit)
        o = st.ontology()
        pid = edit.get("property_id", a["property_id"])
        if pid not in o.properties:
            raise KeyError(pid)
        if o.properties[pid].kind == "object" and not (edit.get("object_id") or a["object_id"]):
            raise ValueError("choose the entity this fact points to")
        if edit.get("object_id") and st.entity(edit["object_id"]) is None:
            raise KeyError(edit["object_id"])
        res = self.svc.review._edit(a, edit, body.reviewer, body.reason)
        st.update(S.review_items, (S.review_items.c.target_id == fid) & (S.review_items.c.status == "open"),
                  status="edited", decided_by=body.reviewer, decided_at=S.now())
        self.svc.review.revalidate()
        return res

    def add_fact(self, body: FactNew) -> dict[str, Any]:
        st = self.st
        o = st.ontology()
        p = o.properties.get(body.property_id)
        s = st.entity(body.subject_id)
        if p is None or s is None:
            raise KeyError(body.property_id if p is None else body.subject_id)
        ob = None
        if p.kind == "object":
            ob = st.entity(body.object_id or "")
            if ob is None:
                raise ValueError("choose the entity this fact points to")
        elif body.value in (None, ""):
            raise ValueError("a value is required")
        vnorm = normalize(body.value, p.range if p.range != "string" else None)[1] if p.kind == "data" else None
        vf, vt = bt.norm_time(body.valid_from) or S.now()[:10], bt.norm_time(body.valid_to)
        if vt and vf >= vt:
            raise ValueError("valid_from must be before valid_to")
        with st.acting("human", body.reviewer, "add fact", atomic=True):
            if p.cardinality == "one" and body.assertion_status == "asserted":
                # a person's statement takes its place on the timeline: it ends the value that held when it starts
                # and it ends where the next known value starts
                for other in st.rows(S.assertions, S.assertions.c.subject_id == s["id"], S.assertions.c.property_id == p.id,
                                     S.assertions.c.status.in_(["committed", "superseded"])):
                    if other["assertion_status"] != "asserted":
                        continue
                    of, ot = other["valid_from"] or "", other["valid_to"]
                    if of < vf and (ot is None or ot > vf):
                        st.close_valid(S.assertions, other["id"], vf, reason="replaced by a person's statement")
                    elif of >= vf and (vt is None or of < vt):
                        vt = of if of > vf else vt
            fid = st.insert(S.assertions, subject_id=s["id"], property_id=p.id, object_id=ob["id"] if ob else None,
                            value=body.value if p.kind == "data" else None, value_norm=vnorm, assertion_status=body.assertion_status,
                            confidence=1.0, status="superseded" if vt and vt <= bt.today() else "committed", speaker=None,
                            valid_from=vf, valid_to=vt, ontology_version=o.version_str, origin="human", locked=True,
                            features={"note": body.note} if body.note else {}, run_id=None)
        st.set_tag("fact", fid, "REVIEWED", body.reviewer)
        st.log_abox({"op": "assert", "id": fid, "manual": True}, "human", body.reviewer)
        return {"assertion_id": fid}

    # ---- review queue ---------------------------------------------------------------------
    def queue(self, kind: str = "", offset: int = 0, limit: int = 30) -> dict[str, Any]:
        """Open review items, most useful first, each with the fact or entity it is about."""
        st, ctx = self.st, self._ctx()
        o = ctx["o"]
        items = st.rows(S.review_items, S.review_items.c.status == "open", order=S.review_items.c.priority.desc())
        kinds = Counter(i["kind"] for i in items)
        if kind:
            items = [i for i in items if i["kind"] == kind]
        page = items[offset:offset + limit]
        fact_ids = [i["target_id"] for i in page if i["kind"] not in ("retype", "lock_conflict", "duplicate", "contradiction")]
        rows = {a["id"]: a for a in st.rows(S.assertions, S.assertions.c.id.in_(fact_ids))} if fact_ids else {}
        ev = self._evidence_index(list(rows))
        lab = self._label(ctx)
        out = []
        for i in page:
            v: dict[str, Any] = {"id": i["id"], "kind": i["kind"], "confidence": i["confidence"], "created_at": i["created_at"],
                                 "payload": i["payload"] or {}}
            if i["target_id"] in rows:
                v["fact"] = self._fact(rows[i["target_id"]], ctx, ev[i["target_id"]])
            elif i["kind"] == "retype":
                e = self._resolve(ctx["ents"], i["target_id"])
                sug = (i["payload"] or {}).get("suggested")
                v["entity"] = {"id": e["id"], "name": e["name"], "class_id": e["class_id"], "class": lab(e["class_id"])} if e else None
                v["suggested"] = {"id": sug, "label": o.classes[sug].label} if sug in o.classes else None
            elif i["kind"] == "lock_conflict":
                v["text"] = describe_op((i["payload"] or {}).get("op", {}), lab)
            elif i["kind"] in ("duplicate", "contradiction"):
                from .knowledge import describe_item

                v["detail"] = describe_item(st, i)
            out.append(v)
        return {"total": len(items), "items": out, "facets": {"kind": dict(kinds)}}

    def changesets(self) -> list[dict[str, Any]]:
        out = []
        for c in self.st.rows(S.change_sets, order=S.change_sets.c.created_at.desc(), limit=100):
            ops = Counter(r["status"] for r in self.st.rows(S.change_ops, S.change_ops.c.changeset_id == c["id"]))
            out.append({**{k: c[k] for k in ("id", "status", "kind", "author", "base_version", "version_after", "rationale",
                                              "created_at", "decided_at")}, "ops": dict(ops), "op_count": sum(ops.values())})
        return out

    def changeset(self, cs_id: str) -> dict[str, Any]:
        st = self.st
        cs = st.get(S.change_sets, cs_id)
        if cs is None:
            raise KeyError(cs_id)
        ctx = self._ctx()
        o: Ontology = ctx["o"]
        rows = st.rows(S.change_ops, S.change_ops.c.changeset_id == cs_id, order=S.change_ops.c.idx)
        names = {r["op"]["id"]: r["op"].get("label", "") for r in rows if r["op"].get("id")}
        for r in rows:
            for part in r["op"].get("into", []):
                names[part["id"]] = part.get("label", "")
        base = self._label(ctx)

        def lab(x: Any) -> str:
            got = base(x)
            return names.get(x, got) if got == x and isinstance(x, str) else got

        docs = {d["id"]: d["title"] for d in st.rows(S.documents)}
        ops = []
        for r in rows:
            target = r["op"].get("id") or r["op"].get("target") or r["op"].get("source")
            el = o.get(target) if isinstance(target, str) else None
            ops.append({"id": r["id"], "op": r["op"], "text": describe_op(r["op"], lab), "status": r["status"],
                        "confidence": r["confidence"], "support": r["support"], "reason": r["reason"], "note": r["note"],
                        "target": target, "target_kind": None if el is None else ("class" if el.__class__.__name__ == "ClassDef" else "property"),
                        "evidence": [{**ev, "doc_title": docs.get(ev.get("doc_id"), "")} for ev in (r["evidence"] or [])[:3]]})
        return {**cs, "ops": ops}

    # ---- sources -------------------------------------------------------------------------
    def documents(self, q: str = "", source_type: str = "", offset: int = 0, limit: int = 50) -> dict[str, Any]:
        if (v := self._es()) is not None:
            return v.documents(q, source_type, offset, limit)
        st = self.st
        nfacts: dict[str, set[str]] = defaultdict(set)
        for ev in st.rows(S.evidence, S.evidence.c.target_kind == "assertion"):
            nfacts[ev["doc_id"]].add(ev["target_id"])
        nents: dict[str, set[str]] = defaultdict(set)
        for m in st.rows(S.mentions):
            nents[m["doc_id"]].add(m["entity_id"])
        ql = q.strip().lower()
        rows = []
        for d in st.rows(S.documents, order=S.documents.c.created_at.desc()):
            if d["status"] == "superseded" or (source_type and d["source_type"] != source_type):
                continue
            pos = d["body"].lower().find(ql) if ql else -1
            if ql and pos < 0 and ql not in (d["title"] or "").lower():
                continue
            rows.append({"id": d["id"], "title": d["title"] or d["source_ref"], "source_type": d["source_type"], "source_ref": d["source_ref"],
                         "revision": d["revision"], "date": (d["meta"] or {}).get("date"), "facts": len(nfacts.get(d["id"], ())),
                         "entities": len(nents.get(d["id"], ())), "length": len(d["body"]),
                         "snippet": d["body"][max(0, pos - 60):pos + 120].replace("\n", " ") if pos >= 0 else None})
        rows.sort(key=lambda r: (r["date"] or "", r["title"]), reverse=True)
        return {"total": len(rows), "items": rows[offset:offset + limit],
                "facets": {"source_type": dict(Counter(r["source_type"] for r in rows))}}

    def document(self, doc_id: str) -> dict[str, Any]:
        st = self.st
        d = st.get(S.documents, doc_id)
        if d is None:
            raise KeyError(doc_id)
        ctx = self._ctx()
        evs = st.rows(S.evidence, S.evidence.c.doc_id == doc_id, S.evidence.c.target_kind == "assertion", order=S.evidence.c.start)
        rows = {a["id"]: a for a in st.rows(S.assertions, S.assertions.c.id.in_({e["target_id"] for e in evs}))} if evs else {}
        spans: dict[tuple[int, int], list[str]] = defaultdict(list)
        for e in evs:
            if e["target_id"] in rows and e["target_id"] not in spans[(e["start"], e["end"])]:
                spans[(e["start"], e["end"])].append(e["target_id"])
        mentions = []
        for m in st.rows(S.mentions, S.mentions.c.doc_id == doc_id, order=S.mentions.c.start):
            e = self._resolve(ctx["ents"], m["entity_id"])
            if e is not None:
                mentions.append({"start": m["start"], "end": m["end"], "entity_id": e["id"], "name": e["name"], "class_id": e["class_id"]})
        return {"id": d["id"], "title": d["title"] or d["source_ref"], "source_type": d["source_type"], "source_ref": d["source_ref"],
                "revision": d["revision"], "meta": d["meta"] or {}, "body": d["body"],
                "segments": st.rows(S.segments, S.segments.c.doc_id == doc_id, order=S.segments.c.idx),
                "evidence": [{"start": s, "end": e, "facts": ids} for (s, e), ids in sorted(spans.items())],
                "mentions": mentions, "facts": {i: self._fact(a, ctx) for i, a in rows.items()},
                "unmapped": [{"label": u["label"], "kind": u["kind"], "context": u["context"]}
                             for u in st.rows(S.unmapped, S.unmapped.c.doc_id == doc_id)]}

    # ---- search --------------------------------------------------------------------------
    def search(self, q: str, limit: int = 6) -> dict[str, Any]:
        if (v := self._es()) is not None:
            return v.box(q, limit)
        ql = q.strip().lower()
        if not ql:
            return {"classes": [], "properties": [], "entities": [], "facts": [], "documents": []}
        o = self.st.ontology()

        def rank(label: str, aliases: list[str]) -> int | None:
            names = [label.lower(), *(a.lower() for a in aliases)]
            if ql in names:
                return 0
            if any(n.startswith(ql) for n in names):
                return 1
            return 2 if any(ql in n for n in names) else None

        def top(rows: list[tuple[int, dict[str, Any]]]) -> list[dict[str, Any]]:
            return [r for _, r in sorted(rows, key=lambda x: (x[0], x[1]["label"].lower()))[:limit]]

        cls = [(r, {"id": c.id, "label": c.label, "hint": c.definition}) for c in o.active_classes()
               if (r := rank(c.label, c.aliases)) is not None]
        prp = [(r, {"id": p.id, "label": p.label, "hint": f"{o.classes[p.domain].label if p.domain in o.classes else ''} to "
                    f"{o.classes[p.range].label if p.range in o.classes else p.range}"})
               for p in o.active_properties() if (r := rank(p.label, p.aliases)) is not None]
        ent = [(r, {"id": e["id"], "label": e["name"], "hint": o.classes[e["class_id"]].label if e["class_id"] in o.classes else ""})
               for e in self.st.active_entities() if (r := rank(e["name"], e["aliases"] or [])) is not None]
        return {"classes": top(cls), "properties": top(prp), "entities": top(ent),
                "facts": self.facts(q=q, limit=limit, sort="-confidence")["items"],
                "documents": self.documents(q=q, limit=limit)["items"]}

    # ---- history -------------------------------------------------------------------------
    def history(self, layer: str = "", humans_only: bool = False, before: int | None = None, limit: int = 60,
                ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        """The op log, newest first, with consecutive entries of one change set or one agent run folded together."""
        st = self.st
        ctx = ctx or self._ctx()
        lab = self._label(ctx)
        where: list[Any] = []
        if layer in ("tbox", "abox"):
            where.append(S.oplog.c.layer == layer)
        if humans_only:
            where.append(S.oplog.c.author_kind == "human")
        if before:
            where.append(S.oplog.c.seq < before)
        sets = {c["id"]: c for c in st.rows(S.change_sets)}
        groups: list[dict[str, Any]] = []
        last_seq = None
        for r in st.rows(S.oplog, *where, order=S.oplog.c.seq.desc(), limit=2000):
            key = (r["layer"], r["changeset_id"] or (f"agents|{r['created_at'][:16]}" if r["author_kind"] != "human" else f"seq{r['seq']}"))
            if groups and groups[-1]["_key"] == key:
                g = groups[-1]
            else:
                if len(groups) >= limit:
                    break
                cs = sets.get(r["changeset_id"] or "")
                g = {"_key": key, "seq": r["seq"], "layer": r["layer"], "author": r["author"], "author_kind": r["author_kind"],
                     "at": r["created_at"], "version": r["version"] or None, "changeset_id": r["changeset_id"],
                     "changeset": {k: cs[k] for k in ("status", "kind", "rationale", "base_version", "version_after")} if cs else None,
                     "kinds": Counter(), "entries": []}
                groups.append(g)
            g["kinds"][r["op"].get("op", "")] += 1
            if len(g["entries"]) < 60:
                op = r["op"]
                g["entries"].append({"seq": r["seq"], "text": describe_op(op, lab), "op": op.get("op"),
                                     "target": op.get("target") or op.get("id") or op.get("source"), "author_kind": r["author_kind"]})
            last_seq = r["seq"]
        fact_ops = [e for g in groups if g["author_kind"] == "human" or g["count"] <= 4 for e in g["entries"]
                    if e["op"] in ("assert", "approve", "retract", "supersede") and e["target"]]
        if fact_ops:
            ids = list({e["target"] for e in fact_ops})
            facts = {a["id"]: self._fact(a, ctx) for i in range(0, len(ids), 500)
                     for a in st.rows(S.assertions, S.assertions.c.id.in_(ids[i:i + 500]))}
            for e in fact_ops:
                f = facts.get(e["target"])
                if f and f["subject"]:
                    obj = f["object"]["name"] if f["object"] else f["value"]
                    e["text"] += f": {f['subject']['name']}, {f['property']['label']}, {obj}"
                    e["entity"] = f["subject"]["id"]
        for g in groups:
            g.pop("_key")
            g["count"] = sum(g["kinds"].values())
            g["kinds"] = dict(g["kinds"])
        return {"items": groups, "next_before": last_seq if groups and last_seq and last_seq > 1 and len(groups) >= limit else None}

    def rules(self) -> list[dict[str, Any]]:
        """What the service has learned from people, each rule as a sentence."""
        ctx = self._ctx()
        lab = self._label(ctx)
        out = []
        for r in self.st.active_rules():
            p, k = r["payload"] or {}, r["kind"]
            text = {
                "forbid_type": lambda: f"Never propose a class called “{p.get('label')}”",
                "forbid_property": lambda: f"Never propose a property called “{p.get('label')}”",
                "forbid_entity": lambda: f"Do not create an entity called “{p.get('name')}”",
                "force_parent": lambda: f"“{p.get('child')}” is always a kind of “{p.get('parent')}”",
                "must_link": lambda: f"The name “{p.get('name')}” always means “{lab(p.get('entity_id'))}”",
                "cannot_link": lambda: f"“{p.get('a')}” is never the same thing as “{lab(p.get('b'))}”",
                "block_fact": lambda: f"Do not record again: {lab(p.get('subject'))}, {lab(p.get('property'))}, {lab(p.get('object'))}",
                "type_example": lambda: f"“{p.get('name')}” is a {lab(p.get('class'))}",
                "predicate_status": lambda: f"Under “{lab(p.get('property'))}”, the wording “{p.get('predicate')}” means {p.get('status')}",
                "fact_example": lambda: f"Example for “{lab(p.get('property'))}” ({p.get('verdict')}): “{p.get('quote')}”",
                "rejected_op": lambda: f"Do not propose again: {str(p.get('signature', '')).replace('|', ', ')}",
            }.get(k, lambda: f"{k.replace('_', ' ')}: {p}")()
            out.append({"id": r["id"], "kind": k, "text": text, "by": r["created_by"], "at": r["created_at"]})
        return out[::-1]

    def versions(self) -> list[dict[str, Any]]:
        sets = {c["id"]: c for c in self.st.rows(S.change_sets)}
        out = []
        prev = "0.0.0"
        for v in self.st.versions():
            cs = sets.get(v["changeset_id"] or "")
            out.append({**v, "previous": prev, "author": cs["author"] if cs else None, "kind": cs["kind"] if cs else None,
                        "status": cs["status"] if cs else None, "rationale": cs["rationale"] if cs else None})
            prev = v["version"]
        return out[::-1]


def build_router(svc: Service, dep: list[Any]) -> APIRouter:
    ex = Explorer(svc)
    r = APIRouter(prefix="/ui", dependencies=dep, tags=["workbench"])

    def guard(fn: Any, *a: Any, **kw: Any) -> Any:
        try:
            return fn(*a, **kw)
        except KeyError as e:
            raise HTTPException(404, f"not found: {e}") from e
        except (ValueError, OpError, RuntimeError) as e:
            raise HTTPException(409 if isinstance(e, OpError) else 400, str(e)) from e

    @r.get("/summary")
    def summary() -> dict[str, Any]:
        return ex.summary()

    @r.get("/graph")
    def graph(version: str | None = None) -> dict[str, Any]:
        return guard(ex.graph, version)

    @r.get("/elements/{eid}")
    def element(eid: str) -> dict[str, Any]:
        return guard(ex.element, eid)

    @r.get("/entities")
    def entities(q: str = "", class_id: str = "", review: str = "", sort: str = "name", offset: int = 0, limit: int = 50) -> dict[str, Any]:
        return ex.entities(q, class_id, review, sort, offset, min(limit, 500))

    @r.post("/entities", status_code=201)
    def add_entity(body: EntityNew) -> dict[str, Any]:
        return guard(ex.add_entity, body)

    @r.post("/entities/merge")
    def merge_many(body: MergeMany) -> dict[str, Any]:
        return guard(ex.merge_many, body)

    @r.post("/entities/retype")
    def retype_many(body: RetypeMany) -> dict[str, Any]:
        return guard(ex.retype_many, body)

    @r.post("/entities/not-duplicate")
    def not_duplicate(body: NotDuplicate) -> dict[str, Any]:
        return guard(ex.not_duplicate, body)

    @r.get("/entities/{eid}")
    def entity(eid: str) -> dict[str, Any]:
        return guard(ex.entity, eid)

    @r.patch("/entities/{eid}")
    def patch_entity(eid: str, body: EntityPatch) -> dict[str, Any]:
        return guard(ex.patch_entity, eid, body)

    @r.get("/facts")
    def facts(q: str = "", review: str = "", state: str = "live", property_id: str = "", class_id: str = "", entity_id: str = "",
              doc_id: str = "", flagged: bool | None = None, min_conf: float | None = None, max_conf: float | None = None,
              sort: str = "recent", offset: int = 0, limit: int = 50) -> dict[str, Any]:
        return ex.facts(q, review, state, property_id, class_id, entity_id, doc_id, flagged, min_conf, max_conf, sort, offset,
                        min(limit, 500))

    @r.post("/facts", status_code=201)
    def add_fact(body: FactNew) -> dict[str, Any]:
        return guard(ex.add_fact, body)

    @r.get("/facts/{fid}")
    def fact(fid: str) -> dict[str, Any]:
        return guard(ex.fact, fid)

    @r.post("/facts/{fid}/edit")
    def edit_fact(fid: str, body: FactEdit) -> dict[str, Any]:
        return guard(ex.edit_fact, fid, body)

    @r.get("/queue")
    def queue(kind: str = "", offset: int = 0, limit: int = 30) -> dict[str, Any]:
        return ex.queue(kind, offset, min(limit, 200))

    @r.get("/changesets")
    def changesets() -> list[dict[str, Any]]:
        return ex.changesets()

    @r.get("/changesets/{cs_id}")
    def changeset(cs_id: str) -> dict[str, Any]:
        return guard(ex.changeset, cs_id)

    @r.get("/documents")
    def documents(q: str = "", source_type: str = "", offset: int = 0, limit: int = 50) -> dict[str, Any]:
        return ex.documents(q, source_type, offset, min(limit, 500))

    @r.get("/documents/{doc_id}")
    def document(doc_id: str) -> dict[str, Any]:
        return guard(ex.document, doc_id)

    @r.get("/search")
    def search(q: str = "") -> dict[str, Any]:
        return ex.search(q)

    @r.get("/history")
    def history(layer: str = "", humans_only: bool = False, before: int | None = None, limit: int = 60) -> dict[str, Any]:
        return ex.history(layer, humans_only, before, min(limit, 200))

    @r.get("/rules")
    def rules() -> list[dict[str, Any]]:
        return ex.rules()

    @r.get("/versions")
    def versions() -> list[dict[str, Any]]:
        return ex.versions()

    return r
