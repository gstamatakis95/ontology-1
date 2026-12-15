"""Explicit, logged alignment between a predicted and a gold artefact.

Schema elements are aligned by a one-to-one maximum-weight bipartite matching (Hungarian) over
    sim(x', x*) = alpha * lexical(x', x*) + (1 - alpha) * Jaccard(ext(x'), ext(x*))
where lexical is the best embedding cosine between any label or alias of the two elements and ext
is the set of gold-linked instances (for properties, gold-linked subject/object or subject/value
pairs). When both extensions are empty the lexical term is used alone. Relations may match in
inverse orientation; the alignment records that and the triple metrics flip accordingly.

Predicted entities are linked to gold entities by mention-span overlap, independently of types.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from scipy.optimize import linear_sum_assignment

from ..text import cosine, jaccard, norm_label


@dataclass
class Element:
    id: str
    label: str
    aliases: list[str] = field(default_factory=list)
    ext: set = field(default_factory=set)
    domain: str | None = None
    range: str | None = None
    parent: str | None = None
    definition: str = ""


@dataclass
class Alignment:
    theta: float
    alpha: float
    embedder: str
    pairs: dict[str, dict[str, tuple[str, float, bool]]] = field(default_factory=dict)  # kind -> pred id -> (gold id, sim, inverse)

    def gold_of(self, kind: str, pred_id: str) -> str | None:
        m = self.pairs.get(kind, {}).get(pred_id)
        return m[0] if m else None

    def pred_of(self, kind: str, gold_id: str) -> str | None:
        return next((p for p, (g, _, _) in self.pairs.get(kind, {}).items() if g == gold_id), None)

    def inverse(self, pred_id: str) -> bool:
        m = self.pairs.get("relation", {}).get(pred_id)
        return bool(m and m[2])

    def to_dict(self) -> dict[str, Any]:
        return {"theta": self.theta, "alpha": self.alpha, "embedder": self.embedder,
                "pairs": {k: {p: {"gold": g, "sim": round(s, 4), "inverse": inv} for p, (g, s, inv) in v.items()}
                          for k, v in self.pairs.items()}}


def lexical(a: Element, b: Element, embedder: Any) -> float:
    la = [x.lstrip("~") for x in [a.label, *a.aliases]]
    lb = [x.lstrip("~") for x in [b.label, *b.aliases]]
    return max(max(0.0, cosine(embedder.embed(x), embedder.embed(y))) for x in la for y in lb)


def similarity(a: Element, b: Element, embedder: Any, alpha: float, allow_inverse: bool = False) -> tuple[float, bool]:
    lex = lexical(a, b, embedder)
    if not a.ext and not b.ext:
        return lex, False
    best, inv = alpha * lex + (1 - alpha) * jaccard(a.ext, b.ext), False
    if allow_inverse:
        rev = alpha * lex + (1 - alpha) * jaccard({(o, s) for s, o in a.ext}, b.ext)
        if rev > best:
            best, inv = rev, True
    return best, inv


def match(pred: list[Element], gold: list[Element], embedder: Any, theta: float, alpha: float,
          allow_inverse: bool = False) -> dict[str, tuple[str, float, bool]]:
    if not pred or not gold:
        return {}
    sims = np.zeros((len(pred), len(gold)))
    inv = np.zeros((len(pred), len(gold)), dtype=bool)
    for i, a in enumerate(pred):
        for j, b in enumerate(gold):
            sims[i, j], inv[i, j] = similarity(a, b, embedder, alpha, allow_inverse)
    weights = np.where(sims >= theta, sims, 0.0)
    rows, cols = linear_sum_assignment(-weights)
    return {pred[i].id: (gold[j].id, float(sims[i, j]), bool(inv[i, j])) for i, j in zip(rows, cols) if sims[i, j] >= theta}


def strict_match(pred: list[Element], gold: list[Element]) -> dict[str, str]:
    """Strict regime: normalised preferred-label equality."""
    by = {norm_label(g.label): g.id for g in gold}
    out: dict[str, str] = {}
    for p in pred:
        g = by.get(norm_label(p.label))
        if g and g not in out.values():
            out[p.id] = g
    return out


def link_entities(pred_mentions: list[dict[str, Any]], gold_mentions: list[dict[str, Any]],
                  pred_names: dict[str, str], gold_names: dict[str, str]) -> tuple[dict[str, str], list[tuple]]:
    """Link predicted to gold entities by mention-span overlap (token overlap >= 0.5), type-blind.

    Returns (pred entity -> gold entity by majority vote, matched mention pairs). Entities that never
    surface as a stored mention fall back to exact name equality."""
    by_doc: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for g in gold_mentions:
        by_doc[g["doc"]].append(g)
    votes: dict[str, Counter] = defaultdict(Counter)
    pairs = []
    for p in pred_mentions:
        best, best_ov = None, 0.0
        for g in by_doc.get(p["doc"], []):
            inter = min(p["end"], g["end"]) - max(p["start"], g["start"])
            if inter <= 0:
                continue
            ov = inter / max(p["end"] - p["start"], g["end"] - g["start"])
            if ov > best_ov:
                best, best_ov = g, ov
        if best is not None and best_ov >= 0.5:
            votes[p["entity"]][best["entity"]] += 1
            pairs.append((p, best, best_ov))
    link = {pe: c.most_common(1)[0][0] for pe, c in votes.items()}
    from ..extraction import name_key

    gold_by_name = {name_key(n): g for g, n in gold_names.items()}
    for pe, name in pred_names.items():
        if pe not in link and name_key(name) in gold_by_name:
            link[pe] = gold_by_name[name_key(name)]
    return link, pairs
