"""Mappings from the learned ontology to standard vocabularies: suggested by the matcher, decided by people.

One row of `alignments` is one candidate: (learned element, standard term) with a relation, a confidence and
the evidence behind it. For each element and vocabulary (a *slot*) the rows are ranked; a person can accept one,
reject any, pick a different term by hand, or declare that the vocabulary has no equivalent. Nothing a person
decided is touched when the matcher runs again. Rows are written through the store, so every suggestion and
every decision has both time axes like everything else.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

import sqlalchemy as sa

from .. import store as S
from ..ontology import Ontology
from . import vocab as V
from .matcher import RELATIONS, SUGGEST_AT, Matcher, get_index

alignments = sa.Table(
    "alignments", S.md, sa.Column("id", sa.String(40), primary_key=True), sa.Column("element_id", sa.String(40), index=True),
    sa.Column("element_kind", sa.String(12)), sa.Column("vocab", sa.String(40)), sa.Column("term", sa.String(200)),
    sa.Column("relation", sa.String(20)), sa.Column("confidence", sa.Float), sa.Column("signals", sa.JSON),
    sa.Column("status", sa.String(12), index=True),  # suggested | accepted | rejected | no_match
    sa.Column("origin", sa.String(10)), sa.Column("decided_by", sa.String(200)), sa.Column("decided_at", sa.String(40)),
    sa.Column("note", sa.Text), sa.Column("created_at", sa.String(40)), extend_existing=True)
NO_TERM = "-"  # the term of a no_match row: a person said this vocabulary has nothing for the element
RELATION_HELP = {"exactMatch": "the same thing", "closeMatch": "nearly the same thing", "broadMatch": "ours is a narrower kind of it",
                 "narrowMatch": "ours is a broader kind of it", "relatedMatch": "related, not the same"}


class Aligner:
    def __init__(self, store: S.Store):
        self.st = store
        alignments.create(store.raw_engine, checkfirst=True)

    # ---- matching -------------------------------------------------------------------
    def refresh(self, by: str = "aligner", embedder: str | None = None) -> dict[str, Any]:
        """Run the matcher over the current ontology and replace the undecided suggestions with its output."""
        st, o = self.st, self.st.ontology()
        ix = get_index(embedder)
        res = Matcher(o, ix).run()
        decided: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
        for r in st.rows(alignments, alignments.c.status != "suggested"):
            decided[(r["element_id"], r["vocab"])][r["term"]] = r
        n = 0
        with st.acting("agent", by, "alignment: suggestions refreshed", atomic=True):
            st.delete(alignments, alignments.c.status == "suggested")
            for eid, by_vocab in res.items():
                kind = "class" if eid in o.classes else "property"
                for vid, cands in by_vocab.items():
                    for c in cands:
                        if c.confidence < 0.08 or c.term.id in decided[(eid, vid)]:
                            continue
                        st.insert(alignments, element_id=eid, element_kind=kind, vocab=vid, term=c.term.id, relation=c.relation,
                                  confidence=round(c.confidence, 4), signals={**{k: round(v, 3) for k, v in c.signals.items()}, "why": c.why},
                                  status="suggested", origin="agent")
                        n += 1
        state = {"at": S.now(), "ontology_version": o.version_str, "embedder": ix.embedder.name, "suggestions": n,
                 "elements": sorted(res), "vocabularies": {v.id: v.version for v in ix.vocabs.values()}}
        st.kv_set("align.state", state)
        return {k: v for k, v in state.items() if k != "elements"}

    def state(self) -> dict[str, Any] | None:
        return self.st.kv_get("align.state")

    # ---- reads ----------------------------------------------------------------------
    @staticmethod
    def _term(row: dict[str, Any]) -> dict[str, Any] | None:
        t = V.find(row["term"])
        if t is None:
            return None
        sig = dict(row["signals"] or {})
        return {"row": row["id"], "term": t.id, "iri": t.iri, "label": t.label, "comment": t.comment, "vocab": t.vocab,
                "relation": row["relation"], "confidence": row["confidence"], "status": row["status"], "origin": row["origin"],
                "why": sig.pop("why", []), "signals": sig, "decided_by": row["decided_by"], "decided_at": row["decided_at"], "note": row["note"]}

    def _slots(self, o: Ontology) -> dict[str, dict[str, dict[str, Any]]]:
        by: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
        for r in self.st.rows(alignments):
            by[r["element_id"]][r["vocab"]].append(r)
        out: dict[str, dict[str, dict[str, Any]]] = {}
        vocabs = list(V.registry())
        for el in [*o.active_classes(), *o.active_properties()]:
            out[el.id] = {}
            for vid in vocabs:
                rows = by[el.id][vid]
                acc = next((r for r in rows if r["status"] == "accepted"), None)
                none = next((r for r in rows if r["status"] == "no_match"), None)
                sugg = sorted((r for r in rows if r["status"] == "suggested"), key=lambda r: -r["confidence"])
                cands = [t for t in map(self._term, sugg) if t]
                top = cands[0] if cands else None
                state = ("accepted" if acc else "no_match" if none else "suggested" if top and top["confidence"] >= SUGGEST_AT
                         else "weak" if top else "none")
                out[el.id][vid] = {"state": state, "accepted": self._term(acc) if acc else None,
                                   "no_match": {"by": none["decided_by"], "at": none["decided_at"]} if none else None,
                                   "suggestion": top if state in ("suggested", "weak") else None,
                                   "alternatives": cands[1:] if state in ("suggested", "weak") else cands,
                                   "rejected": [t for t in map(self._term, (r for r in rows if r["status"] == "rejected")) if t]}
        return out

    def view(self) -> dict[str, Any]:
        st = self.st
        o, tags, state = st.ontology(), st.tags(), self.state() or {}
        slots, known = self._slots(o), set(state.get("elements", []))
        elements = []
        for el in [*o.active_classes(), *o.active_properties()]:
            is_class = el.id in o.classes
            d = {"id": el.id, "kind": "class" if is_class else "property", "label": el.label,
                 "definition": "" if (el.definition or "").lower().startswith("relates things as in") else el.definition,
                 "aliases": [a for a in el.aliases if not a.startswith("~")], "locked": el.locked,
                 "review": st.tag_of({"id": el.id, "origin": el.origin, "status": el.status}, tags),
                 "slots": slots[el.id], "unmatched": el.id not in known}
            if is_class:
                d["parent"] = {"id": el.parent, "label": o.classes[el.parent].label} if el.parent in o.classes else None
                d["depth"] = o.depth(el.id)
            else:
                d["domain"] = {"id": el.domain, "label": o.classes[el.domain].label} if el.domain in o.classes else None
                d["range"] = ({"id": el.range, "label": o.classes[el.range].label} if el.kind == "object" and el.range in o.classes
                              else {"id": None, "label": el.range})
                d["pkind"] = el.kind
            elements.append(d)
        counts: dict[str, dict[str, int]] = {}
        for vid in V.registry():
            c = defaultdict(int)
            for e in elements:
                c[e["slots"][vid]["state"]] += 1
            counts[vid] = dict(c)
        return {"vocabularies": [v.meta() for v in V.registry().values()], "elements": elements, "counts": counts,
                "state": {k: v for k, v in state.items() if k != "elements"} or None,
                "stale": sum(1 for e in elements if e["unmatched"]), "suggest_at": SUGGEST_AT,
                "relations": [{"id": r, "help": RELATION_HELP[r]} for r in RELATIONS]}

    def mappings(self, statuses: tuple[str, ...] = ("accepted",)) -> list[dict[str, Any]]:
        """Rows for export: one per mapped (element, term), best first within a slot. With `suggested` only the
        candidate the matcher puts forward for a slot nobody decided is included."""
        o = self.st.ontology()
        out = []
        for eid, by in self._slots(o).items():
            for slot in by.values():
                pick = slot["accepted"] if slot["accepted"] and "accepted" in statuses else None
                if pick is None and "suggested" in statuses and slot["state"] == "suggested":
                    pick = slot["suggestion"]
                if pick:
                    out.append({"element_id": eid, "element_kind": "class" if eid in o.classes else "property", **pick})
        return out

    # ---- decisions ------------------------------------------------------------------
    def decide(self, element_id: str, vocab: str, action: str, term: str = "", relation: str = "", by: str = "reviewer",
               note: str = "") -> dict[str, Any]:
        """accept | reject | no_match | reset. accept and reject name a term; no_match is about the slot; reset takes back
        the decision on the slot, or on one term when a term is given."""
        st, o = self.st, self.st.ontology()
        el = o.get(element_id)
        if el is None or el.status != "accepted":
            raise KeyError(element_id)
        if vocab not in V.registry():
            raise ValueError(f"unknown vocabulary {vocab!r}")
        kind = "class" if element_id in o.classes else "property"
        if relation and relation not in RELATIONS:
            raise ValueError(f"relation must be one of {', '.join(RELATIONS)}")
        slot = alignments.c.element_id == element_id, alignments.c.vocab == vocab
        rows = {r["term"]: r for r in st.rows(alignments, *slot)}
        stamp = {"decided_by": by, "decided_at": S.now()}
        with st.acting("human", by, f"alignment: {action}", atomic=True):
            if action == "reset":
                if term:  # take back the decision on one term (a rejection, usually)
                    row = rows.get(term)
                    if row is None:
                        raise KeyError(term)
                    if row["origin"] == "human":
                        st.delete(alignments, alignments.c.id == row["id"])
                    else:
                        st.update(alignments, alignments.c.id == row["id"], status="suggested", decided_by=None, decided_at=None)
                    return {"state": "reset", "term": term}
                # take back the decision on the slot: the accepted mapping or the "no equivalent". Rejections stay.
                st.delete(alignments, sa.and_(*slot, alignments.c.status == "no_match"))
                st.delete(alignments, sa.and_(*slot, alignments.c.origin == "human", alignments.c.status == "accepted"))
                st.update(alignments, sa.and_(*slot, alignments.c.status == "accepted"), status="suggested", decided_by=None, decided_at=None)
                return {"state": "reset"}
            if action == "no_match":
                st.update(alignments, sa.and_(*slot, alignments.c.status == "accepted"), status="suggested", decided_by=None, decided_at=None)
                if NO_TERM not in rows:
                    st.insert(alignments, element_id=element_id, element_kind=kind, vocab=vocab, term=NO_TERM, relation="", confidence=1.0,
                              signals={}, status="no_match", origin="human", note=note, **stamp)
                return {"state": "no_match"}
            t = V.find(term)
            if t is None or t.vocab != vocab:
                raise ValueError(f"{term!r} is not a term of {vocab}")
            if t.kind != kind:
                raise ValueError(f"{t.id} is a {t.kind}; {el.label} is a {kind}")
            row = rows.get(term)
            if action == "reject":
                if row is None:
                    st.insert(alignments, element_id=element_id, element_kind=kind, vocab=vocab, term=term, relation=relation or "closeMatch",
                              confidence=0.0, signals={}, status="rejected", origin="human", note=note, **stamp)
                else:
                    st.update(alignments, alignments.c.id == row["id"], status="rejected", note=note or row["note"], **stamp)
                return {"state": "rejected", "term": term}
            if action != "accept":
                raise ValueError("action must be accept, reject, no_match or reset")
            st.delete(alignments, sa.and_(*slot, alignments.c.status == "no_match"))
            st.update(alignments, sa.and_(*slot, alignments.c.status == "accepted", alignments.c.term != term), status="suggested",
                      decided_by=None, decided_at=None)
            if row is None:
                st.insert(alignments, element_id=element_id, element_kind=kind, vocab=vocab, term=term, relation=relation or "closeMatch",
                          confidence=1.0, signals={"why": ["chosen by a person"]}, status="accepted", origin="human", note=note, **stamp)
            else:
                st.update(alignments, alignments.c.id == row["id"], status="accepted", relation=relation or row["relation"],
                          note=note or row["note"], **stamp)
        return {"state": "accepted", "term": term, "relation": relation or (row or {}).get("relation") or "closeMatch"}

    def bulk_accept(self, min_confidence: float = 0.9, vocab: str = "", kind: str = "", by: str = "reviewer") -> dict[str, Any]:
        """Accept the suggestion of every undecided slot whose confidence is at least `min_confidence`."""
        o, done = self.st.ontology(), []
        for eid, by_vocab in self._slots(o).items():
            if kind and (kind == "class") != (eid in o.classes):
                continue
            for vid, slot in by_vocab.items():
                s = slot["suggestion"]
                if slot["state"] == "suggested" and s["confidence"] >= min_confidence and (not vocab or vid == vocab):
                    self.decide(eid, vid, "accept", s["term"], by=by)
                    done.append({"element": eid, "term": s["term"]})
        return {"accepted": len(done), "items": done}

    # ---- vocabulary lookups ---------------------------------------------------------
    @staticmethod
    def term(term_id: str) -> dict[str, Any]:
        t = V.find(term_id)
        if t is None:
            raise KeyError(term_id)
        voc = V.registry()[t.vocab]
        lab = lambda i: {"id": i, "label": voc.terms[i].label if i in voc.terms else i.split(":", 1)[-1]}  # noqa: E731
        d = {**t.brief(), "path": [lab(i) for i in voc.path(t.id)], "parents": [lab(i) for i in t.parents], "vocab_name": voc.name}
        if t.kind == "class":
            family = {t.id, *voc.ancestors(t.id, 40)}
            own = sorted((p for p in voc.terms.values() if p.kind == "property" and t.id in p.domains), key=lambda p: p.label)
            inherited = sum(1 for p in voc.terms.values() if p.kind == "property" and family & set(p.domains)) - len(own)
            d["properties"] = [{"id": p.id, "label": p.label} for p in own[:14]]
            d["more_properties"] = max(0, len(own) - 14)
            d["inherited_properties"] = inherited
            d["children"] = sum(1 for c in voc.terms.values() if c.kind == "class" and t.id in c.parents)
        else:
            d["domains"] = [lab(i) for i in t.domains[:8]]
            d["ranges"] = [lab(i) for i in t.ranges[:8]]
        return d
