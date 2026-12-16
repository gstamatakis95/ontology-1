"""Re-DocRED (Tan et al., EMNLP 2022): document-level relation extraction over Wikipedia abstracts, 96 relations.
The revision of DocRED that adds the missing triples, so precision is meaningful. Licence: MIT.

Two settings, both scored as strict triple F1 at entity level (a predicted argument must match one of the gold
entity's mentions; each gold triple counts once):
- end_to_end: the pipeline gets the text and the relation schema only (document-level triplet extraction);
- entities_given: the entity names are supplied, as in the standard DocRE task that supervised systems solve.
"""
from __future__ import annotations

import json
import re
from typing import Any

from .common import Doc, Pred, Schema, close_inverses, fetch, names_match, nk, prf_counts, stable_sample

URL = "https://raw.githubusercontent.com/tonytan48/Re-DocRED/main/data/{split}_revised.json"
REL_URL = "https://huggingface.co/datasets/thunlp/docred/resolve/main/data/rel_info.json.gz"
LICENSE = "MIT"
LITERAL = {"P569", "P570", "P571", "P576", "P577", "P580", "P582", "P585"}  # relations whose tail is a date in the data
INVERSE = {"P22": "P40", "P25": "P40", "P150": "P131", "P131": "P150", "P361": "P527", "P527": "P361", "P155": "P156",
           "P156": "P155", "P355": "P749", "P749": "P355", "P36": "P1376", "P1376": "P36", "P1365": "P1366",
           "P1366": "P1365", "P674": "P1441", "P1441": "P674", "P710": "P1344", "P1344": "P710"}
SYMMETRIC = {"P26", "P3373", "P190"}
NOTES = {  # Wikidata's own descriptions, for the labels that are not self-explanatory
    "P17": "The sovereign state the subject (a place, organization, event or work) is in or belongs to.",
    "P131": "The subject is located in this administrative unit (city in a state, state in a country).",
    "P150": "The subject is an administrative unit that directly contains this smaller unit.",
    "P27": "The country a person is a citizen of.", "P31": "The subject is one example of this class of things.",
    "P279": "Every instance of the subject is also an instance of this broader class.",
    "P361": "The subject is a part of this larger whole.", "P527": "The subject has this as one of its parts.",
    "P495": "The country where a creative work or product was made.", "P276": "The place where an event, object or organization is located.",
    "P1001": "The territory an institution, office or law has authority over.", "P176": "The company that makes the product.",
    "P580": "The date something began.", "P582": "The date something ended.", "P585": "The date on which an event took place.",
    "P571": "The date an organization, place or work was founded or created.", "P577": "The date a work was first published or released.",
    "P1344": "An event the subject took part in.", "P710": "A person, group or country that took part in the event.",
    "P1441": "The work in which the character or item appears.", "P674": "A character that appears in the work.",
    "P1376": "The country or region the subject is the capital of.", "P36": "The capital city of the subject.",
    "P155": "The item that comes immediately before the subject in a series.", "P156": "The item that comes immediately after the subject in a series.",
    "P1365": "The person or item the subject took over from.", "P1366": "The person or item that took over from the subject.",
    "P749": "The organization that owns or controls the subject organization.", "P355": "An organization owned or controlled by the subject.",
    "P3373": "The two people are brothers or sisters.", "P40": "The second person is a son or daughter of the first.",
    "P22": "The second person is the father of the first.", "P25": "The second person is the mother of the first.",
}
TYPES = {"PER": "person", "ORG": "organization", "LOC": "location", "TIME": "date or time", "NUM": "number", "MISC": "miscellaneous"}


def schema() -> Schema:
    rel = json.loads(fetch("redocred/rel_info.json", REL_URL, gunzip=True).read_text(encoding="utf-8"))
    classes = [{"id": "thing", "label": "thing", "definition": "Any entity."}]
    classes += [{"id": k, "label": v, "definition": d, "parent": "thing"} for (k, v), d in zip(TYPES.items(), (
        "A person.", "A company, institution, team, band or other organization.", "A place: country, region, city, building, natural feature.",
        "A date, year or period.", "A number or quantity.", "Anything else with a name: a work, event, award, language, product, species."))]
    rels = [{"id": pid, "label": lab, "definition": NOTES.get(pid, ""), "literal": pid in LITERAL, "inverse_of": INVERSE.get(pid),
             "symmetric": pid in SYMMETRIC} for pid, lab in rel.items()]
    return Schema(classes, rels, "thing")


def _detok(toks: list[str]) -> str:
    s = " ".join(toks)
    s = re.sub(r" ([,.;:!?%)\]])", r"\1", s)
    s = re.sub(r"([(\[$]) ", r"\1", s)
    return s.replace(" 's", "'s").replace(" n't", "n't").replace(" - ", "-")


def load(split: str, n: int | None = None, seed: int = 13, focus: bool = False) -> tuple[list[Doc], dict[str, Any]]:
    data = json.loads(fetch(f"redocred/{split}.json", URL.format(split=split)).read_text(encoding="utf-8"))
    docs, gold = [], {}
    for i, d in stable_sample(list(enumerate(data)), n, seed, lambda x: x[1]["title"]):
        did = f"redocred-{split}-{i}"
        ents = [sorted({m["name"] for m in v} | {_detok(m["name"].split()) for m in v}) for v in d["vertexSet"]]
        text = " ".join(_detok(s) for s in d["sents"])
        docs.append(Doc(did, "page", text=text, title="Encyclopedia abstract", focus=[max(e, key=len) for e in ents] if focus else []))
        gold[did] = {"entities": ents, "triples": sorted({(l["h"], l["r"], l["t"]) for l in d["labels"]})}
    return docs, gold


def score(preds: dict[str, list[Pred]], gold: dict[str, Any], min_conf: float = 0.0) -> dict[str, Any]:
    sch = schema()
    counts, per_rel, errors = [], {}, []
    for did, g in gold.items():
        ents, want = g["entities"], {tuple(t) for t in g["triples"]}
        hit: set[tuple] = set()
        miss: set[tuple] = set()
        for p in close_inverses([p for p in preds.get(did, []) if p.status == "asserted" and p.confidence >= min_conf], sch):
            hs = [i for i, e in enumerate(ents) if names_match(p.s, e)]
            ts = [i for i, e in enumerate(ents) if names_match(p.o, e)]
            ok = [(h, p.p, t) for h in hs for t in ts if (h, p.p, t) in want]
            if ok:
                hit.update(ok[:1])
            else:
                miss.add((nk(p.s[0]), p.p, nk(p.o[0]) if p.o else ""))
                if len(errors) < 40:
                    errors.append({"doc": did, "kind": "fp", "s": p.s[0], "p": p.p, "o": p.o[:1], "arguments_found": bool(hs and ts)})
        # an inferred inverse that is wrong is the same mistake as its source, counted once through the source
        counts.append((len(hit), len(hit) + len(miss), len(want)))
        for h, r, t in want:
            c = per_rel.setdefault(r, [0, 0, 0])
            c[2] += 1
            c[0] += (h, r, t) in hit
    out = prf_counts(counts)
    out["recall_per_relation"] = {r: round(c[0] / c[2], 3) for r, c in sorted(per_rel.items(), key=lambda kv: -kv[1][2])[:30]}
    out["errors_sample"] = errors
    return out
