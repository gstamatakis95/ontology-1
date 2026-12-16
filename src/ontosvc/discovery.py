"""Schema discovery loop (TBox): extract, define, canonicalize, induce hierarchy and constraints, propose.

The output is never written to the ontology. It is one proposed change set (a diff against the
accepted version) whose ops carry support, confidence and evidence, and which a human reviews.

Canonicalisation combines three signals, in the EDC spirit of "define, then match":
  lexical      normalised labels, aliases, head nouns, optional embedding neighbours confirmed by the backend
  definitional glossary definitions, "X is a kind of Y" and "also called" statements found in sources
  extensional  which instances carry a type word, and which (subject, object) pairs a predicate connects.
               Containment marks a synonym, a type word that spans several otherwise disjoint types is
               their parent, and predicates that connect the same pairs (or the reversed pairs) are merged.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from . import store as S
from .backends.base import ConceptCard, RawFact, StepBackend
from .backends.heuristic import pred_key
from .extraction import DocExtraction, evidence_of, extract_document, name_key, prefetch, schema_view
from .ontology import Ontology, OpError, apply_op
from .store import Store
from .text import HashEmbedder, cosine, new_id, norm_label
from .values import normalize


@dataclass
class Params:
    min_instances: int = 2
    min_docs: int = 2
    min_pairs: int = 3
    syn_containment: float = 0.8
    cover_share: float = 0.8
    pair_overlap: float = 0.5
    functional_share: float = 0.95
    max_passes: int = 3
    embed_neighbours: float = 0.7
    auto_apply: bool = True  # apply valid schema changes at once; review corrects them afterwards (False: hold for review)
    views: int = 0  # independent readings merged by majority vote (consensus.py); 0 = the backend's default (1 unless it samples)


@dataclass
class TypeObs:
    labels: Counter = field(default_factory=Counter)
    inst: set[str] = field(default_factory=set)
    docs: set[str] = field(default_factory=set)
    ev: list[dict[str, Any]] = field(default_factory=list)
    definition: str = ""


@dataclass
class PredObs:
    labels: Counter = field(default_factory=Counter)
    pairs: dict[tuple[str, str], set[str]] = field(default_factory=lambda: defaultdict(set))  # asserted only
    any_pairs: set[tuple[str, str]] = field(default_factory=set)
    by_sd: dict[tuple[str, str], set[str]] = field(default_factory=lambda: defaultdict(set))
    docs: set[str] = field(default_factory=set)
    ev: list[dict[str, Any]] = field(default_factory=list)
    dtypes: Counter = field(default_factory=Counter)


class Groups:
    """Union-find with an orientation bit per member, so inverse predicates can be merged."""

    def __init__(self) -> None:
        self.root: dict[str, str] = {}
        self.members: dict[str, dict[str, bool]] = {}

    def add(self, k: str) -> None:
        if k not in self.root:
            self.root[k] = k
            self.members[k] = {k: False}

    def same(self, a: str, b: str) -> bool:
        return self.root[a] == self.root[b]

    def union(self, a: str, b: str, flip: bool = False) -> None:
        ra, rb = self.root[a], self.root[b]
        if ra == rb:
            return
        rel = self.members[ra][a] ^ self.members[rb][b] ^ flip
        for m, f in self.members.pop(rb).items():
            self.members[ra][m] = f ^ rel
            self.root[m] = ra


# "X is a Y" says what kind of thing X is. It is evidence for a class, never a property of its own.
TYPE_STATEMENTS = {"a", "an", "kind of", "typ of", "a kind of", "a typ of", "instanc of", "an instanc of", "exampl of", "an exampl of"}


def canonical_wording(forms: Counter) -> str:
    """The label of a predicate, chosen from its surface forms by a rule that does not depend on sampling noise:
    among the forms used at least half as often as the most frequent one, the shortest, then the first in
    alphabetical order ("is evaluating", "evaluating" and "evaluates" give "evaluates" every time)."""
    top = max(forms.values())
    return sorted((f for f, n in forms.items() if 2 * n >= top), key=lambda f: (len(f.split()), len(f), f))[0]


def gather(store: Store, backend: StepBackend, doc_ids: list[str], onto: Ontology, params: Params) -> list[DocExtraction]:
    """Run open, schema-aware extraction. Backends that learn type words from the corpus get extra passes."""
    lexicon: list[str] = []
    passes = params.max_passes if getattr(backend, "needs_lexicon_passes", False) else 1
    dxs: list[DocExtraction] = []
    for _ in range(passes):
        view = schema_view(onto, store, closed=False, lexicon=lexicon)
        prefetch(store, backend, doc_ids, view)
        dxs = [extract_document(store, backend, d, view) for d in doc_ids]
        inst: dict[str, set[str]] = defaultdict(set)
        for dx in dxs:
            for m in dx.mentions:
                if m.type_label and not m.pronoun:
                    inst[norm_label(m.type_label)].add(name_key(m.text))
            for h in dx.hints:
                if h.kind == "definition":
                    inst[norm_label(h.a)].update({"#def1", "#def2"})
        new = sorted(k for k, v in inst.items() if len(v) >= 2)
        if new == lexicon:
            break
        lexicon = new
    return dxs


class Discovery:
    def __init__(self, store: Store, backend: StepBackend, params: Params | None = None, embedder: Any = None):
        self.store, self.backend, self.p = store, backend, params or Params()
        self.embedder = embedder or HashEmbedder()

    # ---- vocabulary consolidation ------------------------------------------------------
    def _canonicalize(self, dxs: list[DocExtraction], samples: list[int] | None = None) -> None:
        """Ask the backend, in two global passes, which type words and which predicate wordings mean the same
        thing. Pairwise checks only see candidates that already share instances; this sees the whole vocabulary.
        The answer adds merge edges, parent hints and literal-valued type words; evidence thresholds still apply."""
        self.type_canon: dict[str, str] = {}
        self.type_parent: dict[str, str] = {}
        self.literal_types: set[str] = set()
        self.dropped_types: set[str] = set()
        self.pred_canon: dict[str, tuple[str, bool]] = {}
        self.sig_keys = hasattr(self.backend, "canonicalize_types") and hasattr(self.backend, "canonicalize_predicates")
        if not self.sig_keys:
            return
        tinst: dict[str, set[str]] = defaultdict(set)
        tlab: dict[str, Counter] = defaultdict(Counter)
        tex: dict[str, Counter] = defaultdict(Counter)

        def see(label: str | None, name: str | None) -> None:
            k = norm_label(label or "")
            if k and name:
                tinst[k].add(name_key(name))
                tlab[k][(label or "").lower()] += 1
                tex[k][name] += 1

        for dx in dxs:
            for m in dx.mentions:
                if not m.pronoun:
                    see(m.type_label, m.text)
            for f in dx.facts:
                see(f.subject_type, f.subject)
                if f.object:
                    see(f.object_type, f.object)
        types = [{"label": sorted(tlab[k].items(), key=lambda kv: (-kv[1], kv[0]))[0][0], "key": k, "n": len(v),
                  "examples": [x for x, _ in sorted(tex[k].items(), key=lambda kv: (-kv[1], kv[0]))[:4]]}
                 for k, v in sorted(tinst.items())]
        # one reading of several asks each pass once, with its own sample: the vote is then taken across readings
        idx = samples if samples is not None else list(range(max(1, int(getattr(self.backend, "consensus_samples", 1)))))
        k_samples = len(idx)
        need = k_samples // 2 + 1
        if types:
            by_label = {t["label"]: t["key"] for t in types}
            votes_kind: dict[str, Counter] = defaultdict(Counter)
            votes_parent: dict[str, Counter] = defaultdict(Counter)
            votes_head: Counter = Counter()
            co: Counter = Counter()
            for res in self._samples(lambda i: self.backend.canonicalize_types(types, i), idx):
                groups: dict[str, list[str]] = defaultdict(list)
                for lab, (canon, kind, parent) in res.items():
                    k, ck, pk = by_label[lab], norm_label(canon), norm_label(parent)
                    votes_kind[k][kind] += 1
                    if kind == "class":
                        groups[ck if ck in tinst else k].append(k)
                        votes_head[ck if ck in tinst else k] += 1
                        if pk and pk in tinst:
                            votes_parent[k][pk] += 1
                for ms in groups.values():
                    for x in ms:
                        for y in ms:
                            if x < y:
                                co[(x, y)] += 1
            kind_of = {k: v.most_common(1)[0][0] for k, v in votes_kind.items() if v.most_common(1)[0][1] >= need}
            self.dropped_types = {k for k, v in kind_of.items() if v == "drop"}
            self.literal_types = {k for k, v in kind_of.items() if v == "value"}
            tg = Groups()
            for k in sorted(tinst):
                tg.add(k)
            for (x, y), n in sorted(co.items()):
                if n >= need and kind_of.get(x) == "class" and kind_of.get(y) == "class":
                    tg.union(x, y)
            head_of: dict[str, str] = {}
            for root, members in tg.members.items():
                head = sorted(members, key=lambda m: (-votes_head[m], -len(tinst[m]), m))[0]
                for m in members:
                    head_of[m] = head
                    if m != head:
                        self.type_canon[m] = head
            for k, v in votes_parent.items():
                par, n = v.most_common(1)[0]
                if n >= need and kind_of.get(k) == "class" and head_of.get(par, par) != head_of.get(k, k):
                    self.type_parent[k] = par
        preds: dict[str, dict[str, Any]] = {}
        for dx in dxs:
            for f in dx.facts:
                k = self._pkey(f)
                if not k:
                    continue
                st, ot = k.split("#")[1].split(">")
                d = preds.setdefault(k, {"key": k, "labels": Counter(), "n": 0, "example": f.quote, "subject_type": st, "object_type": ot})
                d["labels"][f.predicate.lower()] += 1
                d["n"] += 1
                d["example"] = min(d["example"], f.quote, key=lambda q: (len(q), q))  # the same example in any document order
        plist = [{**d, "label": sorted(d["labels"].items(), key=lambda kv: (-kv[1], kv[0]))[0][0]} for _, d in sorted(preds.items())]
        self.pred_single: dict[str, bool] = {}
        if plist:
            pco: dict[tuple[str, str], Counter] = defaultdict(Counter)
            single: dict[str, Counter] = defaultdict(Counter)
            for res in self._samples(lambda i: self.backend.canonicalize_predicates(plist, i), idx):
                pgroups: dict[str, list[tuple[str, bool]]] = defaultdict(list)
                for k, (canon, inv, one) in res.items():
                    pgroups[canon].append((k, inv))
                    single[k][one] += 1
                for ms in pgroups.values():
                    for x, fx in ms:
                        for y, fy in ms:
                            if x < y:
                                pco[(x, y)][fx ^ fy] += 1
            pg = Groups()
            for k in sorted(preds):
                pg.add(k)
            for (x, y), v in sorted(pco.items()):
                flip, n = v.most_common(1)[0]
                if sum(v.values()) >= need and n >= need:
                    pg.union(x, y, flip)
            for root, members in pg.members.items():
                for m, fl in members.items():
                    self.pred_canon[m] = (root, fl)
            self.pred_single = {k: v[True] >= need for k, v in single.items()}

    @staticmethod
    def _samples(fn: Any, idx: list[int]) -> list[Any]:
        """The independent answers of one consolidation pass, asked at the same time, returned in order."""
        if len(idx) <= 1:
            return [fn(idx[0])]
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(len(idx)) as pool:
            return list(pool.map(fn, idx))

    def _sig_type(self, label: str | None) -> str:
        k = norm_label(label or "")
        if not k or k in self.dropped_types:
            return "?"
        if k in self.literal_types:
            return "value"
        return self.type_canon.get(k, k)

    def _pkey(self, f: Any) -> str:
        """Observation key of a fact's predicate. With a consolidating backend the key carries the type signature,
        so one wording used for two different relations is not forced into one property."""
        key = pred_key(f.predicate)
        if not key or key in TYPE_STATEMENTS:
            return ""
        if f.quote.startswith("|") and f.subject_type:
            key += "@" + norm_label(f.subject_type)  # a column header only has meaning within its table
        if getattr(self, "sig_keys", False):
            ot = self._sig_type(f.object_type) if f.object is not None else (f.datatype or "value")
            key += f"#{self._sig_type(f.subject_type)}>{ot}"
        return key

    # ---- observations ---------------------------------------------------------------
    def _observe(self, dxs: list[DocExtraction]) -> None:
        self.types: dict[str, TypeObs] = defaultdict(TypeObs)
        self.surface: dict[str, Counter] = defaultdict(Counter)
        self.ent_type: dict[str, Counter] = defaultdict(Counter)
        self.rels: dict[str, PredObs] = defaultdict(PredObs)
        self.atts: dict[str, PredObs] = defaultdict(PredObs)
        self.hints: list[tuple[str, str, str, dict[str, Any]]] = []
        subjects: set[str] = set()
        for dx in dxs:
            for m in dx.mentions:
                if m.pronoun:
                    continue
                ek = name_key(m.text)
                self.surface[ek][m.text] += 1
                if m.type_label:
                    self._type_ev(m.type_label, ek, dx, m.start, m.end, m.text)
            for f in dx.facts:
                subjects.add(name_key(f.subject))
                self.surface[name_key(f.subject)][f.subject] += 0
                for name, tl in ((f.subject, f.subject_type), (f.object, f.object_type)):
                    if name and tl and name_key(name) not in self.ent_type:
                        self._type_ev(tl, name_key(name), dx, f.start, f.end, f.quote)
            for h in dx.hints:
                ev = {"doc_id": dx.doc_id, "start": h.start, "end": h.end, "quote": h.quote}
                if h.kind == "definition":
                    t = self.types[norm_label(h.a)]
                    t.labels[h.a.lower()] += 3
                    t.definition = t.definition or h.b
                    t.docs.add(dx.doc_id)
                    t.ev.append(ev)
                else:
                    self.hints.append((h.kind, norm_label(h.a), norm_label(h.b), {**ev, "b_label": h.b.lower()}))
        typed = set(self.ent_type)
        for dx in dxs:
            for f in dx.facts:
                sk = name_key(f.subject)
                ev = evidence_of(dx, f)
                is_rel = f.object is not None
                ok = name_key(f.object) if f.object else None
                if is_rel and ok not in typed and ok not in subjects:
                    is_rel = False  # the "entity" is never typed or described: treat it as a literal value
                elif not is_rel and f.datatype is None and name_key(f.value or "") in typed:
                    is_rel, ok = True, name_key(f.value or "")
                key = self._pkey(f)
                if not key:
                    continue
                if is_rel:
                    o = self.rels[key]
                    o.any_pairs.add((sk, ok))  # type: ignore[arg-type]
                    if f.status == "asserted":
                        o.pairs[(sk, ok)].add(dx.doc_id)  # type: ignore[index]
                        o.by_sd[(sk, dx.doc_id)].add(ok)  # type: ignore[arg-type]
                else:
                    o = self.atts[key]
                    dtype, norm = normalize(f.object if f.object is not None else f.value, f.datatype)
                    o.dtypes[dtype] += 1
                    o.any_pairs.add((sk, norm))
                    if f.status == "asserted":
                        o.pairs[(sk, norm)].add(dx.doc_id)
                        o.by_sd[(sk, dx.doc_id)].add(norm)
                o.labels[f.predicate.lower()] += 1 if f.status == "asserted" else 0
                o.labels.setdefault(f.predicate.lower(), 0)
                o.docs.add(dx.doc_id)
                if f.status == "asserted":
                    o.ev.append(ev)
        for o in [*self.rels.values(), *self.atts.values(), *self.types.values()]:
            o.ev = sorted(o.ev, key=lambda e: (len(e["quote"]), e["quote"], e["start"]))[:3]  # the same evidence in any document order

    def _type_ev(self, label: str, ek: str, dx: DocExtraction, start: int, end: int, quote: str) -> None:
        tk = norm_label(label)
        if not tk or tk in getattr(self, "literal_types", ()):
            return
        t = self.types[tk]
        t.labels[label.lower()] += 1
        t.inst.add(ek)
        t.docs.add(dx.doc_id)
        self.ent_type[ek][tk] += 1
        t.ev.append({"doc_id": dx.doc_id, "start": start, "end": end, "quote": quote})

    # ---- rules ------------------------------------------------------------------------
    def _load_rules(self) -> None:
        self.forbid_type, self.forbid_prop, self.cannot, self.must, self.force_parent = set(), set(), set(), [], {}
        for r in self.store.active_rules():
            p = r["payload"]
            if r["kind"] in ("forbid_type", "forbid_term"):
                self.forbid_type.add(norm_label(p["label"]))
            elif r["kind"] == "forbid_property":
                self.forbid_prop.add(pred_key(p["label"]))
            elif r["kind"] == "cannot_merge":
                self.cannot.add(frozenset((norm_label(p["a"]), norm_label(p["b"]))))
            elif r["kind"] == "must_merge":
                self.must.append((norm_label(p["a"]), norm_label(p["b"])))
            elif r["kind"] == "force_parent":
                self.force_parent[norm_label(p["child"])] = norm_label(p["parent"])

    def _may_merge(self, a: str, b: str) -> bool:
        return frozenset((a, b)) not in self.cannot

    # ---- classes ------------------------------------------------------------------------
    def _classes(self, onto: Ontology) -> None:
        p = self.p
        existing: dict[str, str] = {}
        for c in onto.active_classes():
            for lab in [c.label, *c.aliases]:
                existing[norm_label(lab)] = c.id
        cand = {k for k, t in self.types.items()
                if k not in self.forbid_type and (k in existing or k not in getattr(self, "dropped_types", ())) and (k in existing or t.definition
                                                  or (len(t.inst) >= p.min_instances and len(t.docs) >= p.min_docs))}
        g = Groups()
        for k in sorted(cand):
            g.add(k)
        hinted = {(a, b) for kind, a, b, _ in self.hints if kind in ("subclass", "genus")}
        # synonyms stated in the sources: the alias joins the cluster even without instances
        for kind, a, b, ev in self.hints:
            if kind != "synonym" or a not in cand or b in self.forbid_type or not self._may_merge(a, b):
                continue
            if b not in cand:
                cand.add(b)
                g.add(b)
                self.types[b].labels.setdefault(b, 0)
            if not (self.types[a].definition and self.types[b].definition):
                g.union(a, b)
        # extensional synonyms: nearly all instances of A also carry B
        order = sorted(cand, key=lambda k: (len(self.types[k].inst), k))
        for i, a in enumerate(order):
            ia = self.types[a].inst
            if len(ia) < p.min_instances:
                continue
            best = None
            for b in order[i + 1:] + order[:i]:
                ib = self.types[b].inst
                if a == b or len(ib) < len(ia) or g.same(a, b) or not self._may_merge(a, b):
                    continue
                inter = len(ia & ib)
                if inter >= 2 and inter / len(ia) >= p.syn_containment:
                    if (a, b) in hinted or (b, a) in hinted or (self.types[a].definition and self.types[b].definition):
                        continue
                    verdict, conf = self.backend.same_concept(self._card(a), self._card(b))
                    if verdict in ("narrower", "broader") or (verdict == "different" and conf >= 0.8):
                        continue
                    if best is None or inter > best[0]:
                        best = (inter, b)
            if best:
                g.union(best[1], a)
        # embedding neighbours confirmed by the backend (the main route for an LLM backend)
        keys = sorted(cand)
        vecs = {k: self.embedder.embed(self._card(k).label + ". " + self.types[k].definition) for k in keys}
        for i, a in enumerate(keys):
            for b in keys[i + 1:]:
                if g.same(a, b) or not self._may_merge(a, b) or cosine(vecs[a], vecs[b]) < p.embed_neighbours:
                    continue
                verdict, conf = self.backend.same_concept(self._card(a), self._card(b))
                if verdict == "same" and conf >= 0.8:
                    g.union(a, b)
        for a, b in sorted(getattr(self, "type_canon", {}).items()):  # the backend's global consolidation
            if a in self.types and b in self.types and (a in cand or b in cand) and self._may_merge(a, b) \
                    and a not in self.forbid_type and b not in self.forbid_type \
                    and (a, b) not in hinted and (b, a) not in hinted:
                for k in (a, b):
                    if k not in cand:
                        cand.add(k)
                        g.add(k)
                g.union(a, b)
        for a, b in self.must:
            if a in cand and b in cand:
                g.union(a, b)
        # cluster summaries
        self.cl: dict[str, dict[str, Any]] = {}
        self.t2c: dict[str, str] = {}
        for root, members in g.members.items():
            ms = sorted(members)
            bound = next((existing[m] for m in ms if m in existing), None)
            defined = [m for m in ms if self.types[m].definition]
            canon_heads = [m for m in ms if m in set(getattr(self, "type_canon", {}).values())]
            head = (defined or canon_heads or sorted(ms, key=lambda m: (-len(self.types[m].inst), m)))[0]
            inst = set().union(*(self.types[m].inst for m in ms))
            docs = set().union(*(self.types[m].docs for m in ms))
            if not bound and not defined and (len(inst) < p.min_instances or len(docs) < p.min_docs):
                continue
            labels = {m: (self.types[m].labels.most_common(1)[0][0] if self.types[m].labels else m) for m in ms}
            self.cl[root] = {"key": root, "members": ms, "head": head, "label": labels[head], "bound": bound,
                             "aliases": sorted({labels[m] for m in ms if m != head}), "inst": inst, "docs": docs,
                             "definition": next((self.types[m].definition for m in defined), ""),
                             "ev": [e for m in ms for e in self.types[m].ev][:3], "parent": None,
                             "stated": bool(defined)}  # the sources define the term themselves
            for m in ms:
                self.t2c[m] = root
        for c in self.cl.values():
            if not c["definition"]:
                ex = [self.surface[e].most_common(1)[0][0] for e in sorted(c["inst"])[:3] if self.surface[e]]
                c["definition"] = self.backend.define(ConceptCard(label=c["label"], examples=ex), [e["quote"] for e in c["ev"]])

    def _card(self, tk: str) -> ConceptCard:
        t = self.types[tk]
        label = t.labels.most_common(1)[0][0] if t.labels else tk
        ex = [self.surface[e].most_common(1)[0][0] for e in sorted(t.inst)[:3] if self.surface[e]]
        return ConceptCard(label=label, definition=t.definition, examples=ex)

    def _hierarchy(self, onto: Ontology) -> None:
        p, cl = self.p, self.cl
        cands: dict[str, Counter] = defaultdict(Counter)
        for kind, a, b, _ in self.hints:
            ca, cb = self.t2c.get(a), self.t2c.get(b)
            if kind in ("subclass", "genus") and ca and cb and ca != cb:
                cands[ca][cb] += 1.0 if kind == "subclass" else 0.7
        for a, b in sorted(getattr(self, "type_parent", {}).items()):  # the backend's global view of the hierarchy
            ca, cb = self.t2c.get(a), self.t2c.get(b)
            if ca and cb and ca != cb:
                cands[ca][cb] += 0.9
        for t in sorted(cl):  # cover rule: a type word spanning several mostly disjoint types is their parent
            it = cl[t]["inst"]
            if len(it) < 2:
                continue
            over = [c for c in sorted(cl) if c != t and cl[c]["inst"] & it]
            covered = set().union(*(cl[c]["inst"] & it for c in over)) if over else set()
            disjoint = all(len(cl[a]["inst"] & cl[b]["inst"]) <= 0.2 * min(len(cl[a]["inst"]), len(cl[b]["inst"]))
                           for i, a in enumerate(over) for b in over[i + 1:])
            if len(over) >= 2 and disjoint and len(covered) / len(it) >= p.cover_share:
                for c in over:
                    if not (cl[c]["inst"] <= it and len(cl[c]["inst"]) > len(it)):
                        cands[c][t] += 0.6 + 0.2 * min(1.0, len(cl[c]["inst"] & it) / 3)
        for a in sorted(cl):  # head noun: "auto policy" is a kind of "policy"
            ta = norm_label(cl[a]["label"]).split()
            for b in sorted(cl):
                tb = norm_label(cl[b]["label"]).split()
                if a != b and len(ta) > len(tb) and ta[-len(tb):] == tb:
                    cands[a][b] += 0.75
        parent: dict[str, str] = {}

        def creates_cycle(child: str, par: str) -> bool:
            cur: str | None = par
            while cur:
                if cur == child:
                    return True
                cur = parent.get(cur)
            return False

        for child in sorted(cl, key=lambda k: (-len(cl[k]["inst"]), k)):
            forced = self.force_parent.get(norm_label(cl[child]["label"]))
            if forced and self.t2c.get(forced):
                parent[child] = self.t2c[forced]
                cl[child]["parent_conf"] = 1.0
                continue
            ranked = [k for k, _ in sorted(cands[child].items(), key=lambda kv: (-kv[1], kv[0])) if not creates_cycle(child, k)]
            if not ranked:
                continue
            idx, conf = self.backend.choose_parent(
                ConceptCard(label=cl[child]["label"], definition=cl[child]["definition"]),
                [ConceptCard(label=cl[k]["label"], definition=cl[k]["definition"]) for k in ranked])
            if idx is not None:
                parent[child] = ranked[idx]
                cl[child]["parent_conf"] = min(0.95, max(conf, min(1.0, cands[child][ranked[idx]]) * 0.9))
        for k, v in parent.items():
            cl[k]["parent"] = v
        self.parent = parent

    def _anc(self, c: str) -> list[str]:
        out, cur = [], self.parent.get(c)
        while cur and cur not in out:
            out.append(cur)
            cur = self.parent.get(cur)
        return out

    def _etype(self, ek: str) -> str | None:
        """Most specific supported type cluster of an entity."""
        counts: Counter = Counter()
        for tk, n in self.ent_type.get(ek, {}).items():
            if tk in self.t2c:
                counts[self.t2c[tk]] += n
        if not counts:
            return None
        ancestors = {a for c in counts for a in self._anc(c)}
        leaf = {c: n for c, n in counts.items() if c not in ancestors} or dict(counts)
        return sorted(leaf.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]

    def _lca(self, counts: Counter) -> str | None:
        total = sum(counts.values())
        keep = [c for c, n in counts.items() if n / total >= 0.1]
        if not keep:
            return None
        chains = [[c] + self._anc(c) for c in keep]
        for c in chains[0]:
            if all(c in ch for ch in chains[1:]):
                return c
        return counts.most_common(1)[0][0]

    # ---- properties ---------------------------------------------------------------------
    def _cluster_preds(self, obs: dict[str, PredObs], allow_inverse: bool) -> Groups:
        g = Groups()
        keys = sorted(k for k in obs if k.split("#")[0].split("@")[0] not in self.forbid_prop)
        for k in keys:
            g.add(k)
        scored = []
        for i, a in enumerate(keys):
            pa = set(obs[a].pairs)
            if not pa:
                continue
            for b in keys[i + 1:]:
                pb = set(obs[b].pairs)
                if not pb:
                    continue
                best = None
                for flip in ((False, True) if allow_inverse else (False,)):
                    qb = {(o, s) for s, o in pb} if flip else pb
                    shared = {s for s, _ in pa} & {s for s, _ in qb}
                    agree = {s for s, _ in pa & qb}
                    # predicates are the same when the subjects they share mostly lead to the same objects
                    if len(agree) >= 2 and len(agree) / len(shared) >= self.p.pair_overlap:
                        cand = (-len(agree) / len(shared), -len(agree), a, b, flip)
                        best = cand if best is None or cand < best else best
                if best:
                    scored.append(best)
        by_canon: dict[str, list[tuple[str, bool]]] = defaultdict(list)
        for k in keys:  # the backend's global consolidation: wordings of one relation, with their orientation
            canon = getattr(self, "pred_canon", {}).get(k)
            if canon:
                by_canon[canon[0]].append((k, canon[1] and allow_inverse))
        for canon_label, members in sorted(by_canon.items()):
            (a, fa) = members[0]
            for b, fb in members[1:]:
                g.union(a, b, fa ^ fb)
        for _, _, a, b, flip in sorted(scored):
            if g.same(a, b):
                continue
            la, lb = obs[a].labels.most_common(1)[0][0], obs[b].labels.most_common(1)[0][0]
            verdict, conf = self.backend.same_concept(ConceptCard(label=la, kind="property"), ConceptCard(label=lb, kind="property"))
            if verdict == "different" and conf >= 0.8:
                continue
            g.union(a, b, flip)
        return g

    def _prop_card(self, c: dict[str, Any]) -> ConceptCard:
        if not getattr(self, "sig_keys", False):
            return ConceptCard(label=c["label"], kind="property")
        lab = lambda k: self.cl[k]["label"] if k in self.cl else (k or "?")  # noqa: E731
        sig = f"relates {lab(c['domain'])} to {lab(c['range'])}" if c["kind"] == "object" else f"attribute of {lab(c['domain'])}"
        return ConceptCard(label=c["label"], kind="property", definition=sig, examples=[e["quote"][:140] for e in c["ev"][:3]])

    def _properties(self, onto: Ontology) -> None:
        p = self.p
        self.props: list[dict[str, Any]] = []
        bound_obj: dict[str, tuple[str, bool]] = {}
        bound_data: dict[str, str] = {}
        for pr in onto.active_properties():
            for lab in [pr.label, *pr.aliases]:
                inv = lab.startswith("~")
                if pr.kind == "object":
                    bound_obj.setdefault(pred_key(lab.lstrip("~")), (pr.id, inv))
                else:
                    bound_data.setdefault(pred_key(lab), pr.id)
        cid_of = {c["bound"]: k for k, c in self.cl.items() if c["bound"]}

        def summarise(obs: dict[str, PredObs], g: Groups, kind: str) -> list[dict[str, Any]]:
            out = []
            for root, members in g.members.items():
                ms = sorted(members)
                canon = sorted(ms, key=lambda m: (-sum(obs[m].labels.values()), m))[0]
                if getattr(self, "sig_keys", False):  # a sentence wording names a property better than a column header
                    worded = [m for m in ms if "@" not in m.split("#")[0] and sum(obs[m].labels.values()) >= 2]
                    if worded:
                        canon = sorted(worded, key=lambda m: (-sum(obs[m].labels.values()), m))[0]
                flip0 = members[canon]
                pairs: dict[tuple[str, str], set[str]] = defaultdict(set)
                anyp: set[tuple[str, str]] = set()
                by_sd: dict[tuple[str, str], set[str]] = defaultdict(set)
                for m in ms:
                    fl = members[m] ^ flip0
                    for (s, o), docs in obs[m].pairs.items():
                        pairs[(o, s) if fl else (s, o)] |= docs
                    anyp |= {(o, s) if fl else (s, o) for s, o in obs[m].any_pairs}
                    if not fl:
                        for k, v in obs[m].by_sd.items():
                            by_sd[k] |= v
                sig_s, sig_o, dtypes = Counter(), Counter(), Counter()
                for s, o in anyp:
                    ts = self._etype(s)
                    if ts:
                        sig_s[ts] += 1
                    if kind == "object":
                        to = self._etype(o)
                        if to:
                            sig_o[to] += 1
                for m in ms:
                    dtypes += obs[m].dtypes
                labels = {m: canonical_wording(obs[m].labels) for m in ms}
                out.append({"kind": kind, "members": ms, "flip": {m: members[m] ^ flip0 for m in ms}, "label": labels[canon],
                            "labels": labels, "pairs": pairs, "docs": set().union(*(obs[m].docs for m in ms)),
                            "sig_s": sig_s, "sig_o": sig_o, "dtypes": dtypes, "by_sd": by_sd,
                            "forms": {m: Counter(obs[m].labels) for m in ms},
                            "ev": [e for m in ms for e in obs[m].ev][:3]})
            return out

        def bind(c: dict[str, Any]) -> None:
            c["bound"], c["bound_inv"] = None, False
            for m in c["members"]:
                mk = m.split("#")[0].split("@")[0]
                if c["kind"] == "object" and mk in bound_obj:
                    c["bound"], c["bound_inv"] = bound_obj[mk][0], bound_obj[mk][1] ^ c["flip"][m]
                    return
                if c["kind"] == "data" and mk in bound_data:
                    c["bound"] = bound_data[mk]
                    return

        def under(a: str | None, b: str | None) -> bool:
            return bool(a and b) and (a == b or b in self._anc(a) or a in self._anc(b))

        rel = summarise(self.rels, self._cluster_preds(self.rels, True), "object")
        att = summarise(self.atts, self._cluster_preds(self.atts, False), "data")
        strong, weak = [], []
        for c in rel + att:
            bind(c)
            c["domain"] = self._lca(c["sig_s"]) if c["sig_s"] else None
            c["range"] = (self._lca(c["sig_o"]) if c["sig_o"] else None) if c["kind"] == "object" else None
            subjects = {s for s, _ in c["pairs"]}
            tabular = any("@" in m.split("#")[0] for m in c["members"])  # a table column with enough rows is evidence on its own
            ok = len(c["pairs"]) >= p.min_pairs and (len(c["docs"]) >= p.min_docs or tabular) and c["domain"] and (
                c["kind"] == "data" or c["range"])
            if c["kind"] == "data" and (len(subjects) < p.min_pairs or len({v for _, v in c["pairs"]}) < 2):
                ok = False  # an attribute with one constant value carries no information
            (strong if (ok or c["bound"]) else weak).append(c)

        merged: set[int] = set()
        for i, a in enumerate(strong):  # same signature and the backend says the labels mean the same thing
            for j in range(i + 1, len(strong)):
                b = strong[j]
                if j in merged or i in merged or a["kind"] != b["kind"] or a["bound"] and b["bound"]:
                    continue
                if not (under(a["domain"], b["domain"]) and (a["kind"] == "data" or under(a["range"], b["range"]))):
                    continue
                verdict, conf = self.backend.same_concept(self._prop_card(a), self._prop_card(b))
                if verdict == "different" and conf >= 0.8:
                    continue
                # extensional test: both look functional, share subjects, and never disagree on one
                va, vb = defaultdict(set), defaultdict(set)
                for (sx, ox) in a["pairs"]:
                    va[sx].add(ox)
                for (sx, ox) in b["pairs"]:
                    vb[sx].add(ox)
                shared = set(va) & set(vb)
                functional = all(len(v) == 1 for v in va.values()) and all(len(v) == 1 for v in vb.values())
                compatible = functional and len(shared) >= 1 and all(va[x] == vb[x] for x in shared) and (
                    min(len(va), len(vb)) >= p.min_pairs)
                # with a consolidating backend the cards carry signature and usage, so a confident "one is a
                # narrower wording of the other" between the same types is also one property
                nested = getattr(self, "sig_keys", False) and verdict in ("narrower", "broader") and conf >= 0.8
                if (verdict == "same" and conf >= 0.8) or nested or compatible:
                    for m in b["members"]:
                        a["members"].append(m)
                        a["flip"][m], a["labels"][m] = b["flip"][m], b["labels"][m]
                        a["forms"][m] = b["forms"][m]
                    for k, v in b["pairs"].items():
                        a["pairs"][k] |= v
                    for k, v in b["by_sd"].items():
                        a["by_sd"][k] |= v
                    a["docs"] |= b["docs"]
                    a["dtypes"] += b["dtypes"]
                    a["bound"], a["bound_inv"] = a["bound"] or b["bound"], a["bound_inv"] or b["bound_inv"]
                    merged.add(j)
        strong = [c for i, c in enumerate(strong) if i not in merged]
        for w in weak:  # signature fallback: a rare predicate between the same types joins the only match
            ds = w["sig_s"].most_common(1)[0][0] if w["sig_s"] else None
            if not ds:
                continue
            if w["kind"] == "object":
                do = w["sig_o"].most_common(1)[0][0] if w["sig_o"] else None
                hits = [(s, False) for s in strong if s["kind"] == "object" and under(ds, s["domain"]) and under(do, s["range"])]
                hits += [(s, True) for s in strong if s["kind"] == "object" and under(ds, s["range"]) and under(do, s["domain"])]
            else:
                dt = w["dtypes"].most_common(1)[0][0] if w["dtypes"] else "string"
                hits = [(s, False) for s in strong if s["kind"] == "data" and under(ds, s["domain"])
                        and s["dtypes"].most_common(1)[0][0] == dt and dt != "string"]
            if len(hits) == 1:
                s, inv = hits[0]
                for m in w["members"]:
                    s.setdefault("extra_aliases", []).append(("~" if inv ^ w["flip"][m] else "") + w["labels"][m])
        for c in strong:
            subjects = {s for s, _ in c["pairs"]}
            groups = [v for v in c["by_sd"].values()]
            single = sum(1 for v in groups if len(v) == 1) / max(1, len(groups))
            per_subject = len(c["pairs"]) / max(1, len(subjects))
            c["cardinality"] = "one" if (single >= p.functional_share and per_subject <= 1.5 and len(subjects) >= 4) else "many"
            ps = getattr(self, "pred_single", {})
            votes = [ps[m] for m in c["members"] if m in ps]
            if votes:  # the backend's reading of the relation decides, unless the data plainly contradicts it
                c["cardinality"] = "one" if (sum(votes) * 2 > len(votes) and single >= 0.8) else "many"
            aliases = [("~" if c["flip"][m] else "") + c["labels"][m] for m in c["members"] if c["labels"][m] != c["label"]]
            c["aliases"] = sorted(set(aliases + c.get("extra_aliases", [])) - {c["label"]})
            if c["kind"] == "data":
                dt = c["dtypes"].most_common(1)[0][0] if c["dtypes"] else "string"
                vals = [v for _, v in c["pairs"]]
                distinct = sorted(set(vals))
                c["enum_values"] = []
                if dt in ("string", "enum") and len(distinct) <= 8 and len(vals) >= 2 * len(distinct):
                    dt, c["enum_values"] = "enum", distinct
                c["datatype"] = dt
                by_val: dict[str, set[str]] = defaultdict(set)
                for s, v in c["pairs"]:
                    by_val[v].add(s)
                c["is_key"] = (dt == "string" and len(subjects) >= 5 and all(len(v) == 1 for v in by_val.values())
                               and len(by_val) >= len(subjects) and all(any(ch.isdigit() or ch in "@[" for ch in v) for v in by_val))
            usages = [e["quote"] for e in c["ev"]]
            c["definition"] = self.backend.define(ConceptCard(label=c["label"], kind="property"), usages)
            self.props.append(c)
        self._cid_of = cid_of

    # ---- proposal -----------------------------------------------------------------------
    def run(self, doc_ids: list[str], run_id: str | None = None, author: str = "discovery") -> dict[str, Any]:
        onto = self.store.ontology()
        self._load_rules()
        k_views = self.p.views or int(getattr(self.backend, "discovery_views", 1))
        self.consensus: dict[str, Any] | None = None
        if k_views <= 1 or not hasattr(self.backend, "for_view"):
            dxs = gather(self.store, self.backend, doc_ids, onto, self.p)
            self._read(dxs, onto)
        else:
            dxs = self._consensus(doc_ids, onto, k_views)
        ops = self._ops(onto)
        rejected = {r["payload"]["signature"] for r in self.store.active_rules("rejected_op")}
        if rejected:  # never re-propose what a reviewer already rejected
            from .review import op_signature

            preview = onto.copy()
            for item in ops:
                try:
                    apply_op(preview, item["op"], "seed")
                except OpError:
                    pass
            ops = [it for it in ops if op_signature(it["op"], preview) not in rejected]
        # validate on a copy: an op that fails (lock, cycle, duplicate) never reaches the proposal
        sim, good, lock_conflicts, invalid = onto.copy(), [], [], []
        for item in ops:
            try:
                apply_op(sim, item["op"], "agent")
                good.append(item)
            except OpError as e:
                (lock_conflicts if e.code == "locked" else invalid).append({**item, "error": str(e)})
        for lc in lock_conflicts:
            self.store.insert(S.review_items, kind="lock_conflict", target_id=lc["op"].get("target", ""), status="open",
                              priority=0.9, confidence=lc["confidence"], payload={"op": lc["op"], "error": lc["error"]})
        stats = {"documents": len(doc_ids), "ops": len(good), "lock_conflicts": len(lock_conflicts), "invalid": len(invalid),
                 "dropped_ungrounded": sum(d.dropped_ungrounded for d in dxs), "facts_seen": sum(len(d.facts) for d in dxs),
                 "backend": self.backend.name}
        if self.consensus:
            stats["consensus"] = self.consensus
        if not good:
            return {"changeset_id": None, **stats}
        cs = self.store.insert(S.change_sets, status="proposed", kind="discovery", author=author,
                               base_version=onto.version_str, rationale=f"Discovery over {len(doc_ids)} documents",
                               run_id=run_id, stats=stats)
        self.store.insert_many(S.change_ops, [dict(changeset_id=cs, idx=i, op=it["op"], status="proposed",
                                                   confidence=round(it["confidence"], 3), support=it["support"],
                                                   evidence=it["evidence"]) for i, it in enumerate(good)])
        if self.p.auto_apply:  # nothing waits for a person: the schema is live now and stays open to correction
            from .review import Review

            res = Review(self.store, self.backend).apply_changeset(cs, author)
            stats.update(applied=res["applied"], version=res["version"])
        return {"changeset_id": cs, **stats}

    def _read(self, dxs: list[DocExtraction], onto: Ontology, samples: list[int] | None = None) -> "Discovery":
        """One complete reading: consolidate the vocabulary of one extraction, then cluster classes and properties."""
        self._canonicalize(dxs, samples)
        self._observe(dxs)
        self._classes(onto)
        self._hierarchy(onto)
        self._properties(onto)
        return self

    def _consensus(self, doc_ids: list[str], onto: Ontology, k_views: int) -> list[DocExtraction]:
        """K independent readings of the same documents, merged by majority vote (see consensus.py). Each reading
        has its own extraction sample and its own sample of the consolidation passes, so the vote covers both
        sources of run-to-run variance for the price of the extraction, which is the cheap part."""
        from concurrent.futures import ThreadPoolExecutor

        from . import consensus

        subs = [Discovery(self.store, self.backend.for_view(i), self.p, self.embedder) for i in range(k_views)]
        for s in subs:
            s.forbid_type, s.forbid_prop, s.cannot, s.must, s.force_parent = (
                self.forbid_type, self.forbid_prop, self.cannot, self.must, self.force_parent)
        all_dxs = [gather(self.store, s.backend, doc_ids, onto, self.p) for s in subs]  # the store is read on this thread only
        with ThreadPoolExecutor(k_views) as pool:
            list(pool.map(lambda a: a[1]._read(all_dxs[a[0]], onto, [a[0]]), enumerate(subs)))
        m = consensus.merge(subs)
        self.cl, self.parent, self.props, self.surface = m["cl"], m["parent"], m["props"], m["surface"]
        self.consensus = m["report"]
        self.views = subs
        return all_dxs[0]

    def _ops(self, onto: Ontology) -> list[dict[str, Any]]:
        ops: list[dict[str, Any]] = []
        cl = self.cl
        ids: dict[str, str] = {k: (c["bound"] or new_id("cls")) for k, c in cl.items()}

        def conf(n: int, defined: bool = False, base: float = 0.45) -> float:
            return min(0.97, base + 0.1 * math.log2(1 + n) + (0.2 if defined else 0.0))

        def emit(op: dict[str, Any], c: float, support: int, ev: list[dict[str, Any]]) -> None:
            ops.append({"op": op, "confidence": c, "support": support, "evidence": ev[:3]})

        order = sorted(cl, key=lambda k: (len(self._anc(k)), cl[k]["label"]))
        for k in order:
            c, par = cl[k], self.parent.get(k)
            n = len(c["inst"])
            ex = [self.surface[e].most_common(1)[0][0] for e in sorted(c["inst"])[:3] if self.surface[e]]
            if not c["bound"]:
                emit({"op": "add_class", "id": ids[k], "label": c["label"], "definition": c["definition"],
                      "aliases": c["aliases"], "parent": ids[par] if par else None, "examples": ex},
                     conf(n, bool(c["definition"]) and "mentioned in the sources" not in c["definition"]), n, c["ev"])
                continue
            cur = onto.classes[c["bound"]]
            known = {norm_label(x) for x in [cur.label, *cur.aliases]}
            for al in [c["label"], *c["aliases"]]:
                if norm_label(al) not in known:
                    emit({"op": "add_alias", "target": cur.id, "alias": al}, conf(n, base=0.4), n, c["ev"])
            if par and cur.parent is None and ids[par] != cur.id:
                emit({"op": "set_parent", "target": cur.id, "parent": ids[par]}, c.get("parent_conf", 0.6), n, c["ev"])
        for pr in sorted(self.props, key=lambda x: (x["kind"], x["label"])):
            n = len(pr["pairs"])
            if pr["bound"]:
                cur = onto.properties[pr["bound"]]
                known = {pred_key(x.lstrip("~")) for x in [cur.label, *cur.aliases]}
                for al in [pr["label"], *pr["aliases"]]:
                    if pred_key(al.lstrip("~")) not in known:
                        al2 = ("" if al.startswith("~") else "~") + al.lstrip("~") if pr["bound_inv"] else al
                        emit({"op": "add_alias", "target": cur.id, "alias": al2}, conf(n, base=0.4), n, pr["ev"])
                        known.add(pred_key(al.lstrip("~")))
                continue
            if pr["domain"] not in ids or (pr["kind"] == "object" and pr["range"] not in ids):
                continue
            pid = new_id("prp")
            op = {"op": "add_property", "id": pid, "kind": pr["kind"], "label": pr["label"], "definition": pr["definition"],
                  "aliases": pr["aliases"], "domain": ids[pr["domain"]], "cardinality": pr["cardinality"],
                  "range": ids[pr["range"]] if pr["kind"] == "object" else pr["datatype"]}
            if pr["kind"] == "data":
                op["enum_values"] = pr["enum_values"]
            emit(op, conf(n), n, pr["ev"])
            if pr["kind"] == "data" and pr.get("is_key"):
                emit({"op": "set_key", "target": ids[pr["domain"]], "property": pid}, 0.6, n, pr["ev"])
        # induced disjointness between well-supported siblings that share no instance
        by_parent: dict[str, list[str]] = defaultdict(list)
        for k in cl:
            if self.parent.get(k):
                by_parent[self.parent[k]].append(k)
        for sibs in by_parent.values():
            sibs = sorted(sibs, key=lambda k: cl[k]["label"])
            for i, a in enumerate(sibs):
                for b in sibs[i + 1:]:
                    ca = onto.classes.get(ids[a])
                    if min(len(cl[a]["inst"]), len(cl[b]["inst"])) >= 3 and not (cl[a]["inst"] & cl[b]["inst"]) \
                            and not (ca and ids[b] in ca.disjoint_with):
                        emit({"op": "set_disjoint", "a": ids[a], "b": ids[b], "value": True}, 0.6,
                             min(len(cl[a]["inst"]), len(cl[b]["inst"])), cl[a]["ev"][:1] + cl[b]["ev"][:1])
        return ops


def schema_of_views(views: list[Any], params: Params | None = None) -> Ontology:
    """The schema that discovery proposes from these readings alone, on an empty ontology. Used to replay
    saved readings in other combinations (how stable is the consensus?) without another model call."""
    from . import consensus

    d = Discovery.__new__(Discovery)
    d.p = params or Params()
    m = consensus.merge(views)
    d.cl, d.parent, d.props, d.surface = m["cl"], m["parent"], m["props"], m["surface"]
    onto = Ontology()
    for item in d._ops(onto):
        try:
            apply_op(onto, item["op"], "agent")
        except OpError:
            pass
    return onto
