"""Second opinion on benchmark results from the judge model (a stronger model than the extractor).

Two questions per benchmark run, each on a fixed random sample:
- false positives: the benchmark counted these predictions as wrong. Reading the whole source, does it support
  them? A high share means the gold is incomplete or stricter than the text, not that the system invents facts.
- evidence: reading only what the system cited for a prediction (quote plus cited context lines), is the fact
  entailed? This is the tier 4 grounding check, on public data.
"""
from __future__ import annotations

import json
import random
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from ...backends.base import RawFact
from ...extraction import evidence_text
from . import dialogre, redocred
from .common import Pred, close_inverses, names_match


def _text(doc: Any) -> str:
    return "\n".join(f"{t['speaker']}: {t['text']}" for t in doc.turns) if doc.kind == "transcript" else doc.text


def audit(path: str | Path, backend: Any, n: int = 25, seed: int = 13) -> dict[str, Any]:
    res = json.loads(Path(path).read_text(encoding="utf-8"))
    name, split = res["benchmark"], res["split"]
    mod = {"dialogre": dialogre, "redocred": redocred}[name]
    n_docs = len(res["predictions"])
    docs, gold = mod.load(split, n_docs, res["seed"])
    assert {d.id for d in docs} == set(res["predictions"]), "result file and loader disagree on the sample"
    text = {d.id: _text(d) for d in docs}
    sch = mod.schema()
    label = {r["id"]: r["label"] for r in sch.relations}
    fps, allp = [], []
    for did, raw in res["predictions"].items():
        preds = [Pred(**p) for p in raw if p["status"] == "asserted"]
        for p in preds:
            allp.append((did, p))
            if name == "dialogre":
                pairs = [g for g in gold[did] if names_match(p.s, [g["x"]]) and names_match(p.o, [g["y"]])]
                if pairs and all(p.p not in g["r"] for g in pairs):
                    fps.append((did, p))
            else:
                ents, want = gold[did]["entities"], {tuple(t) for t in gold[did]["triples"]}
                hs = [i for i, e in enumerate(ents) if names_match(p.s, e)]
                ts = [i for i, e in enumerate(ents) if names_match(p.o, e)]
                closed = close_inverses([p], sch)
                if hs and ts and not any((h, q.p, t) in want for q in closed[:1] for h in hs for t in ts):
                    fps.append((did, p))
    rng = random.Random(seed)
    rng.shuffle(fps)
    rng.shuffle(allp)

    def fact(p: Pred) -> RawFact:
        return RawFact(subject=p.s[0], predicate=label[p.p], object=p.o[0] if p.o else "", status="asserted")

    def judge_fp(x: tuple[str, Pred]) -> dict[str, Any]:
        did, p = x
        ok, why = backend.judge_entailment(fact(p), "(the whole source document)\n" + text[did])
        return {"doc": did, "fact": [p.s[0], label[p.p], p.o[0] if p.o else ""], "supported_by_source": ok, "reason": why}

    def judge_ev(x: tuple[str, Pred]) -> dict[str, Any]:
        did, p = x
        ok, why = backend.judge_entailment(fact(p), evidence_text({"quote": p.quote, "context": p.context}))
        return {"doc": did, "fact": [p.s[0], label[p.p], p.o[0] if p.o else ""], "evidence": evidence_text({"quote": p.quote, "context": p.context}),
                "confidence": p.confidence, "entailed_by_cited_evidence": ok, "reason": why}

    with ThreadPoolExecutor(4) as pool:
        fp_rows = list(pool.map(judge_fp, fps[:n]))
        ev_rows = list(pool.map(judge_ev, allp[:n]))
    return {"benchmark": name, "setting": res.get("setting", ""), "split": split, "judge_model": backend.cfg.models["judge"],
            "false_positives": {"population": len(fps), "judged": len(fp_rows),
                                "supported_by_source": sum(r["supported_by_source"] for r in fp_rows), "rows": fp_rows},
            "evidence": {"population": len(allp), "judged": len(ev_rows),
                         "entailed_by_cited_evidence": sum(r["entailed_by_cited_evidence"] for r in ev_rows), "rows": ev_rows},
            "usage": backend.usage.model_dump()}
