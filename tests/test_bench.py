"""Public benchmark adapters: scoring and report, offline (no downloads, no model calls)."""
import json
from pathlib import Path

from ontosvc.evals.bench import dialogre, llms4ol
from ontosvc.evals.bench.common import Pred, names_match, prf_counts
from ontosvc.evals.bench.report import REFERENCES, SOURCES, write_report


def _p(s, p, o):
    return Pred(s=[s], p=p, o=[o], status="asserted", confidence=0.9, state="auto")


def test_dialogre_score_closes_inverse_and_symmetric_relations():
    gold = {"d1": [{"x": "Speaker 1", "y": "Emma", "r": ["per:children"]}, {"x": "Emma", "y": "Speaker 1", "r": ["per:parents"]},
                   {"x": "Speaker 1", "y": "Speaker 2", "r": ["per:friends"]}, {"x": "Speaker 2", "y": "Speaker 1", "r": ["per:friends"]}]}
    preds = {"d1": [_p("Speaker 1", "per:children", "Emma"), _p("Speaker 2", "per:friends", "Speaker 1")]}
    s = dialogre.score(preds, gold)
    assert s["f1"] == 1.0 and s["n_gold"] == 4 and s["per_relation"]["per:parents"]["r"] == 1.0
    wrong = dialogre.score({"d1": [_p("Speaker 1", "per:siblings", "Emma")]}, gold)
    assert wrong["tp"] == 0 and wrong["errors_sample"]


def test_prf_counts_interval_and_name_matching():
    out = prf_counts([(2, 2, 4), (0, 1, 1), (3, 3, 3)])
    assert out["tp"] == 5 and out["n_docs"] == 3 and out["f1_ci95"][0] <= out["f1"] <= out["f1_ci95"][1]
    assert names_match(["The  Netherlands"], ["netherlands", "Holland"]) or names_match(["Holland"], ["netherlands", "Holland"])
    assert not names_match(["Belgium"], ["netherlands", "Holland"])


def test_llms4ol_pair_score():
    s = llms4ol.score({("thing", "place"), ("place", "city"), ("thing", "city")}, {("thing", "place"), ("place", "city")})
    assert s["tp"] == 2 and round(s["p"], 3) == 0.667 and s["r"] == 1.0 and s["errors_sample"]["false_positive"] == [("thing", "city")]


def test_every_reference_number_has_a_source():
    assert all(x["src"] in SOURCES and 0 < x["f1"] <= 1 for rows in REFERENCES.values() for x in rows)


def test_report_from_committed_results(tmp_path: Path):
    results = Path(__file__).parent.parent / "eval_results" / "bench"
    out = write_report(results, tmp_path / "bench.md")
    text = out.read_text(encoding="utf-8")
    assert "## Results at a glance" in text and "```mermaid" in text and "## Sources" in text
    names = {json.loads(f.read_text(encoding="utf-8")).get("benchmark") for f in results.glob("*-claude.json")}
    assert {"dialogre", "redocred", "text2kg", "llms4ol", "sgd"} <= names


def test_slim_drops_benchmark_text_but_keeps_scores():
    from ontosvc.evals.bench.common import slim

    res = {"scores": {"slot": {"induced": 12}, "errors_sample": [{"sent": "a sentence", "gold": [1]}] * 30, "evidence": {"judged": 3, "rows": [{"evidence": "quote: x", "fact": ["a", "b", "c"]}]}},
           "predictions": {"d1": []}, "induced": {"svc": {}}}
    out = slim(res)
    assert "predictions" not in out and "induced" not in out and out["scores"]["slot"]["induced"] == 12
    assert len(out["scores"]["errors_sample"]) == 12 and "sent" not in out["scores"]["errors_sample"][0]
    assert out["scores"]["evidence"]["judged"] == 3 and "evidence" not in out["scores"]["evidence"]["rows"][0]
