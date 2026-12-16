"""One entry point for a full evaluation: all five tiers, the release gates, ablations and the
regression test against a previous results file. Used by `ontosvc eval` and by CI."""
from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from ..backends.base import StepBackend
from ..discovery import Params
from . import harness as H
from . import metrics as M
from .reviewer_sim import run_review_sim

# The release gates of docs/02-evaluation-criteria.md (its table is the single source). All thresholds
# are that document's starting guesses. (name, tier, kind, path into the gate inputs, operator, threshold)
GATES: list[tuple[str, str, str, str, str, float]] = [
    ("T3 violations, end-to-end", "T3", "hard", "violations_e2e", "<=", 0),
    ("T3 violations, gold-schema", "T3", "hard", "violations_gold_schema", "<=", 0),
    ("Provenance precision", "T4", "hard", "provenance_precision", ">=", 0.95),
    ("Hallucination rate", "T4", "hard", "hallucination_rate", "<=", 0.02),
    ("Unrequested override of a human lock", "T3", "hard", "lock_overrides", "<=", 0),
    ("Fuzzy class F1 (end-to-end)", "T1", "floor", "class_f1_fuzzy", ">=", 0.70),
    ("Taxonomic F1", "T1", "floor", "taxonomic_f1", ">=", 0.60),
    ("Typed relation F1", "T1", "floor", "relation_f1_typed", ">=", 0.55),
    ("Competency-question coverage", "T1", "floor", "cq_coverage", ">=", 0.80),
    ("Seed stability, class Jaccard", "T5", "floor", "stability_class", ">=", 0.85),
    ("Seed stability, edge Jaccard", "T5", "floor", "stability_edge", ">=", 0.85),
    ("Strict triple F1, gold-schema", "T2", "floor", "triple_f1_gold_schema", ">=", 0.65),
    ("Entity linking NIL precision", "T2", "floor", "nil_precision", ">=", 0.90),
    ("B-cubed F1, entity resolution", "T2", "floor", "b_cubed_f1", ">=", 0.90),
    ("False-merge rate, high-stakes types", "T2", "floor", "false_merge_rate", "<", 0.01),
    ("Calibration error vs acceptance, after review (ECE, 10 bins)", "T5", "floor", "ece", "<=", 0.05),
    ("Precision of unflagged facts, Wilson 95% lower bound", "T5", "floor", "auto_commit_wilson", ">=", 0.95),
    ("Facts available without waiting for review", "T5", "floor", "available_share", ">=", 0.95),
    ("Precision of all available facts, before any review", "T5", "floor", "available_precision", ">=", 0.90),
    ("WEC@100 with review", "T5", "slo", "wec_at_100", "<=", 15),
    ("Schema churn per run", "T5", "slo", "schema_churn", "<=", 0.02),
]
HEADLINE_REGRESSION = ("class_f1_fuzzy", "taxonomic_f1", "relation_f1_typed", "cq_coverage", "triple_f1_gold_schema",
                       "b_cubed_f1", "nil_precision")


def gate_inputs(res: dict[str, Any]) -> dict[str, Any]:
    e, g, r, st = res["end_to_end"], res["gold_schema"], res["review_sim"], res["stability"]
    t1, t2 = e["t1_schema"], e["t2_instances"]
    return {
        "violations_e2e": e["t3_validity"]["total"], "violations_gold_schema": g["t3_validity"]["total"],
        "provenance_precision": t2["grounding"]["provenance_precision"],
        "hallucination_rate": t2["grounding"]["hallucination_rate"],
        "lock_overrides": r["headline"]["unrequested_lock_overrides"],
        "class_f1_fuzzy": t1["class"]["fuzzy"]["f1"], "taxonomic_f1": t1["taxonomy"]["tf"],
        "relation_f1_typed": t1["relation"]["typed"]["f1"], "cq_coverage": e["competency"]["coverage"],
        "stability_class": (st.get("resampled") or st)["class_jaccard"], "stability_edge": (st.get("resampled") or st)["edge_jaccard"],
        "stability_class_3_runs": st["class_jaccard"], "stability_edge_3_runs": st["edge_jaccard"],
        "triple_f1_gold_schema": g["t2_instances"]["triples"]["all"]["f1"],
        "nil_precision": t2.get("entity_linking", {}).get("nil", {}).get("p"),
        "b_cubed_f1": t2["entity_resolution"]["b_cubed"]["f1"],
        "false_merge_rate": t2["entity_resolution"]["false_merge_rate_high_stakes"],
        "ece": r["headline"]["ece_with_review"], "ece_prior_no_review": t2["confidence"]["calibration"]["ece"],
        "auto_commit_wilson": t2["confidence"]["auto_commit"]["wilson_lower_95"],
        "available_share": t2["confidence"]["available"]["share_of_all_facts"],
        "available_precision": t2["confidence"]["available"]["precision"],
        "wec_at_100": r["headline"]["wec_at_100_with_review"],
        "schema_churn": max(r["headline"]["schema_churn_half_to_full_corpus"], r["headline"]["schema_churn_after_review"]),
    }


def evaluate_gates(inputs: dict[str, Any]) -> list[dict[str, Any]]:
    ops = {"<=": lambda a, b: a <= b, ">=": lambda a, b: a >= b, "<": lambda a, b: a < b}
    out = []
    for name, tier, kind, key, op, thr in GATES:
        v = inputs.get(key)
        out.append({"gate": name, "tier": tier, "kind": kind, "metric": key, "value": v, "op": op, "threshold": thr,
                    "passed": None if v is None else bool(ops[op](v, thr))})
    return out


def _worst(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """A floor is checked on the worst of the runs (the eval doc's rule for nondeterministic backends)."""
    lower_better = {k for _, _, _, k, op, _ in GATES if op in ("<=", "<")}
    out: dict[str, Any] = {}
    for k in runs[0]:
        vals = [r[k] for r in runs if r[k] is not None]
        out[k] = None if not vals else (max(vals) if k in lower_better else min(vals))
    return out


def run_all(gold: H.Gold, backend_factory: Callable[[], StepBackend], cfg: H.EvalConfig, runs: int = 1,
            ablations: bool = True, log: Callable[[str], None] = print) -> dict[str, Any]:
    t0 = time.time()
    name = backend_factory().name
    per_run: list[dict[str, Any]] = []
    first: dict[str, Any] = {}
    for i in range(runs):
        log(f"[{gold.data['domain']}/{cfg.split}] run {i + 1}/{runs}: end-to-end")
        e = H.strip_private(H.run_end_to_end(gold, backend_factory, cfg))
        log("  gold-schema")
        g = H.strip_private(H.run_gold_schema(gold, backend_factory, cfg))
        log("  stability")
        st = H.run_stability(gold, backend_factory, cfg)
        log("  review simulation")
        r = run_review_sim(gold, backend_factory, cfg)
        res = {"end_to_end": e, "gold_schema": g, "stability": st, "review_sim": r}
        per_run.append(gate_inputs(res))
        if i == 0:
            first = res
    worst = _worst(per_run)
    out: dict[str, Any] = {"pins": H.pins(gold, cfg, name), "domain": gold.data["domain"], "split": cfg.split, **first,
                           "runs": per_run, "gate_inputs": worst, "gates": evaluate_gates(worst)}
    if ablations:
        log("  ablations")
        ab = {}
        e1 = H.run_end_to_end(gold, backend_factory, cfg, Params(max_passes=1))
        ab["discovery_single_pass"] = _brief(e1)
        e2 = H.run_end_to_end(gold, backend_factory, cfg, Params(min_pairs=2, min_docs=1))
        ab["discovery_low_support"] = _brief(e2)
        for thr in (0.6, 0.9):
            ab[f"commit_threshold_{thr}"] = _brief(H.run_end_to_end(gold, backend_factory, replace(cfg, commit_threshold=thr)))
        ab["baseline"] = _brief(first["end_to_end"])
        out["ablations"] = ab
    hard = [x for x in out["gates"] if x["kind"] == "hard"]
    out["summary"] = {"hard_gates_passed": all(x["passed"] for x in hard),
                      "gates_passed": sum(1 for x in out["gates"] if x["passed"]), "gates_total": len(out["gates"]),
                      "failed": [x["gate"] for x in out["gates"] if x["passed"] is False],
                      "seconds": round(time.time() - t0, 1),
                      "usage": first["end_to_end"].get("usage")}
    return out


def _brief(e: dict[str, Any]) -> dict[str, Any]:
    t1, t2 = e["t1_schema"], e["t2_instances"]
    return {"class_f1": t1["class"]["fuzzy"]["f1"], "relation_f1_typed": t1["relation"]["typed"]["f1"],
            "attribute_f1": t1["attribute"]["fuzzy"]["f1"], "taxonomic_f1": t1["taxonomy"]["tf"],
            "triple_f1": t2["triples"]["all"]["f1"], "triple_p": t2["triples"]["all"]["p"], "triple_r": t2["triples"]["all"]["r"],
            "auto_commit_n": t2["confidence"]["auto_commit"]["n"], "auto_commit_precision": t2["confidence"]["auto_commit"]["precision"],
            "review_queue_n": t2["confidence"]["review_queue"]["n"], "cq_coverage": e["competency"]["coverage"]}


def regression(candidate: dict[str, Any], baseline: dict[str, Any], n: int = 1000) -> dict[str, Any]:
    """Paired bootstrap over documents on the triple metrics, Holm-corrected; other headline metrics are
    single numbers per run, so they are compared directly and flagged on any drop larger than 0.01."""
    pvals: dict[str, float] = {}
    for setting in ("end_to_end", "gold_schema"):
        ca = {d["doc"]: d for d in candidate[setting]["t2_instances"]["per_doc"]}
        ba = {d["doc"]: d for d in baseline[setting]["t2_instances"]["per_doc"]}
        docs = sorted(set(ca) & set(ba))
        for kind in ("all", "rel", "attr"):
            if docs:
                pvals[f"{setting}.triple_f1.{kind}"] = M.paired_bootstrap([tuple(ca[d][kind]) for d in docs],
                                                                         [tuple(ba[d][kind]) for d in docs], n)
    sig = M.holm(pvals)
    drops = {}
    for k in HEADLINE_REGRESSION:
        a, b = candidate["gate_inputs"].get(k), baseline["gate_inputs"].get(k)
        if a is not None and b is not None:
            drops[k] = {"candidate": a, "baseline": b, "delta": round(a - b, 4), "regressed": a < b - 0.01}
    return {"paired_bootstrap_p": pvals, "significant_regression": sig, "headline": drops,
            "regressed": any(sig.values()) or any(v["regressed"] for v in drops.values()),
            "same_gold": candidate["pins"]["gold_version"] == baseline["pins"]["gold_version"]}


def save(res: dict[str, Any], path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    return path
