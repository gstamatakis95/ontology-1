"""Metric definitions (docs/evaluation.md has the formulas). Pure functions, no pipeline imports."""
from __future__ import annotations

import itertools
import math
import random
from collections import Counter, defaultdict
from typing import Any, Callable, Hashable, Iterable

import numpy as np
from scipy.optimize import linear_sum_assignment


def prf(tp: float, n_pred: float, n_gold: float) -> dict[str, float]:
    p = tp / n_pred if n_pred else 0.0
    r = tp / n_gold if n_gold else 0.0
    return {"p": round(p, 4), "r": round(r, 4), "f1": round(2 * p * r / (p + r), 4) if p + r else 0.0,
            "tp": tp, "n_pred": n_pred, "n_gold": n_gold}


def hmean(a: float, b: float) -> float:
    return 2 * a * b / (a + b) if a + b else 0.0


# ---- hierarchy -----------------------------------------------------------------------------

def _closure(parent: dict[str, str | None]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    anc: dict[str, set[str]] = {}
    for c in parent:
        s, cur, seen = set(), parent.get(c), {c}
        while cur and cur not in seen:
            s.add(cur)
            seen.add(cur)
            cur = parent.get(cur)
        anc[c] = s
    desc: dict[str, set[str]] = defaultdict(set)
    for c, s in anc.items():
        for a in s:
            desc[a].add(c)
    return anc, desc


def taxonomic_f1(pred_parent: dict[str, str | None], gold_parent: dict[str, str | None],
                 m: dict[str, str]) -> dict[str, float]:
    """Dellschaft-Staab taxonomic precision/recall over the common semantic cotopy of matched classes."""
    if not m:
        return {"tp": 0.0, "tr": 0.0, "tf": 0.0}
    pa, pd = _closure(pred_parent)
    ga, gd = _closure(gold_parent)
    inv = {g: p for p, g in m.items()}
    tps, trs = [], []
    for p, g in m.items():
        csc_p = {m[x] for x in (pa.get(p, set()) | pd.get(p, set())) if x in m}  # mapped into gold ids
        csc_g = {x for x in (ga.get(g, set()) | gd.get(g, set())) if x in inv}
        common = len(csc_p & csc_g)
        tps.append(common / len(csc_p) if csc_p else 1.0)
        trs.append(common / len(csc_g) if csc_g else 1.0)
    tp, tr = sum(tps) / len(tps), sum(trs) / len(trs)
    return {"tp": round(tp, 4), "tr": round(tr, 4), "tf": round(hmean(tp, tr), 4)}


def edge_f1(pred_parent: dict[str, str | None], gold_parent: dict[str, str | None], m: dict[str, str]) -> dict[str, float]:
    pe = {(c, p) for c, p in pred_parent.items() if p}
    ge = {(c, p) for c, p in gold_parent.items() if p}
    tp = sum(1 for c, p in pe if (m.get(c), m.get(p)) in ge)
    return prf(tp, len(pe), len(ge))


def motif_distribution(parent: dict[str, str | None]) -> dict[str, float]:
    """Distribution of connected 3-node subgraphs of the hierarchy: chain, in-star (siblings), other."""
    children: dict[str, list[str]] = defaultdict(list)
    for c, p in parent.items():
        if p:
            children[p].append(c)
    chain = sum(1 for c, p in parent.items() if p and parent.get(p))
    star = sum(len(ch) * (len(ch) - 1) // 2 for ch in children.values())
    total = chain + star
    return {"chain": chain / total, "in_star": star / total} if total else {"chain": 0.0, "in_star": 0.0}


def motif_distance(pred_parent: dict[str, str | None], gold_parent: dict[str, str | None]) -> float:
    a, b = motif_distribution(pred_parent), motif_distribution(gold_parent)
    return round(0.5 * sum(abs(a[k] - b[k]) for k in a), 4)


def shape(parent: dict[str, str | None]) -> dict[str, float]:
    anc, _ = _closure(parent)
    kids = Counter(p for p in parent.values() if p)
    return {"mean_depth": round(float(np.mean([len(a) for a in anc.values()])) if anc else 0.0, 3),
            "mean_branching": round(float(np.mean(list(kids.values()))) if kids else 0.0, 3)}


# ---- clustering (entity resolution) ----------------------------------------------------------

def b_cubed(pred: dict[Hashable, Hashable], gold: dict[Hashable, Hashable]) -> dict[str, float]:
    """pred/gold map each mention to a cluster id. Mentions missing from pred count as singletons."""
    pc: dict[Hashable, set] = defaultdict(set)
    gc: dict[Hashable, set] = defaultdict(set)
    for m, g in gold.items():
        gc[g].add(m)
        pc[pred.get(m, ("_single", m))].add(m)
    ps, rs = [], []
    for m, g in gold.items():
        c = pc[pred.get(m, ("_single", m))]
        inter = len(c & gc[g])
        ps.append(inter / len(c))
        rs.append(inter / len(gc[g]))
    p, r = float(np.mean(ps)) if ps else 0.0, float(np.mean(rs)) if rs else 0.0
    return {"p": round(p, 4), "r": round(r, 4), "f1": round(hmean(p, r), 4)}


def muc(pred: dict[Hashable, Hashable], gold: dict[Hashable, Hashable]) -> dict[str, float]:
    def side(key: dict, resp: dict) -> float:
        cl: dict[Hashable, set] = defaultdict(set)
        for m, c in key.items():
            cl[c].add(m)
        num = den = 0
        for ms in cl.values():
            parts = {resp.get(m, ("_single", m)) for m in ms}
            num += len(ms) - len(parts)
            den += len(ms) - 1
        return num / den if den else 1.0

    full_pred = {m: pred.get(m, ("_single", m)) for m in gold}
    r, p = side(gold, full_pred), side(full_pred, gold)
    return {"p": round(p, 4), "r": round(r, 4), "f1": round(hmean(p, r), 4)}


def ceaf_e(pred: dict[Hashable, Hashable], gold: dict[Hashable, Hashable]) -> dict[str, float]:
    pc: dict[Hashable, set] = defaultdict(set)
    gc: dict[Hashable, set] = defaultdict(set)
    for m, g in gold.items():
        gc[g].add(m)
        pc[pred.get(m, ("_single", m))].add(m)
    P, G = list(pc.values()), list(gc.values())
    if not P or not G:
        return {"p": 0.0, "r": 0.0, "f1": 0.0}
    phi = np.array([[2 * len(a & b) / (len(a) + len(b)) for b in G] for a in P])
    rows, cols = linear_sum_assignment(-phi)
    score = float(phi[rows, cols].sum())
    p, r = score / len(P), score / len(G)
    return {"p": round(p, 4), "r": round(r, 4), "f1": round(hmean(p, r), 4)}


def conll(pred: dict[Hashable, Hashable], gold: dict[Hashable, Hashable]) -> dict[str, Any]:
    b, m, c = b_cubed(pred, gold), muc(pred, gold), ceaf_e(pred, gold)
    return {"b_cubed": b, "muc": m, "ceaf_e": c, "conll_f1": round((b["f1"] + m["f1"] + c["f1"]) / 3, 4)}


# ---- calibration and intervals ------------------------------------------------------------------

def ece(conf: Iterable[float], correct: Iterable[bool], bins: int = 10) -> dict[str, Any]:
    conf, correct = np.asarray(list(conf), dtype=float), np.asarray(list(correct), dtype=float)
    if len(conf) == 0:
        return {"ece": None, "bins": []}
    out, total = [], 0.0
    for b in range(bins):
        lo, hi = b / bins, (b + 1) / bins
        mask = (conf >= lo) & ((conf < hi) if b < bins - 1 else (conf <= hi))
        if mask.sum():
            acc, avg = float(correct[mask].mean()), float(conf[mask].mean())
            total += mask.sum() / len(conf) * abs(acc - avg)
            out.append({"lo": lo, "hi": hi, "n": int(mask.sum()), "confidence": round(avg, 4), "accuracy": round(acc, 4)})
    return {"ece": round(total, 4), "bins": out}


def wilson_lower(successes: int, n: int, z: float = 1.96) -> float | None:
    if n == 0:
        return None
    p = successes / n
    return round((p + z * z / (2 * n) - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n), 4)


def bootstrap_ci(per_doc: list[Any], stat: Callable[[list[Any]], float], n: int = 1000, seed: int = 13) -> list[float] | None:
    """95% interval by resampling documents, because errors cluster within a document."""
    if len(per_doc) < 2:
        return None
    rng = random.Random(seed)
    vals = sorted(stat([per_doc[rng.randrange(len(per_doc))] for _ in per_doc]) for _ in range(n))
    return [round(vals[int(0.025 * n)], 4), round(vals[int(0.975 * n) - 1], 4)]


def micro_f1(counts: list[tuple[float, float, float]]) -> float:
    tp, npred, ngold = (sum(c[i] for c in counts) for i in range(3))
    return prf(tp, npred, ngold)["f1"]


def paired_bootstrap(a: list[tuple[float, float, float]], b: list[tuple[float, float, float]], n: int = 1000,
                     seed: int = 13) -> float:
    """One-sided p-value for "candidate `a` is worse than baseline `b`" on micro-F1 over the same documents:
    the share of document resamples in which the candidate is not worse. Small means a real regression."""
    assert len(a) == len(b)
    rng = random.Random(seed)
    not_worse = 0
    for _ in range(n):
        idx = [rng.randrange(len(a)) for _ in a]
        if micro_f1([a[i] for i in idx]) >= micro_f1([b[i] for i in idx]):
            not_worse += 1
    return not_worse / n


def holm(pvals: dict[str, float], alpha: float = 0.05) -> dict[str, bool]:
    """Holm step-down: which hypotheses are rejected (significant regressions)."""
    order = sorted(pvals.items(), key=lambda kv: kv[1])
    out, m, stop = {}, len(order), False
    for i, (k, p) in enumerate(order):
        stop = stop or p > alpha / (m - i)
        out[k] = not stop
    return out


def jaccard_sets(sets: list[set]) -> float:
    pairs = list(itertools.combinations(sets, 2))
    if not pairs:
        return 1.0
    return round(float(np.mean([len(a & b) / len(a | b) if a | b else 1.0 for a, b in pairs])), 4)
