"""LLMs4OL 2025 Task C, taxonomy discovery (Babaei Giglou et al., ISWC 2025 challenge): given the types of an
ontology, find the parent-child (is-a) pairs. Licence of the challenge repository: MIT.

The gold pairs of the official test sets are held on the challenge server and are not public, so the official
test score cannot be computed offline. What is public is each ontology's training portion (types and pairs).
It is split here, by a hash of the pair, into a dev half for tuning and a held-out half that is scored once.
For a split, the system is given the types that occur in its pairs and must return pairs; the gold is every
known pair between two of those types. The metric is the challenge's: exact-match precision, recall and F1
over pairs. Scores are therefore on the challenge's ontologies and metric, but not on its hidden test pairs.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from typing import Any

from .. import metrics as M
from .common import fetch

BASE = "https://raw.githubusercontent.com/sciknoworg/LLMs4OL-Challenge/main/2025/TaskC-TaxonomyDiscovery"
LICENSE = "MIT (challenge repository)"
ONTOLOGIES = {"schemaorg": "SchemaOrg", "matonto": "MatOnto"}


def load(ont: str, split: str) -> tuple[list[str], set[tuple[str, str]]]:
    pairs = json.loads(fetch(f"llms4ol/{ont}_train_pairs.json", f"{BASE}/{ONTOLOGIES[ont]}/train/{ont}_train_pairs.json").read_text(encoding="utf-8"))
    allp = {(p["parent"], p["child"]) for p in pairs}
    half = {pc for pc in allp if (int(hashlib.sha256(f"{pc[0]}>{pc[1]}".encode()).hexdigest(), 16) % 2 == 0) == (split == "dev")}
    types = sorted({t for pc in half for t in pc})
    ts = set(types)
    return types, {pc for pc in allp if pc[0] in ts and pc[1] in ts}


def predict(backend: Any, types: list[str], samples: int = 3) -> tuple[set[tuple[str, str]], dict[str, Any]]:
    """The discovery loop's hierarchy step on a bare type list: several independent proposals, majority vote."""
    votes: Counter = Counter()
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(samples) as pool:
        answers = list(pool.map(lambda i: backend.propose_parents(types, i), range(samples)))
    for ans in answers:
        for child, parents in ans.items():
            for par in parents:
                if par != child:
                    votes[(par, child)] += 1
    need = samples // 2 + 1
    return {pc for pc, n in votes.items() if n >= need}, {"single_sample_pairs": [sum(len(v) for v in a.values()) for a in answers],
                                                           "agreement": round(sum(1 for n in votes.values() if n == samples) / max(1, len(votes)), 3)}


def score(pred: set[tuple[str, str]], gold: set[tuple[str, str]]) -> dict[str, Any]:
    out = M.prf(len(pred & gold), len(pred), len(gold))
    out["errors_sample"] = {"false_positive": sorted(pred - gold)[:25], "missed": sorted(gold - pred)[:25]}
    return out
