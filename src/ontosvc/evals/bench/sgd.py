"""Schema-Guided Dialogue (Rastogi et al., AAAI 2020): task-oriented dialogues with a gold slot schema per service
and turn-level slot values. Licence: CC BY-SA 4.0.

Used for slot schema induction, the closest public proxy for this service's main job: read conversations with no
schema, induce one (classes and properties), and fill it. The whole pipeline runs open-schema: discovery over the
dialogues of one service, every proposal applied without review, then population over the same dialogues.

Scoring follows the slot schema induction literature (induced slots are aligned to gold slots by their values):
- an induced slot is a discovered property (its values per dialogue) or a discovered class (its instances);
- it is mapped to the gold slot that most of its values belong to, and counts as correct when at least half of
  its values are values of that gold slot in the same dialogue;
- slot precision is the share of induced slots that are correct, slot recall the share of gold slots (those with
  a value in the sampled dialogues) that some correct induced slot maps to;
- value precision and recall are over (dialogue, gold slot, value) through that mapping.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from typing import Any, Callable

from ... import store as S
from ...discovery import Discovery
from ...ingest import ingest, parse_transcript_json
from ...population import PopParams, Population
from ...review import Review
from ...store import Store
from .. import metrics as M
from .common import fetch, nk, stable_sample

BASE = "https://raw.githubusercontent.com/google-research-datasets/dstc8-schema-guided-dialogue/master"
LICENSE = "CC BY-SA 4.0"
# service -> (dataset split, dialogue file): single-service dialogues only
SERVICES = {"dev": {"Restaurants_2": ("dev", "001")},
            "test": {"Hotels_4": ("test", "001"), "Buses_3": ("test", "004"), "Homes_2": ("test", "007")}}


def load(split: str, n: int | None, seed: int = 13) -> dict[str, dict[str, Any]]:
    out = {}
    for service, (ds, f) in SERVICES[split].items():
        data = json.loads(fetch(f"sgd/{ds}_dialogues_{f}.json", f"{BASE}/{ds}/dialogues_{f}.json").read_text(encoding="utf-8"))
        schema = {s["service_name"]: s for s in json.loads(fetch(f"sgd/{ds}_schema.json", f"{BASE}/{ds}/schema.json").read_text(encoding="utf-8"))}
        dialogs = stable_sample([d for d in data if d["services"] == [service]], n, seed, lambda d: d["dialogue_id"])
        docs, gold = [], defaultdict(lambda: defaultdict(set))
        for d in dialogs:
            did = "sgd-" + d["dialogue_id"]
            docs.append({"id": did, "title": f"Call {d['dialogue_id']}",
                         "turns": [{"speaker": "Customer" if t["speaker"] == "USER" else "Agent", "text": t["utterance"]} for t in d["turns"]]})
            for t in d["turns"]:
                for fr in t["frames"]:
                    for a in fr.get("actions", []):
                        if a["slot"] and a["slot"] not in ("intent", "count") and a["act"] not in ("REQUEST",):
                            gold[a["slot"]][did].update(v for v in a["values"] + a.get("canonical_values", []) if v)
                    for slot, vals in fr.get("state", {}).get("slot_values", {}).items():
                        gold[slot][did].update(vals)
        out[service] = {"docs": docs, "gold": {s: {d: sorted(v) for d, v in by.items() if v} for s, by in gold.items() if any(by.values())},
                        "slot_descriptions": {s["name"]: s["description"] for s in schema[service]["slots"]}}
    return out


def induce(backend: Any, docs: list[dict[str, Any]], log: Callable[[str], None] = print) -> dict[str, Any]:
    """Discovery then population over one service's dialogues. Returns the induced slots with their values."""
    store = Store()
    ids = {ingest(store, parse_transcript_json(d, d["id"]), None): d["id"] for d in docs}
    disc = Discovery(store, backend).run(list(ids))
    if disc["changeset_id"]:
        Review(store, backend).decide_changeset(disc["changeset_id"], [], "benchmark:auto-accept", accept_rest=True)
    onto = store.ontology()
    pop = Population(store, backend, PopParams(audit_rate=0.0, audit_rate_cold=0.0)).run(list(ids))
    ev_doc = defaultdict(set)
    for e in store.rows(S.evidence, S.evidence.c.target_kind == "assertion"):
        ev_doc[e["target_id"]].add(ids.get(e["doc_id"], e["doc_id"]))
    slots: dict[str, dict[str, Any]] = {}
    for a in store.rows(S.assertions):
        if a["status"] in ("rejected", "retracted") or a["assertion_status"] == "negated":
            continue
        p = onto.properties.get(onto.resolve(a["property_id"]) or a["property_id"])
        if p is None:
            continue
        if a["object_id"]:
            o = store.entity(a["object_id"])
            vals = [o["name"], *(o["aliases"] or [])] if o else []
        else:
            vals = [str(x) for x in (a["value"], a["value_norm"]) if x not in (None, "")]
        dom = onto.classes[p.domain].label if p.domain in onto.classes else p.domain
        s = slots.setdefault("property: " + dom + " / " + p.label, {"kind": "property", "values": defaultdict(list)})
        for d in ev_doc[a["id"]]:
            s["values"][d].append(vals)
    men = defaultdict(lambda: defaultdict(set))
    for m in store.rows(S.mentions):
        e = store.entity(m["entity_id"])
        if e and e["class_id"] in onto.classes:
            men[onto.classes[e["class_id"]].label][ids.get(m["doc_id"], m["doc_id"])].add(e["name"])
    for cls, by in men.items():
        slots["class: " + cls] = {"kind": "class", "values": {d: [[n] for n in sorted(ns)] for d, ns in by.items()}}
    return {"slots": {k: {"kind": v["kind"], "values": {d: vs for d, vs in v["values"].items()}} for k, v in slots.items()},
            "ontology": {"classes": [{"label": c.label, "parent": onto.classes[c.parent].label if c.parent else None} for c in onto.active_classes()],
                         "properties": [{"label": p.label, "kind": p.kind, "domain": onto.classes[p.domain].label,
                                         "range": onto.classes[p.range].label if p.range in onto.classes else p.range} for p in onto.active_properties()]},
            "runs": {"discovery": disc, "population": pop}}


def _hit(names: list[str], gold_vals: list[str], exact: bool = False) -> bool:
    g = [nk(v) for v in gold_vals]
    for n in names:
        k = nk(n)
        if k and any(k == v or (not exact and len(k) >= 3 and len(v) >= 3 and (k in v or v in k)) for v in g):
            return True
    return False


def score(induced: dict[str, Any], gold: dict[str, dict[str, list[str]]], min_values: int = 2) -> dict[str, Any]:
    mapping: dict[str, dict[str, Any]] = {}
    for name, s in induced["slots"].items():
        total = sum(len(vs) for vs in s["values"].values())
        if total < min_values:
            continue  # a slot seen once is not a schema element (the same support floor discovery applies to classes)
        hits: Counter = Counter()
        for d, vs in s["values"].items():
            for names in vs:
                for g, by in gold.items():
                    # an entity name must be the slot value itself ("reservation at Sino" is not the restaurant name);
                    # a property value may contain it or be contained in it ("6:45 in the evening" for "6:45 pm" is not, "2 people" for "2" is)
                    if d in by and _hit(names, by[d], exact=s["kind"] == "class"):
                        hits[g] += 1
        best, n = (hits.most_common(1)[0] if hits else (None, 0))
        mapping[name] = {"gold": best if total and n / total >= 0.5 else None, "best_candidate": best, "values": total, "matched": n}
    correct = {k: v for k, v in mapping.items() if v["gold"]}
    covered = {v["gold"] for v in correct.values()}
    slot = M.prf(len(correct), len(mapping), len(gold))
    slot["r"] = round(len(covered) / len(gold), 4) if gold else 0.0
    slot["f1"] = round(M.hmean(slot["p"], slot["r"]), 4)
    # values: each gold (dialogue, slot, value-set) is found when some induced slot mapped to that slot has a matching value
    found = n_gold = n_pred = tp_pred = 0
    for g, by in gold.items():
        for d, vals in by.items():
            n_gold += 1
            found += any(_hit(names, vals) for k, v in correct.items() if v["gold"] == g for names in induced["slots"][k]["values"].get(d, []))
    for k, v in correct.items():
        for d, vs in induced["slots"][k]["values"].items():
            for names in vs:
                n_pred += 1
                tp_pred += d in gold[v["gold"]] and _hit(names, gold[v["gold"]][d])
    vp, vr = (tp_pred / n_pred if n_pred else 0.0), (found / n_gold if n_gold else 0.0)
    return {"slot": {"p": slot["p"], "r": slot["r"], "f1": slot["f1"], "induced": len(mapping), "correct": len(correct),
                     "gold": len(gold), "gold_covered": len(covered)},
            "value": {"p": round(vp, 4), "r": round(vr, 4), "f1": round(M.hmean(vp, vr), 4)},
            "mapping": mapping, "gold_missed": sorted(set(gold) - covered)}
