"""The benchmarks, how each is run, and the published numbers they are compared with."""
from __future__ import annotations

from typing import Any, Callable

from . import dialogre, llms4ol, redocred, sgd, text2kg
from .common import run_closed


def _dialogre(be: Any, split: str, n: int | None, seed: int, setting: str, log: Callable[[str], None]) -> dict[str, Any]:
    docs, gold = dialogre.load(split, n, seed, focus=setting == "standard")
    preds = run_closed(dialogre.schema(), docs, be, log=log)
    s = dialogre.score(preds, gold)
    return {"scores": s, "headline": {"f1": s["f1"], "p": s["p"], "r": s["r"], "docs": len(docs)},
            "predictions": {k: [p.__dict__ for p in v] for k, v in preds.items()}}


def _redocred(be: Any, split: str, n: int | None, seed: int, setting: str, log: Callable[[str], None]) -> dict[str, Any]:
    docs, gold = redocred.load("dev" if split == "dev" else "test", n, seed, focus=setting == "entities_given")
    preds = run_closed(redocred.schema(), docs, be, log=log)
    s = redocred.score(preds, gold)
    return {"scores": s, "headline": {"f1": s["f1"], "p": s["p"], "r": s["r"], "docs": len(docs)},
            "predictions": {k: [p.__dict__ for p in v] for k, v in preds.items()}}


def _text2kg(be: Any, split: str, n: int | None, seed: int, setting: str, log: Callable[[str], None]) -> dict[str, Any]:
    per, preds_all = {}, {}
    for ont, (docs, gold) in text2kg.load(split, n, seed).items():
        preds = run_closed(text2kg.schema(ont), docs, be, log=lambda s: None)
        per[ont] = {"strict": text2kg.score(preds, gold), "date_by_year": text2kg.score(preds, gold, relaxed=True)}
        preds_all.update({k: [p.__dict__ for p in v] for k, v in preds.items()})
        log(f"    {ont}: F1 {per[ont]['strict']['f1']} (dates by year {per[ont]['date_by_year']['f1']})")

    def avg(kind: str, m: str) -> float:
        vals = [v[kind][m] for v in per.values() if v[kind][m] is not None]
        return round(sum(vals) / len(vals), 4)

    head = {m: avg("strict", m) for m in ("p", "r", "f1", "ontology_conformance", "subject_hallucination", "object_hallucination")}
    head.update({"f1_dates_by_year": avg("date_by_year", "f1"), "sentences": sum(v["strict"]["n_sentences"] for v in per.values())})
    return {"scores": per, "headline": head, "predictions": preds_all}


def _llms4ol(be: Any, split: str, n: int | None, seed: int, setting: str, log: Callable[[str], None]) -> dict[str, Any]:
    per = {}
    for ont in llms4ol.ONTOLOGIES:
        types, gold = llms4ol.load(ont, "dev" if split == "dev" else "heldout")
        pred, info = llms4ol.predict(be, types)
        per[ont] = {**llms4ol.score(pred, gold), "types": len(types), **info}
        log(f"    {ont}: {len(types)} types, F1 {per[ont]['f1']} P {per[ont]['p']} R {per[ont]['r']}")
    return {"scores": per, "headline": {o: {"f1": v["f1"], "p": v["p"], "r": v["r"]} for o, v in per.items()}}


def _sgd(be: Any, split: str, n: int | None, seed: int, setting: str, log: Callable[[str], None]) -> dict[str, Any]:
    per, induced_all = {}, {}
    for service, d in sgd.load(split, n, seed).items():
        ind = sgd.induce(be, d["docs"], log)
        per[service] = {**sgd.score(ind, d["gold"]), "dialogues": len(d["docs"]), "ontology": ind["ontology"]}
        induced_all[service] = ind["slots"]
        log(f"    {service}: slot F1 {per[service]['slot']['f1']} (P {per[service]['slot']['p']} R {per[service]['slot']['r']}), value F1 {per[service]['value']['f1']}")

    def avg(kind: str, m: str) -> float:
        return round(sum(v[kind][m] for v in per.values()) / len(per), 4)

    return {"scores": per, "headline": {"slot_f1": avg("slot", "f1"), "slot_p": avg("slot", "p"), "slot_r": avg("slot", "r"),
                                        "value_f1": avg("value", "f1"), "services": list(per)}, "induced": induced_all}


BENCHMARKS: dict[str, dict[str, Any]] = {
    "dialogre": {"run": _dialogre, "settings": ["standard", "end_to_end"], "default_n": {"dev": 60, "test": None},
                 "license": dialogre.LICENSE},
    "redocred": {"run": _redocred, "settings": ["end_to_end", "entities_given"], "default_n": {"dev": 30, "test": 150},
                 "license": redocred.LICENSE},
    "text2kg": {"run": _text2kg, "settings": ["ontology_given"], "default_n": {"dev": 5, "test": 25}, "license": text2kg.LICENSE},
    "sgd": {"run": _sgd, "settings": ["schema_induction"], "default_n": {"dev": 25, "test": 25}, "license": sgd.LICENSE},
    "llms4ol": {"run": _llms4ol, "settings": ["types_given"], "default_n": {"dev": None, "test": None}, "license": llms4ol.LICENSE},
}
