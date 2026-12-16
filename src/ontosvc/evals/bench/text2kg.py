"""Text2KGBench, DBpedia-WebNLG part (Mihindukulasooriya et al., ISWC 2023): ontology-driven triple extraction
from sentences, 19 small ontologies, with complete gold triples per sentence. Licence: benchmark CC BY 4.0, the
WebNLG source it derives from is CC BY-NC-SA 4.0 (non-commercial).

The Wikidata-TekGen half of the benchmark is not used: its gold comes from distant supervision, so a sentence
often carries one of the several triples it states, and a subject that the sentence does not name.

Scored as in the benchmark: triples are compared as normalised strings, precision, recall and F1 are computed per
sentence and averaged per ontology, then over ontologies. Ontology conformance is the share of predicted relations
that are in the ontology, and subject/object hallucination the share of predicted arguments absent from the sentence.
"""
from __future__ import annotations

import json
import re
from typing import Any

from ...text import norm_label
from .common import Doc, Pred, Schema, fetch, nk, stable_sample

BASE = "https://raw.githubusercontent.com/cenguix/Text2KGBench/main/data/dbpedia_webnlg"
LICENSE = "CC BY 4.0 (benchmark), WebNLG source CC BY-NC-SA 4.0"
ONTOLOGIES = [f"{i + 1}_{n}" for i, n in enumerate(
    "university musicalwork airport building athlete politician company celestialbody astronaut comicscharacter "
    "meanoftransportation monument food writtenwork sportsteam city artist scientist film".split())]


def schema(ont: str) -> Schema:
    o = json.loads(fetch(f"webnlg/{ont}_ontology.json", f"{BASE}/ontologies/{ont}_ontology.json").read_text(encoding="utf-8"))
    classes = [{"id": "thing", "label": "thing", "definition": "Any entity or value."}]
    seen = set()
    for c in o["concepts"]:
        if c["qid"] not in seen and c["label"].lower() != "thing":
            seen.add(c["qid"])
            classes.append({"id": "c_" + c["qid"], "label": c["label"], "definition": "", "parent": "thing"})
    rels, labels = [], set()
    for r in o["relations"]:
        if norm_label(r["label"]) in labels:  # "award" and "awards" are one relation to the service: scored as one
            continue
        labels.add(norm_label(r["label"]))
        # domain and range are advisory in this benchmark (a "city" may be given as a string): any argument is allowed
        rels.append({"id": r["label"], "label": r["label"], "definition": "", "literal": True})
    return Schema(classes, rels, "thing")


def load(split: str, n_per_ontology: int | None, seed: int = 13) -> dict[str, tuple[list[Doc], dict[str, Any]]]:
    """dev is drawn from the benchmark's train files, test from its test files and their ground truth."""
    out = {}
    for ont in ONTOLOGIES:
        if split == "test":
            gt = fetch(f"webnlg/ont_{ont}_ground_truth.jsonl", f"{BASE}/ground_truth/ont_{ont}_ground_truth.jsonl")
        else:
            gt = fetch(f"webnlg/ont_{ont}_train.jsonl", f"{BASE}/train/ont_{ont}_train.jsonl")
        rows = [json.loads(l) for l in gt.read_text(encoding="utf-8").splitlines() if l.strip()]
        rows = stable_sample(rows, n_per_ontology, seed, lambda r: r["id"])
        docs = [Doc(r["id"], "page", text=r["sent"], title="Sentence") for r in rows]
        gold = {r["id"]: {"sent": r["sent"], "triples": [[t["sub"], t["rel"], t["obj"]] for t in r["triples"]]} for r in rows}
        out[ont] = (docs, gold)
    return out


_YEAR = re.compile(r"^(?:01 January |00 \w+ )?(\d{4})$")


def _key(s: str, r: str, o: str, relaxed: bool) -> tuple[str, str, str]:
    if relaxed:
        m, m2 = re.search(r"(\d{4})", o), re.fullmatch(r"\d{1,2} \w+ \d{4}|\d{4}(-\d\d){0,2}", o.strip())
        if m and m2:
            o = m.group(1)  # a date object is compared by its year
    return nk(s), nk(norm_label(r)), nk(o)


def score(preds: dict[str, list[Pred]], gold: dict[str, Any], relaxed: bool = False) -> dict[str, Any]:
    ps, rs, fs = [], [], []
    n_pred = conform = s_hall = o_hall = 0
    errors = []
    for did, g in gold.items():
        want = {_key(*t, relaxed) for t in g["triples"]}
        got = set()
        sent = nk(g["sent"])
        for p in preds.get(did, []):
            if p.status != "asserted":
                continue
            keys = {_key(s, p.p, o, relaxed) for s in p.s for o in p.o}
            k = next((k for k in keys if k in want), sorted(keys)[0] if keys else None)
            if k is None or k in got:
                continue
            got.add(k)
            n_pred += 1
            conform += 1  # the closed-schema pipeline can only emit relations of the ontology
            s_hall += not any(nk(s) in sent for s in p.s)
            o_hall += not any(nk(o) in sent for o in p.o)
        tp = len(got & want)
        pr = tp / len(got) if got else 0.0
        rc = tp / len(want) if want else 0.0
        ps.append(pr)
        rs.append(rc)
        fs.append(2 * pr * rc / (pr + rc) if pr + rc else 0.0)
        if got != want and len(errors) < 12:
            errors.append({"sent": g["sent"][:200], "gold": sorted(want), "pred": sorted(got)})
    n = max(1, len(gold))
    return {"p": round(sum(ps) / n, 4), "r": round(sum(rs) / n, 4), "f1": round(sum(fs) / n, 4), "n_sentences": len(gold),
            "ontology_conformance": round(conform / n_pred, 4) if n_pred else None,
            "subject_hallucination": round(s_hall / n_pred, 4) if n_pred else None,
            "object_hallucination": round(o_hall / n_pred, 4) if n_pred else None, "errors_sample": errors}
