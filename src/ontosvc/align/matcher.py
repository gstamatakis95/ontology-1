"""Offline matcher: which standard term does a learned class or property correspond to, how, and how surely.

For a learned element e and a standard term t four signals in [0, 1] are computed:

    name       best agreement between any name of e (label, then aliases at a discount) and any name of t:
               1 for equal normalised names, otherwise IDF-weighted token overlap, with a character-trigram
               fallback for spelling variants (organisation / organization)
    meaning    how well the definitions agree: IDF-weighted cosine of the content words of both glosses, whether
               the definition of e uses the name of t (and the reverse), and, when a sentence-embedding model is
               installed, the cosine of the two embedded glosses
    structure  whether the neighbourhood agrees. Class: the standard term sits under (or is) the best match of
               the parent of e. Property: its declared domain fits the match of the domain class of e and its
               declared range fits the datatype or the match of the range class
    head       the name of t is the head of the name of e ("auto policy" -> "policy"): e is a narrower thing

and combined as  raw = (0.62 * N + 0.38 * meaning) * guard + 0.24 * (structure - 0.5),  N = max(name, 0.8 * head),
where guard = 0.7 + 0.3 * min(1, meaning / 0.3) discounts a name that matches with no support from the
definitions (homonyms: a SaaS "account" is not a ledger account). Confidence is a logistic function of raw whose two
parameters were fitted on the labelled alignment set (see evals/alignment.py); it estimates the chance that a
reviewer accepts the suggestion.

The relation is read off the kind of evidence: equal label -> exactMatch; equal alias or strong overlap ->
closeMatch; head match or a match inherited from the parent class -> broadMatch (e is narrower than t);
anything weaker -> relatedMatch. Nothing here calls a model service.
"""
from __future__ import annotations

import math
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from ..ontology import ClassDef, Ontology, PropertyDef
from ..text import norm_label, singular, tokens
from . import vocab as V

RELATIONS = ("exactMatch", "closeMatch", "broadMatch", "narrowMatch", "relatedMatch")
STOP = set("a an the of or and to in on for with by as at from that which who whom whose is are was were be been being it its "
           "this these those such some any each other not no can may might must shall should will would e g i etc used use "
           "one two more most also than then there their they them he she his her we us our you your into about over under "
           "between within per via has have had do does did so if but when where what how thing things something someone "
           "anyone relate relates kind type form given certain specific particular either both".split())
DATATYPE_RANGES = {
    "string": {"schema:Text", "schema:URL", "schema:CssSelectorType", "schema:XPathType", "schema:PronounceableText"},
    "enum": {"schema:Text", "schema:Enumeration", "schema:DefinedTerm"},
    "date": {"schema:Date", "schema:DateTime"},
    "money": {"schema:MonetaryAmount", "schema:Number", "schema:PriceSpecification", "fibo-fnd-acc-cur:MonetaryAmount",
              "fibo-fnd-acc-cur:AmountOfMoney", "fibo-fnd-acc-cur:MonetaryPrice"},
    "number": {"schema:Number", "schema:Float", "schema:QuantitativeValue"},
    "integer": {"schema:Integer", "schema:Number", "schema:QuantitativeValue"},
    "boolean": {"schema:Boolean"},
}
SCHEMA_DATATYPES = {"schema:Text", "schema:URL", "schema:Number", "schema:Integer", "schema:Float", "schema:Boolean", "schema:Date",
                    "schema:DateTime", "schema:Time", "schema:CssSelectorType", "schema:XPathType", "schema:PronounceableText", "schema:DataType"}
# Logistic calibration of the raw score: confidence = 1 / (1 + exp(-(a * raw + b))). Fitted on the SaaS half of the
# labelled set (`ontosvc eval-align --fit` prints them); one pair without and one with a sentence embedder, whose
# signal lifts raw scores across the board.
CAL = {False: (6.35, -2.68), True: (5.93, -3.66)}
SUGGEST_AT = 0.5  # a candidate under this confidence is kept as an alternative but not put forward


def content(text: str) -> list[str]:
    return [singular(t) for t in tokens(text) if t not in STOP and len(t) > 1 and not t.isdigit()]


def trigram_dice(a: str, b: str) -> float:
    ga = {a[i:i + 3] for i in range(len(a) - 2)}
    gb = {b[i:i + 3] for i in range(len(b) - 2)}
    return 2 * len(ga & gb) / (len(ga) + len(gb)) if ga and gb else 0.0


@dataclass
class Candidate:
    term: V.Term
    confidence: float
    relation: str
    signals: dict[str, float]
    why: list[str] = field(default_factory=list)
    raw: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"term": self.term.id, "vocab": self.term.vocab, "confidence": round(self.confidence, 3), "relation": self.relation,
                "signals": {k: round(v, 3) for k, v in self.signals.items()}, "why": self.why}


class Embedder:
    """Optional sentence embedder, off by default: the matcher then runs on names, glosses and structure alone.
    ONTOSVC_ALIGN_EMBEDDER=m2v:<model> uses model2vec (a static model of about 30 MB, CPU only, about a second for a
    whole vocabulary; `auto` = minishlab/potion-base-8M when the package is installed), st:<model> a
    sentence-transformers model. Either is fetched once from the Hugging Face hub and then runs offline."""

    def __init__(self, spec: str | None = None):
        spec = spec if spec is not None else os.environ.get("ONTOSVC_ALIGN_EMBEDDER", "none")
        self.name, self._fn = "none", None
        if spec in ("none", "off", ""):
            return
        try:
            if spec == "auto" or spec.startswith("m2v:"):
                from model2vec import StaticModel

                model = spec[4:] if spec.startswith("m2v:") else "minishlab/potion-base-8M"
                m = StaticModel.from_pretrained(model)
                self._fn, self.name = (lambda xs: np.asarray(m.encode(xs), dtype=np.float32)), f"m2v:{model}"
            elif spec.startswith("st:"):
                from sentence_transformers import SentenceTransformer

                m2 = SentenceTransformer(spec[3:])
                self._fn, self.name = (lambda xs: np.asarray(m2.encode(xs), dtype=np.float32)), spec
        except Exception as e:  # noqa: BLE001  not installed, or the model cannot be fetched: run without it
            if spec != "auto":
                raise RuntimeError(f"cannot load the alignment embedder {spec!r}: {e}") from e

    @property
    def on(self) -> bool:
        return self._fn is not None

    def encode(self, texts: list[str]) -> np.ndarray:
        m = self._fn(texts)  # type: ignore[misc]
        n = np.linalg.norm(m, axis=1, keepdims=True)
        return m / np.where(n == 0, 1, n)


class Index:
    """Everything precomputed about the vocabularies: names, gloss vectors, IDF, inverted indexes, embeddings."""

    def __init__(self, vocabs: dict[str, V.Vocabulary], embedder: Embedder):
        self.vocabs, self.embedder = vocabs, embedder
        self.terms: list[V.Term] = [t for v in vocabs.values() for t in v.terms.values()
                                    if not (t.kind == "class" and t.id in SCHEMA_DATATYPES)]
        self.pos = {t.id: i for i, t in enumerate(self.terms)}
        self.names: list[list[str]] = []  # normalised names of each term, label first
        self.name_tokens: list[set[str]] = []
        self.gloss: list[Counter[str]] = []
        df: Counter[str] = Counter()
        for t in self.terms:
            names = [norm_label(t.label)] + [norm_label(a) for a in t.alt]
            local = norm_label(t.id.split(":", 1)[1])
            if local and local not in names:
                names.append(local)
            if t.kind == "property":  # hasRenewalDate -> renewal date, isOwnedBy -> owned by
                for nm in list(names):
                    bare = re.sub(r"^(has|is) ", "", nm)
                    if bare != nm and bare not in names:
                        names.append(bare)
            self.names.append([n for n in names if n])
            self.name_tokens.append(set(self.names[-1][0].split()))
            g = Counter(content(t.comment))
            self.gloss.append(g)
            df.update(set(g) | self.name_tokens[-1])
        n = len(self.terms)
        self.idf = defaultdict(lambda: math.log(1 + n), {w: math.log(1 + n / c) for w, c in df.items()})
        self.gnorm = [math.sqrt(sum((c * self.idf[w]) ** 2 for w, c in g.items())) or 1.0 for g in self.gloss]
        self.by_name: dict[str, list[int]] = defaultdict(list)
        self.by_token: dict[str, list[int]] = defaultdict(list)
        self.by_gloss: dict[str, list[int]] = defaultdict(list)
        for i in range(n):
            for nm in self.names[i]:
                self.by_name[nm].append(i)
                for w in nm.split():
                    self.by_token[w].append(i)
            for w in self.gloss[i]:
                self.by_gloss[w].append(i)
        self.props_of: dict[str, set[str]] = defaultdict(set)  # class term -> names of the properties declared on it
        for i, t in enumerate(self.terms):
            if t.kind == "property":
                for d in t.domains:
                    self.props_of[d].update(self.names[i])
        self.emb: np.ndarray | None = None
        if embedder.on:
            self.emb = embedder.encode([t.comment or " ".join(tokens(t.label)) for t in self.terms])

    def w(self, toks: Any) -> float:
        return sum(self.idf[t] for t in toks)

    def ancestors(self, tid: str) -> list[str]:
        t = V.find(tid)
        return self.vocabs[t.vocab].ancestors(tid, 40) if t else []


_INDEX: dict[Any, Index] = {}


def get_index(embedder_spec: str | None = None) -> Index:
    reg = V.registry()
    spec = embedder_spec if embedder_spec is not None else os.environ.get("ONTOSVC_ALIGN_EMBEDDER", "none")
    key = (id(reg), spec)
    if key not in _INDEX:
        _INDEX.clear()
        _INDEX[key] = Index(reg, Embedder(spec))
    return _INDEX[key]


@dataclass
class Profile:
    """What the matcher knows about one learned element."""
    id: str
    kind: str
    names: list[tuple[str, float, str]]  # (normalised name, weight, source: label | alias)
    gloss: Counter[str]  # content words of the definition (not of the names)
    context: set[str]  # every word that describes it: definition, aliases, parent, domain and range
    text: str  # what the embedder reads
    parent: str | None = None
    domain: str | None = None
    range: str | None = None
    pkind: str | None = None
    prop_names: list[set[str]] = field(default_factory=list)  # class: the names of each of its properties


def profile(o: Ontology, el: ClassDef | PropertyDef) -> Profile:
    is_class = isinstance(el, ClassDef)
    names = [(norm_label(el.label), 1.0, "label")]
    for a in el.aliases:
        a = re.sub(r"^(a|an|the) ", "", norm_label(a.lstrip("~")))
        if a and not el_alias_is_inverse(el, a) and a not in [n for n, _, _ in names]:
            names.append((a, 0.92, "alias"))
    definition = el.definition or ""
    if definition.lower().startswith("relates things as in"):  # a placeholder written by the heuristic backend, not a definition
        definition = ""
    g = Counter(content(definition))
    ctx = set(g) | {w for n, _, _ in names for w in n.split()}
    if is_class:
        if el.parent in o.classes:
            ctx |= set(content(o.classes[el.parent].label))
        text = definition or " ".join(n for n, _, _ in names)
        family = {el.id, *o.descendants(el.id)}
        props = [{norm_label(p.label), *(re.sub(r"^(a|an|the) ", "", norm_label(a)) for a in p.aliases if not a.startswith("~"))}
                 for p in o.active_properties() if p.domain in family]
        return Profile(el.id, "class", names, g, ctx, text, parent=el.parent, prop_names=props)
    for cid in (el.domain, el.range if el.kind == "object" else None):
        if cid in o.classes:
            ctx |= set(content(o.classes[cid].label))
    dom = o.classes[el.domain].label if el.domain in o.classes else ""
    rng = o.classes[el.range].label if el.kind == "object" and el.range in o.classes else el.range
    text = definition or f"{' / '.join(n for n, _, _ in names[:4])} (of a {dom}; a {rng})"
    return Profile(el.id, "property", names, g, ctx, text, domain=el.domain, range=el.range, pkind=el.kind)


def el_alias_is_inverse(el: Any, alias: str) -> bool:
    return any(a.startswith("~") and norm_label(a[1:]) == alias for a in el.aliases)


class Matcher:
    def __init__(self, o: Ontology, index: Index | None = None, vocabs: list[str] | None = None, top_k: int = 5):
        self.o, self.ix, self.top_k = o, index or get_index(), top_k
        self.vocab_ids = [v for v in (vocabs or list(self.ix.vocabs)) if v in self.ix.vocabs]
        self.class_best: dict[str, dict[str, list[str]]] = {}  # class id -> vocab -> best term ids (for structure)
        self._conf: dict[tuple[str, str], float] = {}
        self._lead: dict[tuple[str, str], float] = {}
        self.cal = CAL[self.ix.emb is not None]

    # ---- signals ---------------------------------------------------------------------
    def _name(self, p: Profile, i: int) -> tuple[float, float, str, str]:
        """(name, head, how, local name that matched)"""
        ix, best, how, via, head = self.ix, 0.0, "", "", 0.0
        for nm, w, src in p.names:
            ltoks = nm.split()
            lset = set(ltoks)
            for tn in ix.names[i]:
                if tn == nm:
                    s, h = 1.0, "equal"
                else:
                    ttoks = tn.split()
                    tset = set(ttoks)
                    common = lset & tset
                    s, h = 0.0, "overlap"
                    if common:
                        # a qualifier of the standard name that our own description supports is no disagreement
                        # ("policy", defined as an insurance agreement, against "insurance policy")
                        backed = (tset - lset) & p.context
                        s = (ix.w(common) + 0.8 * ix.w(backed)) / ix.w(lset | tset)
                        if ttoks[-1] != ltoks[-1]:
                            s *= 0.6  # different head nouns: different kinds of thing ("contact" / "contact page")
                        elif tset - lset - backed:
                            s *= 0.75  # an unsupported qualifier: theirs is a narrower thing ("issue" / "comic issue")
                        if tset < lset and ttoks[-1] == ltoks[-1]:
                            # the standard name is the head of ours: we are the narrower thing
                            head = max(head, w * (0.6 + 0.4 * ix.w(tset) / ix.w(lset)))
                    elif len(nm) > 5 and len(tn) > 5:
                        d = trigram_dice(nm, tn)
                        if d >= 0.72:
                            s, h = 0.9 * d, "spelling"
                if s * w > best:
                    best, how, via = s * w, f"{h}:{src}", nm
        return best, head, how, via

    def _meaning(self, p: Profile, i: int, emb: tuple[np.ndarray, float, float] | None) -> tuple[float, dict[str, float]]:
        ix, g = self.ix, self.ix.gloss[i]
        parts = {"gloss": 0.0, "mention": 0.0}
        if p.gloss:
            dot = sum(c * ix.idf[w] * g[w] * ix.idf[w] for w, c in p.gloss.items() if w in g)
            pn = math.sqrt(sum((c * ix.idf[w]) ** 2 for w, c in p.gloss.items())) or 1.0
            parts["gloss"] = min(1.0, 2.5 * dot / (pn * ix.gnorm[i]))
        tname = ix.name_tokens[i]
        if tname and tname <= set(p.gloss):  # our definition uses their name
            parts["mention"] = 0.85
        if emb is not None:
            # how far this term stands out from all the others for this element, in standard deviations:
            # static embedding models give every pair a positive cosine, so the raw value says little
            sims, mean, std = emb
            parts["embedding"] = float(np.clip(((sims[i] - mean) / std - 2.0) / 3.5, 0, 1))
        return max(parts.values()), parts

    def _structure(self, p: Profile, t: V.Term) -> tuple[float, str]:
        ix = self.ix
        if p.kind == "class":
            score, note = 0.5, ""
            above = self.class_best.get(p.parent or "", {}).get(t.vocab) or []
            if above:
                under = bool((set(ix.ancestors(t.id)) | {t.id}) & set(above))
                score, note = (1.0, "sits under the match of its parent class") if under else (0.3, "")
            if p.prop_names:  # do the properties we learned for it exist on the standard class?
                theirs: set[str] = set()
                for tid in (t.id, *ix.ancestors(t.id)):
                    theirs |= ix.props_of.get(tid, set())
                hits = sum(1 for names in p.prop_names if names & theirs)
                if hits:
                    score = max(score, 0.75 if hits == 1 else 1.0)
                    note = (note + "; " if note else "") + f"{hits} of its properties exist on this term"
            return score, note
        scores, notes = [], []
        if t.domains:
            mine = set()
            for tid in self.class_best.get(p.domain or "", {}).get(t.vocab) or []:
                mine |= {tid, *ix.ancestors(tid)}
            if mine:
                ok = bool(mine & set(t.domains))
                scores.append(1.0 if ok else 0.15)
                if ok:
                    notes.append("its domain fits the match of " + self.o.classes[p.domain].label)  # type: ignore[index]
        if t.ranges:
            if p.pkind == "data":
                want = DATATYPE_RANGES.get(p.range or "", set())
                rng = set(t.ranges)
                for r in t.ranges:
                    rng |= set(ix.ancestors(r))
                ok = bool(want & rng)
                if t.vocab == "schema" or ok:
                    scores.append(1.0 if ok else 0.2)
                    if ok:
                        notes.append(f"its range fits a {p.range} value")
            else:
                mine = set()
                for tid in self.class_best.get(p.range or "", {}).get(t.vocab) or []:
                    mine |= {tid, *ix.ancestors(tid)}
                if mine:
                    ok = bool(mine & set(t.ranges))
                    only_data = t.vocab == "schema" and set(t.ranges) <= SCHEMA_DATATYPES
                    scores.append(1.0 if ok else 0.1 if only_data else 0.3)
                    if ok:
                        notes.append("its range fits the match of " + self.o.classes[p.range].label)  # type: ignore[index]
        return (sum(scores) / len(scores) if scores else 0.5), "; ".join(notes)

    # ---- one element -----------------------------------------------------------------
    def candidates(self, p: Profile) -> list[Candidate]:
        ix = self.ix
        pool: set[int] = set()
        for nm, _, _ in p.names:
            pool.update(ix.by_name.get(nm, ()))
            for w in nm.split():
                if len(ix.by_token.get(w, ())) < 400:
                    pool.update(ix.by_token.get(w, ()))
        rare = sorted((w for w in p.gloss if w in ix.by_gloss), key=lambda w: len(ix.by_gloss[w]))[:8]
        for w in rare:
            if len(ix.by_gloss[w]) < 250:
                pool.update(ix.by_gloss[w])
        emb = None
        if ix.emb is not None:
            sims = ix.emb @ ix.embedder.encode([p.text])[0]
            emb = (sims, float(sims.mean()), float(sims.std()) or 1.0)
            pool.update(int(i) for i in np.argsort(-sims)[:40])
        if not pool:  # nothing shares a word: fall back to trigram neighbours of the label
            lab = p.names[0][0]
            pool.update(i for i, ns in enumerate(ix.names) if trigram_dice(lab, ns[0]) > 0.6)
        out: list[Candidate] = []
        for i in pool:
            t = ix.terms[i]
            if t.kind != p.kind or t.vocab not in self.vocab_ids:
                continue
            name, head, how, via = self._name(p, i)
            meaning, parts = self._meaning(p, i, emb)
            if name < 0.3 and head < 0.5 and parts.get("embedding", 0.0) < 0.7:
                continue
            struct, note = self._structure(p, t)
            n = max(name, 0.8 * head)
            guard = 0.7 + 0.3 * min(1.0, meaning / 0.3)
            raw = (0.62 * n + 0.38 * meaning) * guard + 0.24 * (struct - 0.5)
            conf = 1 / (1 + math.exp(-(self.cal[0] * raw + self.cal[1])))
            kind, src = (how.split(":") + [""])[:2] if how else ("", "")
            if name >= 0.999 and src == "label":
                rel = "exactMatch"
            elif head > name:
                rel = "broadMatch"
            elif name >= 0.9 or (name >= 0.6 and meaning >= 0.5):
                rel = "closeMatch"
            elif conf >= 0.6:
                rel = "closeMatch"
            else:
                rel = "relatedMatch"
            why = []
            if kind == "equal":
                why.append("same name" if src == "label" else f"same name as the alias “{via}”")
            elif head > name:
                why.append(f"“{ix.names[i][0]}” is the head of the name: a broader term")
            elif kind == "spelling":
                why.append("a spelling variant of the name")
            elif name >= 0.3:
                why.append("the names share words" if src == "label" else f"shares words with the alias “{via}”")
            top = max(parts, key=parts.get)  # type: ignore[arg-type]
            if parts[top] >= 0.35:
                why.append({"gloss": "the definitions use the same words", "mention": "our own description names this term",
                            "embedding": "the definitions mean similar things"}[top])
            if note:
                why.append(note)
            out.append(Candidate(t, conf, rel, {"name": name, "head": head, "meaning": meaning, "structure": struct, **parts}, why, raw))
        out.sort(key=lambda c: (-c.raw, c.term.id))
        return out

    def top(self, cands: list[Candidate]) -> dict[str, list[Candidate]]:
        by: dict[str, list[Candidate]] = defaultdict(list)
        for c in cands:
            if len(by[c.term.vocab]) < self.top_k:
                by[c.term.vocab].append(c)
        return by

    # ---- the whole ontology ----------------------------------------------------------
    def run(self) -> dict[str, dict[str, list[Candidate]]]:
        """Classes first, parents before children, so that structure can use what was found above; then
        properties, which lean on the matches of their domain and range classes."""
        o, out = self.o, {}
        for c in sorted(o.active_classes(), key=lambda c: (o.depth(c.id), c.label)):
            cands = self.candidates(profile(o, c))
            if c.parent:  # a term the parent class considered and ranked under its best is no better for the child
                for x in cands:
                    seen = self._conf.get((c.parent, x.term.id))
                    lead = self._lead.get((c.parent, x.term.vocab), 0.0)
                    if seen is not None and seen < lead and x.confidence > seen:
                        x.confidence, x.raw = seen, min(x.raw, (math.log(seen / (1 - seen)) - self.cal[1]) / self.cal[0])
                        x.why.append(f"“{o.classes[c.parent].label}”, its parent, already preferred another term")
                cands.sort(key=lambda x: (-x.raw, x.term.id))
            by = self.top(cands)
            # a class with no match of its own inherits the match of its parent, as a broader term
            for vid, above in (self.class_best.get(c.parent or "", {}) if c.parent else {}).items():
                best = by.get(vid, [])
                if above:
                    t = V.find(above[0])
                    parent_conf = self._conf.get((c.parent, above[0]), 0.0)
                    if t and parent_conf >= SUGGEST_AT and all(b.term.id != t.id for b in best):
                        inh = Candidate(t, 0.85 * parent_conf, "broadMatch",
                                        {"name": 0.0, "head": 0.0, "meaning": 0.0, "structure": 1.0, "inherited": 1.0},
                                        [f"its parent class “{o.classes[c.parent].label}” matches this term"], 0.0)  # type: ignore[index]
                        by[vid] = sorted([inh, *best], key=lambda x: -x.confidence)[:self.top_k]
            out[c.id] = by
            self.class_best[c.id] = {vid: [x.term.id for x in cs[:1] if x.confidence >= SUGGEST_AT] for vid, cs in by.items()}
            for vid, cs in by.items():
                self._lead[(c.id, vid)] = cs[0].confidence if cs else 0.0
            for cs in by.values():
                for x in cs:
                    self._conf[(c.id, x.term.id)] = x.confidence
        for p in o.active_properties():
            out[p.id] = self.top(self.candidates(profile(o, p)))
        return out


def search_terms(q: str, kind: str = "", vocab: str = "", limit: int = 12) -> list[V.Term]:
    """Free-text lookup of standard terms by name, then by words of their definition (for picking one by hand)."""
    ix, n = get_index(), norm_label(q)
    if not n:
        return []
    scored: dict[int, float] = {}
    qt = set(n.split())
    for i, t in enumerate(ix.terms):
        if (kind and t.kind != kind) or (vocab and t.vocab != vocab):
            continue
        nm = ix.names[i][0]
        if nm == n:
            s = 3.0
        elif nm.startswith(n) or any(x.startswith(n) for x in ix.names[i]):
            s = 2.0
        elif qt <= ix.name_tokens[i] or n in nm:
            s = 1.5
        elif qt & ix.name_tokens[i]:
            s = 0.6 * len(qt & ix.name_tokens[i]) / len(qt)
        elif all(any(w.startswith(x) for w in ix.gloss[i]) for x in qt):
            s = 0.4
        else:
            continue
        scored[i] = s - 0.002 * len(nm)
    return [ix.terms[i] for i in sorted(scored, key=lambda i: (-scored[i], ix.terms[i].id))[:limit]]
