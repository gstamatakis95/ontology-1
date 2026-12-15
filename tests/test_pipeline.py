"""The pipeline on the synthetic gold set: the invariants that must hold on every build."""
import pytest

from ontosvc.backends.heuristic import HeuristicBackend
from ontosvc.evals import gold as G
from ontosvc.evals import harness as H
from ontosvc.evals import run as R
from ontosvc.evals.reviewer_sim import run_review_sim


@pytest.fixture(scope="module")
def gold():
    return H.Gold(G.generate("saas_support", n_calls=24, n_briefs=8))


@pytest.fixture(scope="module")
def e2e(gold):
    return H.run_end_to_end(gold, HeuristicBackend, H.EvalConfig(split="test", bootstrap=50))


def test_gold_set_is_deterministic_and_tagged_spans_are_exact():
    a, b = G.generate("insurance_claims", n_calls=6, n_briefs=2), G.generate("insurance_claims", n_calls=6, n_briefs=2)
    assert a == b
    for d in a["documents"]:
        for p in d["pieces"]:
            for m in p["mentions"]:
                assert p["text"][m["start"]:m["end"]].strip(), d["id"]
            assert "{" not in p["text"]
    assert {d["split"] for d in a["documents"]} >= {"train", "test"}


def test_hard_gates_hold_end_to_end(e2e):
    assert e2e["t3_validity"]["total"] == 0
    g = e2e["t2_instances"]["grounding"]
    assert g["provenance_precision"] >= 0.95 and g["hallucination_rate"] <= 0.02
    assert e2e["t2_instances"]["entity_resolution"]["false_merge_rate_high_stakes"] == 0.0


def test_every_committed_fact_cites_a_span_that_exists(e2e):
    from ontosvc import store as S

    st = e2e["_store"]
    for a in st.rows(S.assertions, S.assertions.c.status == "committed"):
        ev = st.evidence_for(a["id"])
        assert ev, a["id"]
        for e in ev:
            body = st.get(S.documents, e["doc_id"])["body"]
            assert body[e["start"]:e["end"]] == e["quote"]


def test_schema_and_instance_quality_do_not_fall_below_the_floors(e2e):
    t1, t2 = e2e["t1_schema"], e2e["t2_instances"]
    assert t1["class"]["fuzzy"]["f1"] >= 0.70 and t1["taxonomy"]["tf"] >= 0.60 and t1["relation"]["typed"]["f1"] >= 0.55
    assert t2["entity_resolution"]["b_cubed"]["f1"] >= 0.90


def test_review_simulation_edits_are_durable_and_reduce_cost(gold):
    r = run_review_sim(gold, HeuristicBackend, H.EvalConfig(split="test", bootstrap=10), batches=3)["headline"]
    assert r["edit_durability"] == 1.0 and r["unrequested_lock_overrides"] == 0
    assert r["repeat_error_rate"] == 0.0
    assert r["wec_at_100_with_review"] <= r["wec_at_100_no_human"]


def test_gates_and_regression_plumbing(gold, e2e):
    cfg = H.EvalConfig(split="test", bootstrap=20, stability_runs=2)
    res = R.run_all(gold, HeuristicBackend, cfg, ablations=False, log=lambda s: None)
    assert len(res["gates"]) == len(R.GATES) and res["summary"]["hard_gates_passed"]
    reg = R.regression(res, res, n=50)
    assert not reg["regressed"] and reg["same_gold"]
    worse = {**res, "gate_inputs": {**res["gate_inputs"], "class_f1_fuzzy": res["gate_inputs"]["class_f1_fuzzy"] - 0.2}}
    assert R.regression(worse, res, n=50)["regressed"]
