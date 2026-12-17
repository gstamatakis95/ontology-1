"""Does the active review order earn its keep? An offline experiment on synthetic gold, no model calls.

A world is one synthetic corpus read by the agents. The gold answers say which extracted facts a careful
reviewer would keep. A simulated reviewer then works through a queue, a few facts at a time, and we count how
fast each ordering finds the wrong facts and how well the service's confidence fits the facts nobody has
looked at yet.

Two kinds of world:
  natural  the rule-based extractor as it is. Its mistakes are few and systematic (a wording it always misreads).
  noisy    the same extractor behind a wrapper that corrupts some facts on purpose (wrong object, wrong value,
           wrong status), more often for some wordings than others, while leaving its stated confidence almost
           untouched. This stands in for a model that is confidently wrong in patches. The pattern is planted
           by this file, so these worlds show whether the learner can find structure that exists, not how much
           structure real data has.

Orderings compared:
  random       no ordering
  confidence   least confident first, by the out-of-the-box confidence (never updated)
  queue_v1     the fixed formula of the team queue before this change (uncertainty, impact, risk)
  active       this change: learn from each batch of verdicts, re-score, re-order
  active_fix   ablation: active without the "what would this teach" part
  learned_conf ablation: least confident first by the learned confidence, nothing else
"""
from __future__ import annotations

import hashlib
import json
import random
from collections import defaultdict
from pathlib import Path
from typing import Any

from .. import active as A
from .. import store as S
from ..backends.base import Extraction
from ..backends.heuristic import HeuristicBackend
from ..text import HashEmbedder
from . import gold as G
from . import harness as H
from . import reviewer_sim as RS

DEV_SEEDS, TEST_SEEDS = (7, 8, 9), (11, 12, 13, 14, 15)
DOMAINS = ("saas_support", "insurance_claims")
BATCH = 10
BUDGETS = (0.1, 0.2, 0.3)


def _u(*parts: Any) -> float:
    return int(hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:12], 16) / 16 ** 12


class NoisyBackend(HeuristicBackend):
    """The rule-based extractor, made to be wrong in patches.

    A fact is corrupted with probability `base`, times `hard_mult` when the first word of its predicate falls in
    the (seed-dependent) fifth of words chosen as hard, times `hedged_mult` when it is not a plain assertion. A
    corrupted relation points at another entity mentioned nearby; a corrupted value is changed; otherwise the
    status is flipped. The stated confidence drops by 0.15 for a third of the corrupted facts and stays as it
    was for the rest, so confidence is a weak signal, as it is for a language model."""
    name = "heuristic+noise"

    def __init__(self, seed: int = 0, base: float = 0.04, hard_mult: float = 9.0, hedged_mult: float = 3.0):
        super().__init__()
        self.seed, self.base, self.hard_mult, self.hedged_mult = seed, base, hard_mult, hedged_mult

    def hard(self, predicate: str) -> bool:
        word = (predicate.split() or [""])[0].lower()[:5]
        return _u(self.seed, "hard", word) < 0.2

    def extract(self, chunk: Any, schema: Any, context: dict[str, Any]) -> Extraction:
        out = super().extract(chunk, schema, context)
        names = [m.text for m in out.mentions if not m.pronoun]
        for f in out.facts:
            rate = self.base * (self.hard_mult if self.hard(f.predicate) else 1.0) * (self.hedged_mult if f.status != "asserted" else 1.0)
            if _u(self.seed, "hit", f.quote, f.predicate, f.object or f.value) >= rate:
                continue
            rng = random.Random(f"{self.seed}|{f.quote}|{f.predicate}")
            others = sorted({n for n in names if n not in (f.subject, f.object)})
            how = rng.random()
            if f.object is not None and others and how < 0.7:
                f.object = rng.choice(others)
                f.object_type = None
            elif f.value is not None and any(ch.isdigit() for ch in f.value) and how < 0.7:
                digits = [i for i, ch in enumerate(f.value) if ch.isdigit()]
                i = rng.choice(digits)
                f.value = f.value[:i] + str((int(f.value[i]) + rng.randint(1, 8)) % 10) + f.value[i + 1:]
            else:
                f.status = "negated" if f.status == "asserted" else "asserted"
            if rng.random() < 0.33:
                f.confidence = max(0.3, f.confidence - 0.15)
        return out


def oracle(store: Any, gold: H.Gold, located: dict[str, dict[str, Any]]) -> dict[str, bool]:
    """What a reviewer who knows the gold answers would say about every extracted fact: keep it or not."""
    facts = RS._state(store, gold, located, H.EvalConfig(), HashEmbedder())
    truth: dict[tuple, set[str]] = defaultdict(set)
    for v in located.values():
        for f in v["facts"]:
            truth[(f["s"], f["p"], f["o"])].add(f["status"])
    out = {}
    for a in store.rows(S.assertions):
        p = facts.get(a["id"])
        out[a["id"]] = bool(p) and p["status"] in truth.get((p["s"], p["p"], p["o"]), ())
    return out


def build_world(domain: str, seed: int, noisy: bool) -> dict[str, Any]:
    """Read one synthetic corpus with the agents and return one row per extracted fact, with the gold verdict."""
    from ..service import Service
    from ..store import Store
    from ..team import Team

    gold = H.Gold(G.generate(domain, seed))
    be = NoisyBackend(seed) if noisy else HeuristicBackend()
    svc = Service(Store(), be)
    located = H.ingest_gold(svc.store, gold, gold.data["documents"])
    for kind in ("discovery", "population"):
        svc.run(kind)
    verdict = oracle(svc.store, gold, located)
    queue = Team(svc).work_queue("eval", kind="fact", limit=10 ** 6, order="classic")["items"]
    v1 = {i["id"]: i for i in queue}
    ents = {e["id"]: e for e in svc.store.rows(S.entities)}
    clash = A.clashing(svc.store.rows(S.assertions, S.assertions.c.status.in_(A.LIVE)), svc.store.ontology())
    rows = []
    for a in svc.store.rows(S.assertions):
        if a["origin"] != "agent" or a["status"] not in A.LIVE or a["id"] not in v1:
            continue
        ok = verdict[a["id"]]
        e = ents.get(a["subject_id"])
        q = v1[a["id"]]
        rows.append({"id": a["id"], "features": a["features"] or {}, "property_id": a["property_id"], "assertion_status": a["assertion_status"],
                     "class_id": e["class_id"] if e else None, "clash": a["id"] in clash, "impact": q["parts"]["impact"], "risk": q["parts"]["risk"],
                     "v1": q["score"], "conf0": a["confidence"], "ok": ok})
    rows.sort(key=lambda r: r["id"])
    return {"domain": domain, "seed": seed, "noisy": noisy, "rows": rows}


def cached_world(domain: str, seed: int, noisy: bool, cache: Path | None) -> dict[str, Any]:
    f = cache / f"{domain}-{seed}-{'noisy' if noisy else 'natural'}.json" if cache else None
    if f and f.exists():
        return json.loads(f.read_text())
    w = build_world(domain, seed, noisy)
    if f:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(w))
    return w


# ---- one review session ---------------------------------------------------------------------------------------
def session(rows: list[dict[str, Any]], strategy: str, budget: int, seed: int = 0, weights: A.Weights | None = None,
            batch: int = BATCH) -> dict[str, Any]:
    """Review `budget` facts in the order the strategy gives. Returns the order and, at the end, the confidence
    the service would show for every fact still unchecked."""
    rng = random.Random(f"{strategy}|{seed}")
    by_id = {r["id"]: r for r in rows}
    order: list[str] = []
    if strategy == "random":
        ids = [r["id"] for r in rows]
        rng.shuffle(ids)
        order = ids[:budget]
    elif strategy in ("confidence", "queue_v1"):
        tie = {r["id"]: rng.random() for r in rows}
        key = (lambda r: (r["conf0"], tie[r["id"]])) if strategy == "confidence" else (lambda r: (-r["v1"], tie[r["id"]]))
        order = [r["id"] for r in sorted(rows, key=key)][:budget]
    else:
        wts = weights or A.Weights()
        if strategy == "active_fix":
            wts = A.Weights(fix=wts.fix + wts.learn, learn=0.0, risk=wts.risk, impact_floor=wts.impact_floor, learn_scale=wts.learn_scale)
        elif strategy == "learned_conf":
            wts = A.Weights(fix=1.0, learn=0.0, risk=0.0, impact_floor=1.0)
        done: set[str] = set()
        while len(order) < budget and len(done) < len(rows):
            model = A.Learner.fit([(by_id[i], by_id[i]["ok"]) for i in order], rows, A.spot_sample(by_id, set(order)))
            pool = [r for r in rows if r["id"] not in done]
            pick = [s["id"] for s in A.acquisition(model, pool, wts, greedy=batch)[:min(batch, budget - len(order))]]
            order += pick
            done.update(pick)
    seen = set(order)
    left = [r for r in rows if r["id"] not in seen]
    # a random order is a fair sample throughout; any other order is fair only as far as its spot checks reach
    learned = A.Learner.fit([(by_id[i], by_id[i]["ok"]) for i in order], rows, seen if strategy == "random" else A.spot_sample(by_id, seen))
    p_learned = [float(x) for x in learned.predict(left)[0]] if left else []
    return {"order": order, "left": left, "p_static": [r["conf0"] for r in left], "p_learned": p_learned}


def measure(rows: list[dict[str, Any]], s: dict[str, Any], learns: bool) -> dict[str, Any]:
    by_id = {r["id"]: r for r in rows}
    wrong = sum(1 for r in rows if not r["ok"])
    found = sum(1 for i in s["order"] if not by_id[i]["ok"])
    p = s["p_learned"] if learns else s["p_static"]
    y = [r["ok"] for r in s["left"]]
    return {"reviewed": len(s["order"]), "wrong": wrong, "found": found, "left_wrong": wrong - found,
            "brier": A.brier(p, y), "ece": A.ece(p, y), "auroc": A.auroc(p, y),
            "est_left_wrong": round(sum(1 - x for x in p), 2)}


LEARNS = {"random": False, "confidence": False, "queue_v1": False, "active": True, "active_fix": True, "learned_conf": True, "random+learner": True}


def run_world(world: dict[str, Any], strategies: tuple[str, ...], weights: A.Weights | None = None, repeats: int = 5) -> dict[str, Any]:
    rows = world["rows"]
    n = len(rows)
    out: dict[str, Any] = {"domain": world["domain"], "seed": world["seed"], "noisy": world["noisy"], "facts": n,
                           "wrong": sum(1 for r in rows if not r["ok"]), "strategies": {}}
    for st in strategies:
        base = "random" if st == "random+learner" else st
        reps = repeats if base in ("random", "confidence", "queue_v1") else 1
        per: dict[str, list[dict[str, Any]]] = defaultdict(list)
        curve_acc = None
        for rep in range(reps):
            full = session(rows, base, max(1, round(max(BUDGETS) * n)), rep, weights)
            by_id = {r["id"]: r for r in rows}
            hits, c = [], 0
            for i in full["order"]:
                c += 0 if by_id[i]["ok"] else 1
                hits.append(c)
            curve_acc = hits if curve_acc is None else [a + b for a, b in zip(curve_acc, hits)]
            for b in BUDGETS:
                k = max(1, round(b * n))
                part = full if b == max(BUDGETS) else session(rows, base, k, rep, weights)
                per[str(b)].append(measure(rows, part, LEARNS[st]))
        agg = {}
        for b, ms in per.items():
            agg[b] = {k: (round(sum(m[k] for m in ms) / len(ms), 4) if all(m[k] is not None for m in ms) else None) for k in ms[0]}
        out["strategies"][st] = {"at": agg, "curve": [round(x / reps, 2) for x in (curve_acc or [])]}
    return out


def summarise(worlds: list[dict[str, Any]], strategies: tuple[str, ...]) -> dict[str, Any]:
    """Pool the worlds: errors found over errors present, and the mean of the per-world calibration numbers."""
    out: dict[str, Any] = {}
    for st in strategies:
        out[st] = {}
        for b in (str(x) for x in BUDGETS):
            ms = [w["strategies"][st]["at"][b] for w in worlds if w["wrong"]]
            wrong = sum(m["wrong"] for m in ms)

            def mean(k: str) -> float | None:
                vals = [m[k] for m in ms if m[k] is not None]
                return round(sum(vals) / len(vals), 4) if vals else None

            out[st][b] = {"found_share": round(sum(m["found"] for m in ms) / wrong, 4) if wrong else None,
                          "hit_rate": round(sum(m["found"] for m in ms) / max(1, sum(m["reviewed"] for m in ms)), 4),
                          "brier_left": mean("brier"), "ece_left": mean("ece"), "auroc_left": mean("auroc"),
                          "count_error": round(sum(abs(m["est_left_wrong"] - m["left_wrong"]) for m in ms) / max(1, len(ms)), 2)}
    return out


STRATEGIES = ("random", "confidence", "queue_v1", "active", "active_fix", "learned_conf", "random+learner")
GATES = [
    ("A1", "natural worlds: wrong facts found after reviewing 20%, active over queue_v1", "natural", lambda s: s["active"]["0.2"]["found_share"] / max(1e-9, s["queue_v1"]["0.2"]["found_share"]), ">=", 1.5),
    ("A2", "noisy worlds: wrong facts found after reviewing 20%, active over queue_v1", "noisy", lambda s: s["active"]["0.2"]["found_share"] / max(1e-9, s["queue_v1"]["0.2"]["found_share"]), ">=", 1.1),
    ("A3", "noisy worlds: active finds at least as many as least-confident-first after 20%", "noisy", lambda s: s["active"]["0.2"]["found_share"] - s["confidence"]["0.2"]["found_share"], ">=", 0.0),
    ("A4", "noisy worlds: calibration error (ECE) of the confidence on facts still unchecked after 20%, active", "noisy", lambda s: s["active"]["0.2"]["ece_left"], "<=", 0.05),
    ("A5", "noisy worlds: that ECE is no worse than out of the box on what queue_v1 leaves unchecked", "noisy", lambda s: s["queue_v1"]["0.2"]["ece_left"] - s["active"]["0.2"]["ece_left"], ">=", 0.0),
    ("A6", "noisy worlds: Brier score on facts still unchecked after 20% is lower with active than with queue_v1", "noisy", lambda s: s["queue_v1"]["0.2"]["brier_left"] - s["active"]["0.2"]["brier_left"], ">", 0.0),
    ("A7", "noisy worlds: on the same random 20%, learning lowers the Brier score of the other 80%", "noisy", lambda s: s["random"]["0.2"]["brier_left"] - s["random+learner"]["0.2"]["brier_left"], ">", 0.0),
    ("A8", "noisy worlds: the estimate of wrong facts still unchecked is off by no more than out of the box", "noisy", lambda s: s["queue_v1"]["0.2"]["count_error"] - s["active"]["0.2"]["count_error"], ">=", 0.0),
]


def run(seeds: tuple[int, ...] = TEST_SEEDS, cache: Path | None = None, weights: A.Weights | None = None,
        strategies: tuple[str, ...] = STRATEGIES) -> dict[str, Any]:
    worlds = [run_world(cached_world(d, s, noisy, cache), strategies, weights) for noisy in (False, True) for d in DOMAINS for s in seeds]
    res: dict[str, Any] = {"seeds": list(seeds), "batch": BATCH, "budgets": list(BUDGETS), "weights": vars(weights or A.Weights()),
                           "precision": A.PRECISION, "worlds": worlds,
                           "summary": {"natural": summarise([w for w in worlds if not w["noisy"]], strategies),
                                       "noisy": summarise([w for w in worlds if w["noisy"]], strategies)}}
    gates = []
    for gid, text, part, fn, op, thr in GATES:
        try:
            v = float(fn(res["summary"][part]))
        except (KeyError, TypeError, ZeroDivisionError):
            v = float("nan")
        ok = (v >= thr if op == ">=" else v <= thr if op == "<=" else v > thr) if v == v else False
        gates.append({"id": gid, "gate": text, "value": round(v, 4) if v == v else None, "threshold": f"{op} {thr}", "passed": ok})
    res["gates"] = gates
    return res


NAMES = {"random": "Random", "confidence": "Least confident first", "queue_v1": "Fixed queue (before)", "active": "Active (this change)",
         "active_fix": "Active without the learn part", "learned_conf": "Learned confidence only", "random+learner": "Random order, learned confidence"}


def markdown(res: dict[str, Any]) -> str:
    lines = [f"Active review order, seeds {res['seeds']}, batches of {res['batch']}", ""]
    for part in ("natural", "noisy"):
        ws = [w for w in res["worlds"] if w["noisy"] == (part == "noisy")]
        lines += [f"{part} worlds: {len(ws)} corpora, {sum(w['facts'] for w in ws)} facts, {sum(w['wrong'] for w in ws)} wrong", "",
                  "| Order | Found at 10% | Found at 20% | Found at 30% | ECE of the rest at 20% | Brier of the rest at 20% | Count error at 20% |", "|---|---|---|---|---|---|---|"]
        for st, v in res["summary"][part].items():
            lines.append(f"| {NAMES.get(st, st)} | " + " | ".join(f"{v[b]['found_share']:.0%}" for b in ("0.1", "0.2", "0.3")) +
                         f" | {v['0.2']['ece_left']:.3f} | {v['0.2']['brier_left']:.3f} | {v['0.2']['count_error']:.1f} |")
        lines.append("")
    lines += ["| Gate | Value | Threshold | |", "|---|---|---|---|"]
    lines += [f"| {g['id']} {g['gate']} | {g['value']} | {g['threshold']} | {'pass' if g['passed'] else 'FAIL'} |" for g in res["gates"]]
    return "\n".join(lines)
