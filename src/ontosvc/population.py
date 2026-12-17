"""Instance population loop (ABox): closed extraction, grounding, schema mapping, entity
resolution, validation, calibrated confidence, then commit or queue for review.

Runs per document against the latest accepted ontology version. Confident, valid, asserted facts
commit on their own; everything else waits in the review queue. Nothing is silently dropped except
what a human rule explicitly blocks.
"""
from __future__ import annotations

import hashlib
import math
import os
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from . import bitemporal as bt
from . import store as S
from . import temporal as T
from .backends.base import RawFact, StepBackend
from .backends.heuristic import pred_key
from .extraction import DocExtraction, evidence_of, extract_document, name_key, prefetch, schema_view
from .ontology import Ontology
from .store import Store
from .text import HashEmbedder, cosine, norm_label
from .values import compatible, normalize


@dataclass
class PopParams:
    commit_threshold: float = 0.75
    audit_rate: float = 0.02
    audit_rate_cold: float = 0.25  # share of auto-commits sampled for review until a calibrator has been fitted
    embed_map: float = 0.8
    fuzzy_names: bool = True
    use_rules: bool = True
    use_grounding: bool = True
    temporal: bool = True  # read valid time from the wording of the supporting sentence
    time_source: str = field(default_factory=lambda: os.environ.get("ONTOSVC_TIME_SOURCE", "backend"))  # backend | rules | both
    hold_low_confidence: bool = False  # True restores the gated flow: facts under the threshold wait for a reviewer


FEATURES = ["bias", "logit_p0", "verified", "log_support", "signature_mapped", "pronoun", "type_inferred", "table"]


class Calibrator:
    """Maps pipeline signals to the probability that a reviewer would accept the fact.

    Until the review log holds enough decisions it falls back to a fixed rule. The model's own
    stated confidence is only one input; verifier verdict and cross-document support carry weight."""

    def __init__(self, weights: list[float] | None = None):
        self.w = np.array(weights) if weights else None

    @staticmethod
    def prior(f: dict[str, Any]) -> float:
        p = float(f.get("backend_conf", 0.8))
        if f.get("mapped_by") == "signature":
            p *= 0.7
        if not f.get("verified", True):
            p *= 0.5
        elif f.get("verify_conf", 0.0) >= 0.85:
            p = 1 - (1 - p) * 0.4  # an independent verifier that is itself sure: both must be wrong for the fact to be wrong
        if f.get("type_inferred"):
            p *= 0.9
        return float(min(0.99, 1 - (1 - p) * 0.6 ** (max(1, f.get("support", 1)) - 1)))

    @classmethod
    def vector(cls, f: dict[str, Any]) -> np.ndarray:
        p0 = min(0.99, max(0.01, cls.prior(f)))
        return np.array([1.0, math.log(p0 / (1 - p0)), 1.0 if f.get("verified", True) else 0.0,
                         math.log(max(1, f.get("support", 1))), 1.0 if f.get("mapped_by") == "signature" else 0.0,
                         1.0 if f.get("pronoun") else 0.0, 1.0 if f.get("type_inferred") else 0.0,
                         1.0 if f.get("table") else 0.0])

    def score(self, f: dict[str, Any]) -> float:
        if self.w is None:
            return self.prior(f)
        return float(1 / (1 + math.exp(-float(np.clip(self.vector(f) @ self.w, -30, 30)))))

    @classmethod
    def fit(cls, rows: list[tuple[dict[str, Any], bool]], l2: float = 1.0, steps: int = 800) -> "Calibrator":
        if len(rows) < 15:
            return cls()
        X = np.stack([cls.vector(f) for f, _ in rows])
        y = np.array([1.0 if ok else 0.0 for _, ok in rows])
        # two pseudo-observations at the mean keep the fit finite when reviewers accepted (or rejected) everything
        X = np.vstack([X, X.mean(axis=0), X.mean(axis=0)])
        y = np.r_[y, 1.0, 0.0]
        w = np.zeros(X.shape[1])
        w[1] = 1.0
        for _ in range(steps):
            p = 1 / (1 + np.exp(-np.clip(X @ w, -30, 30)))
            grad = X.T @ (p - y) / len(y) + l2 * np.r_[0.0, w[1:]] / len(y)
            w -= 0.5 * grad
        return cls(w.tolist())

    @classmethod
    def load(cls, store: Store) -> "Calibrator":
        return cls(store.kv_get("calibrator"))


def fit_calibrator_from_reviews(store: Store) -> Calibrator:
    """Refit on every decided assertion review (accept = positive; reject or edit = negative)."""
    rows = []
    for it in store.rows(S.review_items, S.review_items.c.kind.in_(["assertion", "audit", "conflict"]),
                         S.review_items.c.status.in_(["accepted", "rejected", "edited"])):
        a = store.get(S.assertions, it["target_id"])
        if a and a["features"]:
            rows.append((a["features"], it["status"] == "accepted"))
    cal = Calibrator.fit(rows)
    if cal.w is not None:
        store.kv_set("calibrator", cal.w.tolist())
    return cal


class Population:
    def __init__(self, store: Store, backend: StepBackend, params: PopParams | None = None, embedder: Any = None):
        self.store, self.backend, self.p = store, backend, params or PopParams()
        self.embedder = embedder or HashEmbedder()
        self.stats: Counter = Counter()

    # ---- schema mapping -----------------------------------------------------------------
    def _index(self, onto: Ontology) -> None:
        self.onto = onto
        self.cls_ix: dict[str, str] = {}
        for c in onto.active_classes():
            for lab in [c.label, *c.aliases]:
                self.cls_ix.setdefault(norm_label(lab), c.id)
        self.obj_ix: dict[str, list[tuple[str, bool]]] = defaultdict(list)
        self.data_ix: dict[str, list[str]] = defaultdict(list)
        for p in onto.active_properties():
            for lab in [p.label, *p.aliases]:
                if p.kind == "object":
                    self.obj_ix[pred_key(lab.lstrip("~"))].append((p.id, lab.startswith("~")))
                else:
                    self.data_ix[pred_key(lab)].append(p.id)
        self._cls_vec = {c.id: self.embedder.embed(c.label) for c in onto.active_classes()}

    def _map_class(self, label: str | None) -> str | None:
        if not label:
            return None
        k = norm_label(label)
        if k in self.cls_ix:
            return self.cls_ix[k]
        v = self.embedder.embed(label)
        best = max(self._cls_vec.items(), key=lambda kv: cosine(v, kv[1]), default=None)
        if best and cosine(v, best[1]) >= self.p.embed_map:
            self.cls_ix[k] = best[0]
            return best[0]
        return None

    def _compatible(self, cid: str | None, required: str) -> bool:
        """A class satisfies a domain or range if it sits on the same branch (more or less specific)."""
        return cid is None or self.onto.is_a(cid, required) or self.onto.is_a(required, cid)

    def _map_object_prop(self, pred: str, s_cls: str | None, o_cls: str | None) -> tuple[str, bool, str] | None:
        cands = self.obj_ix.get(pred_key(pred), [])
        fits = [(pid, inv) for pid, inv in cands
                if self._compatible(o_cls if inv else s_cls, self.onto.properties[pid].domain)
                and self._compatible(s_cls if inv else o_cls, self.onto.properties[pid].range)]
        if fits:
            return fits[0][0], fits[0][1], "label"
        if cands and (s_cls is None or o_cls is None):
            return cands[0][0], cands[0][1], "label"
        if s_cls and o_cls:  # signature fallback: the only property between these two classes
            sig = []
            for p in self.onto.active_properties("object"):
                if self.onto.is_a(s_cls, p.domain) and self.onto.is_a(o_cls, p.range):
                    sig.append((p.id, False))
                elif self.onto.is_a(o_cls, p.domain) and self.onto.is_a(s_cls, p.range):
                    sig.append((p.id, True))
            if len(sig) == 1:
                return sig[0][0], sig[0][1], "signature"
        return None

    def _map_data_prop(self, pred: str, s_cls: str | None, dtype: str) -> tuple[str, str] | None:
        cands = self.data_ix.get(pred_key(pred), [])
        fits = [pid for pid in cands if self._compatible(s_cls, self.onto.properties[pid].domain)]
        if fits:
            typed = [pid for pid in fits if compatible(self.onto.properties[pid].range, dtype)]
            return (typed or fits)[0], "label"
        if s_cls and dtype in ("date", "money", "integer", "number"):
            sig = [p.id for p in self.onto.active_properties("data")
                   if self.onto.is_a(s_cls, p.domain) and compatible(p.range, dtype)]
            if len(sig) == 1:
                return sig[0], "signature"
        return None

    # ---- entity resolution ----------------------------------------------------------------
    def _load_entities(self) -> None:
        self.ent_ix: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.ents: dict[str, dict[str, Any]] = {}
        for e in self.store.active_entities():
            self._index_entity(e)
        self.cannot_link, self.must_link = set(), {}
        self.no_entity: set[str] = set()  # names a reviewer rejected as entities
        self.blocked: set[tuple] = set()
        self.polarity: dict[tuple[str, str], str] = {}
        if not self.p.use_rules:
            return
        for r in self.store.active_rules():
            p = r["payload"]
            if r["kind"] == "cannot_link":
                self.cannot_link.add(frozenset((p["a"], p["b"])))
            elif r["kind"] == "must_link":
                self.must_link[name_key(p["name"])] = p["entity_id"]
            elif r["kind"] == "forbid_entity":
                self.no_entity.add(name_key(p["name"]))
            elif r["kind"] == "block_fact":
                self.blocked.add((p["subject"], p["property"], p["object"]))
            elif r["kind"] == "predicate_status":  # a reviewer fixed how this wording should be read
                self.polarity[(p["predicate"], p["property"])] = p["status"]

    def _index_entity(self, e: dict[str, Any]) -> None:
        self.ents[e["id"]] = e
        for n in [e["name"], *e["aliases"]]:
            if e not in self.ent_ix[name_key(n)]:
                self.ent_ix[name_key(n)].append(e)

    def _bare_name(self, name: str, cls: str | None) -> str:
        """"the Apex plan" and "Nordics territory" name the entities "Apex" and "Nordics": drop a leading article and
        a trailing type word when that word is a label or alias of the entity's own class branch."""
        words = name.split()
        if len(words) > 1 and words[0].lower() in ("the", "a", "an", "our", "their"):
            words = words[1:]
        for n in (2, 1):
            if len(words) > n:
                tail = self.cls_ix.get(norm_label(" ".join(words[-n:])))
                if tail and (cls is None or self.onto.is_a(cls, tail) or self.onto.is_a(tail, cls)):
                    words = words[:-n]
                    break
        return " ".join(words) or name

    def _resolve(self, name: str, cls: str | None, version: str) -> tuple[str | None, bool]:
        """Returns (entity id, created). Blocking by normalised name and aliases, then class compatibility;
        near-miss names go to the backend's set clustering. Human must-link and cannot-link rules win."""
        name = self._bare_name(name, cls)
        k = name_key(name)
        if k in self.no_entity:
            return None, False
        forced = self.must_link.get(k)
        if forced and (e := self.store.entity(forced)):
            return e["id"], False
        cands = [e for e in self.ent_ix.get(k, []) if e["status"] == "active"]
        if not cands and self.p.fuzzy_names and len(k) >= 8:
            near = [e for kk, es in self.ent_ix.items() if abs(len(kk) - len(k)) <= 1 and _edit1(kk, k) for e in es]
            if near:
                groups = self.backend.cluster_entities([{"name": name}] + [{"name": e["name"]} for e in near])
                cands = [near[i - 1] for g in groups if 0 in g for i in g if i > 0]
        for e in cands:
            if frozenset((k, e["id"])) in self.cannot_link:
                continue
            if cls is None or self.onto.is_a(cls, e["class_id"]) or self.onto.is_a(e["class_id"], cls):
                if cls and cls != e["class_id"] and self.onto.is_a(cls, e["class_id"]) and not e["locked"]:
                    self.store.update(S.entities, S.entities.c.id == e["id"], class_id=cls)  # more specific type
                    self.store.log_abox({"op": "retype_entity", "id": e["id"], "from": e["class_id"], "to": cls}, "agent", "population")
                    e["class_id"] = cls
                    self.stats["retyped"] += 1
                if name_key(e["name"]) != k and name not in e["aliases"]:
                    e["aliases"].append(name)
                    self.store.update(S.entities, S.entities.c.id == e["id"], aliases=e["aliases"])
                    self._index_entity(e)
                return e["id"], False
        if cls is None:
            return None, False
        for e in cands:  # same name, different branch: one thing unless the two classes are declared disjoint
            if frozenset((k, e["id"])) in self.cannot_link or name_key(e["name"]) != k or self._disjoint(cls, e["class_id"]):
                continue
            if not self.store.count(S.review_items, S.review_items.c.target_id == e["id"], S.review_items.c.kind == "retype",
                                    S.review_items.c.status == "open"):
                self.store.insert(S.review_items, kind="retype", target_id=e["id"], status="open", confidence=0.5, priority=0.6,
                                  payload={"suggested": cls, "current": e["class_id"], "name": name,
                                           "note": "the same name was used with two unrelated classes"})
            self.stats["type_conflicts"] += 1
            return e["id"], False
        eid = self.store.add_entity(cls, name, "agent", version=version)
        self._index_entity(self.store.get(S.entities, eid))  # type: ignore[arg-type]
        self.stats["entities_created"] += 1
        return eid, True

    def _disjoint(self, a: str, b: str) -> bool:
        o = self.onto
        xs, ys = [a, *o.ancestors(a)], {b, *o.ancestors(b)}
        return any(d in ys for x in xs if x in o.classes for d in o.classes[x].disjoint_with)

    # ---- per document ---------------------------------------------------------------------
    def run(self, doc_ids: list[str], run_id: str | None = None) -> dict[str, Any]:
        onto = self.store.ontology()
        if not onto.active_classes():
            raise RuntimeError("no accepted ontology version yet: accept a discovery change set first (cold start)")
        self._index(onto)
        self._load_entities()
        self.cal = Calibrator.load(self.store)
        view = schema_view(onto, self.store if self.p.use_rules else None, closed=True)
        prefetch(self.store, self.backend, doc_ids, view, verify=True)
        with self.store.acting("agent", "population", f"run {run_id}" if run_id else "population"):
            for doc_id in doc_ids:
                dx = extract_document(self.store, self.backend, doc_id, view)
                self.stats["dropped_ungrounded"] += dx.dropped_ungrounded
                self._document(dx, onto, run_id)
                self.store.update(S.documents, S.documents.c.id == doc_id, status="extracted")
            from .dedupe import merge_duplicates

            self.stats["duplicates_merged"] = merge_duplicates(self.store, reason="near-duplicate facts")["merged"]
        return {**self.stats, "ontology_version": onto.version_str, "backend": self.backend.name}

    def _document(self, dx: DocExtraction, onto: Ontology, run_id: str | None) -> None:
        version = onto.version_str
        # 1. types per name inside the document
        types: dict[str, Counter] = defaultdict(Counter)
        surface: dict[str, str] = {}
        for m in dx.mentions:
            if not m.pronoun:
                surface.setdefault(name_key(m.text), m.text)
                cid = self._map_class(m.type_label)
                if cid:
                    types[name_key(m.text)][cid] += 1
                elif m.type_label:
                    self.store.insert(S.unmapped, doc_id=dx.doc_id, kind="class", label=m.type_label, context=m.text)
        for f in dx.facts:
            for name, tl in ((f.subject, f.subject_type), (f.object, f.object_type)):
                if name:
                    surface.setdefault(name_key(name), name)
                    cid = self._map_class(tl)
                    if cid and not types[name_key(name)]:
                        types[name_key(name)][cid] += 1

        def doc_type(k: str) -> str | None:
            c = types.get(k)
            if not c:
                known = [e for e in self.ent_ix.get(k, []) if e["status"] == "active"]
                return known[0]["class_id"] if known else None
            anc = {a for cid in c for a in onto.ancestors(cid)}
            leaf = {cid: n for cid, n in c.items() if cid not in anc} or dict(c)
            return sorted(leaf.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]

        # 2. map facts to the schema
        planned = []
        inferred: dict[str, str] = {}
        for f in dx.facts:
            sk = name_key(f.subject)
            s_cls = doc_type(sk)
            is_rel = f.object is not None
            ok = name_key(f.object) if f.object else None
            o_cls = doc_type(ok) if ok else None
            if not is_rel and f.datatype is None and (types.get(name_key(f.value or "")) or self.ent_ix.get(name_key(f.value or ""))):
                is_rel, ok = True, name_key(f.value or "")
                o_cls = doc_type(ok)
                surface.setdefault(ok, f.value or "")
            if is_rel:
                mp = self._map_object_prop(f.predicate, s_cls, o_cls)
                if mp is None and o_cls is None:  # maybe a literal that looked like a name
                    dm = self._map_data_prop(f.predicate, s_cls, "string")
                    if dm:
                        planned.append((f, sk, None, dm[0], False, dm[1], f.object))
                        continue
                if mp is None:
                    self.stats["unmapped_facts"] += 1
                    self.store.insert(S.unmapped, doc_id=dx.doc_id, kind="property", label=f.predicate, context=f.quote)
                    continue
                pid, inv, how = mp
                prop = onto.properties[pid]
                for k, need in ((sk, prop.range if inv else prop.domain), (ok, prop.domain if inv else prop.range)):
                    if doc_type(k) is None:  # type inferred from the property signature
                        inferred.setdefault(k, need)  # type: ignore[arg-type]
                planned.append((f, sk, ok, pid, inv, how, None))
            else:
                dtype, _ = normalize(f.value, f.datatype)
                dm = self._map_data_prop(f.predicate, s_cls, dtype)
                if dm is None:
                    self.stats["unmapped_facts"] += 1
                    self.store.insert(S.unmapped, doc_id=dx.doc_id, kind="property", label=f.predicate, context=f.quote)
                    continue
                if s_cls is None:
                    inferred.setdefault(sk, onto.properties[dm[0]].domain)
                planned.append((f, sk, None, dm[0], False, dm[1], f.value))
        # 3. resolve entities (typed mentions first, then names typed only through a property signature)
        ent_of: dict[str, str | None] = {}
        used = {k for _, sk, ok, *_ in planned for k in (sk, ok) if k}
        for k in sorted(set(types) | used):
            cls = doc_type(k)
            was_inferred = cls is None and k in inferred
            if cls is None and k in inferred:
                cls = inferred[k]
            if cls is None and k not in used:
                continue
            ent_of[k], created = self._resolve(surface.get(k, k), cls, version)
            if created and was_inferred:
                self.stats["types_inferred"] += 1
        self._inferred_keys = {k for k in inferred if doc_type(k) is None or not types.get(k)}
        rows = []
        for m in dx.mentions:
            eid = ent_of.get(name_key(m.refers_to or m.text)) if (m.pronoun and m.refers_to) else ent_of.get(name_key(m.text))
            if eid and not m.pronoun:
                rows.append(dict(doc_id=dx.doc_id, start=m.start, end=m.end, text=m.text, entity_id=eid,
                                 class_id=self.ents[eid]["class_id"]))
        self.store.insert_many(S.mentions, rows)
        # 4. validate, score, commit or queue
        for f, sk, ok, pid, inv, how, literal in planned:
            s_id, o_id = ent_of.get(sk), (ent_of.get(ok) if ok else None)
            if inv:
                s_id, o_id = o_id, s_id
            if not s_id or (ok and not o_id):
                self.stats["unresolved_facts"] += 1
                continue
            self._assert(dx, f, s_id, pid, o_id, literal, how, run_id, onto,
                         type_inferred=sk in self._inferred_keys or (ok in self._inferred_keys if ok else False))

    def _valid_time(self, dx: DocExtraction, f: RawFact, prop: Any, literal: str | None) -> tuple[str | None, str | None, dict[str, Any]]:
        """Valid interval of a fact, and who read it. A date that is the fact's own value is never its valid time.

        A backend that reads time (the Claude one) is believed both ways: when it gives an interval, and when it says
        the text gives this fact none. The second matters as much as the first, because the rules date a fact by any
        cued date in its sentence ("with us since 2021 and is on Scale"). The rules read the quote when the backend
        does not read time at all (the heuristic one) or when its interval failed the checks. Without either the fact
        holds from the day of the source.

        `PopParams.time_source` changes that: "rules" ignores what the backend read; "both" also asks the rules when
        the backend found no time (more times found, more of them wrong: see docs/15)."""
        day = dx.date or None
        if not self.p.temporal or prop.range == "date":
            return day, None, {}
        src = self.p.time_source
        read = f.time_read if src != "rules" else None
        if read == "read" or (read is None and src != "rules" and (f.valid_from or f.valid_to)):
            self.stats["time_from_backend"] += 1
            info: dict[str, Any] = {"rule": "backend+until" if f.valid_to and f.status == "asserted" else "backend",
                                    **({"phrase": f.time_phrase} if f.time_phrase else {})}
            if f.status != "asserted":
                # a denial starts on the stated day and has no end of its own: "no longer uses X" read as
                # (nothing, day) is the same statement as "does not use X from day"
                return f.valid_from or f.valid_to or day, None, info
            return f.valid_from or (None if f.valid_to else day), f.valid_to, info
        if read == "none" and src != "both":
            self.stats["time_none_by_backend"] += 1
            return day, None, {}
        h = T.resolve(f.quote, day, exclude=tuple(x for x in (literal, f.value, f.object) if x))
        if not h:
            return day, None, {}
        self.stats["time_from_rules"] += 1
        info = {"rule": h.rule, "phrase": h.phrase}
        if f.status != "asserted":
            # "no longer uses X" is a denial that starts on the stated day; it is not a fact that ended
            return (h.valid_to if h.ended else h.valid_from) or h.valid_from or day, None if h.ended else h.valid_to, info
        vf = h.valid_from or (None if h.ended else day)
        if vf and h.valid_to and vf >= h.valid_to:
            vf = None
        return vf, h.valid_to, info

    def _timeline(self, s_id: str, pid: str, self_id: str | None) -> list[dict[str, Any]]:
        return [a for a in self.store.rows(S.assertions, S.assertions.c.subject_id == s_id, S.assertions.c.property_id == pid,
                                           S.assertions.c.status.in_(["committed", "superseded"]))
                if a["assertion_status"] == "asserted" and a["id"] != self_id]

    def _reconcile(self, s_id: str, pid: str, date: str | None, self_id: str | None,
                   valid_to: str | None = None) -> tuple[str, str | None, str | None]:
        """A functional property has one value at any moment of valid time. A new statement takes its place on
        the timeline: it ends the value that held when it starts, and it ends itself where the next known value
        starts, so sources can arrive in any order. Two values with the same start are a conflict for review.
        A value a person locked is never ended by an agent: the new statement waits as a conflict instead."""
        st = self.store
        status, reason = "committed", None
        for a in self._timeline(s_id, pid, self_id):
            af, at = a["valid_from"], a["valid_to"]
            if not date:  # the new statement has no known start: it covers everything before its end
                if valid_to is None or not af or af < valid_to:
                    status, reason = "pending", "conflict"
                    self.stats["conflicts"] += 1
            elif not af:  # the existing value has no known start
                if at is None or at > date:
                    status, reason = "pending", "conflict"
                    self.stats["conflicts"] += 1
            elif af > date:
                if valid_to is None or af < valid_to:
                    valid_to = af  # an older statement arriving late: it held until the next known value began
            elif af == date:
                status, reason = "pending", "conflict"
                self.stats["conflicts"] += 1
            elif at is None or at > date:
                if a["locked"]:
                    status, reason = "pending", "conflict"
                    self.stats["conflicts"] += 1
                else:
                    st.close_valid(S.assertions, a["id"], date, reason="a later statement replaced it", by_id=self_id)
                    self.stats["superseded"] += 1
        if status == "committed" and valid_to is not None and valid_to <= bt.today():
            status = "superseded"
        return status, valid_to, reason

    def _assert(self, dx: DocExtraction, f: RawFact, s_id: str, pid: str, o_id: str | None, literal: str | None,
                how: str, run_id: str | None, onto: Ontology, type_inferred: bool) -> None:
        st, prop = self.store, onto.properties[pid]
        violations: list[str] = []
        value_norm = None
        learned = self.polarity.get((pred_key(f.predicate), pid))
        if learned and learned != f.status:
            f = f.model_copy(update={"status": learned})
            self.stats["status_rule_applied"] += 1
        if prop.kind == "data":
            dtype, value_norm = normalize(literal, prop.range if prop.range != "string" else None)
            if prop.range == "string" and dtype != "string":
                value_norm = normalize(literal, None)[1]
            elif not compatible(prop.range, dtype):
                violations.append(f"datatype: expected {prop.range}, got {dtype}")
            if prop.range == "enum" and prop.enum_values and value_norm not in prop.enum_values:
                violations.append(f"enum: {value_norm!r} not in {prop.enum_values}")
        # A property implies the type of what it connects: an entity typed with an ancestor of the required class
        # is narrowed to it (unless a person fixed its type), so the fact is available instead of held.
        for eid, need in ((s_id, prop.domain), (o_id if prop.kind == "object" else None, prop.range)):
            e = self.ents.get(eid or "")
            if e and not e["locked"] and e["class_id"] != need and onto.is_a(need, e["class_id"]):
                st.update(S.entities, S.entities.c.id == e["id"], class_id=need)
                st.log_abox({"op": "retype_entity", "id": e["id"], "from": e["class_id"], "to": need, "why": "implied by " + prop.label},
                            "agent", "population")
                e["class_id"] = need
                type_inferred = True
                self.stats["retyped"] += 1
        s_cls = self.ents[s_id]["class_id"]
        if not (onto.is_a(s_cls, prop.domain)):
            violations.append(f"domain: {onto.classes[s_cls].label} is not a {onto.classes[prop.domain].label}")
        if prop.kind == "object":
            o_cls = self.ents[o_id]["class_id"]  # type: ignore[index]
            if not onto.is_a(o_cls, prop.range):
                violations.append(f"range: {onto.classes[o_cls].label} is not a {onto.classes[prop.range].label}")
        okey = o_id or value_norm
        if prop.kind == "data" and prop.range == "date" and self.p.temporal and literal:
            # "on Scale since 12 April 2026": the date says when another fact held, it is not this property's value
            # ("expires on ..." for an expiry date is the value: the property's own word, by its stem, is in the sentence)
            h = T.resolve(f.quote, dx.date or None)
            words = {w for lab in [prop.label, *prop.aliases] for w in norm_label(lab).split() if len(w) > 3 and w != "date"}
            if h and h.rule.split("+")[0] in ("since", "until", "from_to") and not any(w[:4] in f.quote.lower() for w in words) and (
                    literal.lower() in h.phrase.lower() or any(x and x in (h.valid_from, h.valid_to) for x in (value_norm,))):
                self.stats["time_qualifier_not_value"] += 1
                return
        if (s_id, pid, okey) in self.blocked:
            self.stats["rule_blocked"] += 1
            return
        ev = evidence_of(dx, f)
        valid_from, valid_to, tinfo = self._valid_time(dx, f, prop, literal)
        functional = f.status == "asserted" and prop.cardinality == "one"
        same = [a for a in st.rows(S.assertions, S.assertions.c.subject_id == s_id, S.assertions.c.property_id == pid)
                if (a["object_id"] or a["value_norm"]) == okey and a["assertion_status"] == f.status
                and a["status"] not in ("retracted", "merged")
                # the same value coming back after it ended is a new period, not more support for the old one
                and not (functional and valid_from and a["valid_to"] and a["valid_to"] <= valid_from and a["status"] == "superseded"
                         and any(o["valid_from"] and a["valid_to"] <= o["valid_from"] <= valid_from
                                 for o in self._timeline(s_id, pid, a["id"])))]
        same.sort(key=lambda a: (a["status"] == "rejected", a["valid_to"] is not None, a["created_at"]))
        if same:
            a = same[0]
            if a["status"] == "rejected":
                self.stats["rule_blocked"] += 1
                return
            if not any(e["doc_id"] == ev["doc_id"] and e["start"] == ev["start"] for e in st.evidence_for(a["id"])):
                st.add_evidence("assertion", a["id"], ev)
                feats = {**(a["features"] or {}), "support": (a["features"] or {}).get("support", 1) + 1}
                conf = self.cal.score(feats)
                upd: dict[str, Any] = {"features": feats, "confidence": conf}
                vf = a["valid_from"]
                if valid_from and not vf and not a["locked"] and a["valid_to"] and valid_from < a["valid_to"]:
                    upd["valid_from"] = vf = valid_from  # we only knew when it ended; now we know a day it already held
                elif valid_from and vf and valid_from < vf and not a["locked"]:
                    upd["valid_from"] = vf = valid_from  # it already held on an earlier day than we knew
                    if functional and a["status"] in ("committed", "superseded"):
                        for o in self._timeline(s_id, pid, a["id"]):
                            if o["valid_from"] and o["valid_from"] < vf and (o["valid_to"] is None or o["valid_to"] > vf) and not o["locked"]:
                                st.close_valid(S.assertions, o["id"], vf, reason="the next value started earlier than known", by_id=a["id"])
                if valid_to and not a["locked"] and (a["valid_to"] is None or valid_to < a["valid_to"]) and (not vf or valid_to > vf) \
                        and tinfo.get("rule"):
                    upd["valid_to"] = valid_to  # the wording gives an end we did not have
                    if a["status"] == "committed" and valid_to <= bt.today():
                        upd["status"] = "superseded"
                if a["status"] == "committed" and feats.get("flagged") and conf >= self.p.commit_threshold:
                    feats["flagged"] = False  # more evidence arrived: no longer worth a reviewer's time
                    st.update(S.review_items, (S.review_items.c.target_id == a["id"]) & (S.review_items.c.status == "open") &
                              (S.review_items.c.kind == "assertion"), status="superseded")
                    self.stats["flagged"] -= 1
                if (a["status"] == "pending" and not a["locked"] and conf >= self.p.commit_threshold
                        and not feats.get("violations")):
                    new_status, valid_to = "committed", None
                    if f.status == "asserted" and prop.cardinality == "one":
                        new_status, valid_to, _ = self._reconcile(s_id, pid, vf, a["id"], upd.get("valid_to", a["valid_to"]))
                    else:
                        valid_to = upd.get("valid_to", a["valid_to"])
                    if new_status != "pending":
                        upd.update(status=new_status, valid_to=valid_to)
                        st.update(S.review_items, (S.review_items.c.target_id == a["id"]) & (S.review_items.c.status == "open"),
                                  status="superseded")
                        self.stats["committed"] += 1
                        self.stats["queued"] -= 1
                st.update(S.assertions, S.assertions.c.id == a["id"], **upd)
            self.stats["support_added"] += 1
            return
        verified, vconf = self.backend.verify(f, f.quote)
        feats = {"backend_conf": f.confidence, "verified": bool(verified),
                 "verify_conf": round(float(vconf), 3) if getattr(self.backend, "independent_verifier", False) else 0.0, "support": 1, "mapped_by": how,
                 "pronoun": f.confidence < 0.75, "type_inferred": type_inferred, "table": f.quote.startswith("|"),
                 "predicate": pred_key(f.predicate),
                 "violations": violations, **({"temporal": tinfo} if tinfo else {})}
        conf = self.cal.score(feats)
        # Non-blocking: every fact that fits the schema is available at once. A low score only flags it for a look.
        low = conf < self.p.commit_threshold
        feats["flagged"] = bool(low and not violations and not self.p.hold_low_confidence)
        status = "pending" if (violations or (low and self.p.hold_low_confidence)) else "committed"
        reason = None
        if status == "committed" and functional:
            status, valid_to, reason = self._reconcile(s_id, pid, valid_from, None, valid_to)
        elif status == "committed" and valid_to is not None and valid_to <= bt.today():
            status = "superseded"  # the wording itself says it has ended
        if status == "committed" and f.status == "asserted" and not functional and valid_from and valid_to is None:
            # the denial may have been read before the statement it ends
            later = [a["valid_from"] for a in st.rows(S.assertions, S.assertions.c.subject_id == s_id, S.assertions.c.property_id == pid,
                                                      S.assertions.c.status == "committed")
                     if (a["object_id"] or a["value_norm"]) == okey and a["assertion_status"] == "negated" and (a["valid_from"] or "") > valid_from]
            if later:
                valid_to = min(later)
                status = "superseded" if valid_to <= bt.today() else status
        if status == "committed" and f.status == "negated" and valid_from:
            # a denial ends the matching statement on the day it starts (never one a person locked)
            for a in st.rows(S.assertions, S.assertions.c.subject_id == s_id, S.assertions.c.property_id == pid,
                             S.assertions.c.status == "committed"):
                if (a["object_id"] or a["value_norm"]) == okey and a["assertion_status"] == "asserted" and not a["locked"] \
                        and (a["valid_from"] or "") < valid_from and (a["valid_to"] is None or a["valid_to"] > valid_from):
                    st.close_valid(S.assertions, a["id"], valid_from, reason="later denied")
                    self.stats["superseded"] += 1
        aid = st.insert(S.assertions, subject_id=s_id, property_id=pid, object_id=o_id, value=literal,
                        value_norm=value_norm, assertion_status=f.status, confidence=conf, status=status,
                        speaker=f.speaker, valid_from=valid_from, valid_to=valid_to, ontology_version=onto.version_str,
                        origin="agent", locked=False, features=feats, run_id=run_id)
        st.add_evidence("assertion", aid, ev)
        st.log_abox({"op": "assert", "id": aid, "s": s_id, "p": pid, "o": okey, "status": status}, "agent", "population")
        if status == "pending":
            kind = "violation" if violations else (reason or "assertion")
            impact = 1 + len(st.rows(S.assertions, S.assertions.c.subject_id == s_id, limit=20)) / 20
            st.insert(S.review_items, kind=kind, target_id=aid, status="open", confidence=conf,
                      priority=round((1 - abs(conf - 0.5)) * impact, 3),
                      payload={"violations": violations, "quote": f.quote, "doc_id": dx.doc_id})
            self.stats["queued"] += 1
            self.stats["violations_queued"] += 1 if violations else 0
        elif status == "committed" and feats["flagged"]:
            self.stats["committed"] += 1
            self.stats["flagged"] += 1
            st.insert(S.review_items, kind="assertion", target_id=aid, status="open", confidence=conf,
                      priority=round(1 - abs(conf - 0.5), 3), payload={"quote": f.quote, "doc_id": dx.doc_id, "available": True})
        elif status == "committed":
            self.stats["committed"] += 1
            if int(hashlib.sha256(aid.encode()).hexdigest(), 16) % 10_000 < (self.p.audit_rate if self.cal.w is not None else self.p.audit_rate_cold) * 10_000:
                st.insert(S.review_items, kind="audit", target_id=aid, status="open", confidence=conf, priority=0.2,
                          payload={"quote": f.quote, "doc_id": dx.doc_id})


def _edit1(a: str, b: str) -> bool:
    """True when two strings are within one edit."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    return a[i:] == b[i + 1:] or (len(a) == len(b) and a[i + 1:] == b[i + 1:])
