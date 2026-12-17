"""Merging near-duplicate facts.

The same fact reaches the store more than once: two sources word a value differently ("20 seats", "20"),
an entity merge leaves two rows with the same subject, relation and object, or a value differs by a typo.
`merge_duplicates` finds such groups and folds each into one surviving fact that keeps every source: all
evidence is moved to the survivor, valid intervals that touch or overlap are joined, and support is summed.
The other rows stay in the store with status `merged` and `merged_into` set, and every step is a version,
so the merge can be seen and undone on the transaction axis.

Two facts are near-duplicates when they have the same subject, property and assertion status, their valid
intervals overlap or touch (the same value in two separate periods is two facts), and their objects are the
same entity or their values agree after normalisation: equal ignoring case, punctuation and spacing, equal
as numbers, or within one edit for strings of eight characters or more. Facts a person rejected are left alone.
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from . import bitemporal as bt
from . import store as S

LIVE = ("committed", "pending", "superseded")


def value_key(a: dict[str, Any]) -> str:
    if a["object_id"]:
        return "e:" + a["object_id"]
    v = str(a["value_norm"] if a["value_norm"] is not None else a["value"] or "")
    try:
        return "n:" + repr(float(v.replace(",", "")))
    except ValueError:
        return "s:" + re.sub(r"[^a-z0-9]+", "", v.lower())


def _edit1(a: str, b: str) -> bool:
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    return a[i:] == b[i + 1:] or (len(a) == len(b) and a[i + 1:] == b[i + 1:])


def _near(k1: str, k2: str) -> bool:
    if k1 == k2:
        return True
    return k1[:2] == k2[:2] == "s:" and min(len(k1), len(k2)) >= 10 and not any(ch.isdigit() for ch in k1 + k2) and _edit1(k1, k2)


def find_duplicates(store: S.Store, entity_ids: list[str] | None = None) -> list[list[dict[str, Any]]]:
    """Groups of near-duplicate facts, survivor first."""
    w = [S.assertions.c.status.in_(LIVE)]
    if entity_ids:
        w.append(S.assertions.c.subject_id.in_(entity_ids) | S.assertions.c.object_id.in_(entity_ids))
    by: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    for a in store.rows(S.assertions, *w, order=S.assertions.c.created_at):
        by[(a["subject_id"], a["property_id"], a["assertion_status"])].append({**a, "_k": value_key(a)})
    groups = []
    for facts in by.values():
        if len(facts) < 2:
            continue
        used: set[str] = set()
        for a in facts:
            if a["id"] in used:
                continue
            g = [a]
            for b in facts:
                if b["id"] != a["id"] and b["id"] not in used and _near(a["_k"], b["_k"]) and any(
                        bt.lo(x["valid_from"]) <= bt.hi(b["valid_to"]) and bt.lo(b["valid_from"]) <= bt.hi(x["valid_to"]) for x in g):
                    g.append(b)
            if len(g) > 1:
                # a person's fact survives, then the one with most support, then the oldest
                g.sort(key=lambda x: (not x["locked"], x["origin"] != "human", x["status"] == "pending",
                                      -((x["features"] or {}).get("support", 1)), x["created_at"]))
                if sum(1 for x in g if x["locked"]) > 1:
                    g = [x for x in g if not x["locked"] or x is g[0]]  # two locked facts are both a person's word: keep both
                if len(g) > 1:
                    used.update(x["id"] for x in g)
                    groups.append(g)
    return groups


def merge_facts(store: S.Store, survivor_id: str, loser_ids: list[str], reason: str = "near-duplicate") -> dict[str, Any] | None:
    """Fold `loser_ids` into `survivor_id`, keeping the provenance of all of them."""
    sv = store.get(S.assertions, survivor_id)
    losers = [a for a in (store.get(S.assertions, i) for i in loser_ids) if a and a["id"] != survivor_id and a["status"] != "merged"]
    if sv is None or not losers:
        return None
    a0 = S._actor.get() or {}
    with store.acting(a0.get("author_kind") or "agent", a0.get("author") or "dedupe", reason, atomic=True):
        have = {(e["doc_id"], e["start"], e["end"]) for e in store.evidence_for(survivor_id)}
        moved = 0
        for lo_ in losers:
            for e in store.evidence_for(lo_["id"]):
                if (e["doc_id"], e["start"], e["end"]) in have:
                    store.delete(S.evidence, S.evidence.c.id == e["id"])  # the same passage twice adds nothing
                else:
                    have.add((e["doc_id"], e["start"], e["end"]))
                    store.update(S.evidence, S.evidence.c.id == e["id"], target_id=survivor_id)
                    moved += 1
            store.update(S.review_items, (S.review_items.c.target_id == lo_["id"]) & (S.review_items.c.status == "open"), status="superseded")
            store.update(S.assertions, S.assertions.c.id == lo_["id"], status="merged", merged_into=survivor_id)
        feats = dict(sv["features"] or {})
        feats["support"] = len(have) or feats.get("support", 1)
        feats["merged_from"] = sorted(set(feats.get("merged_from", [])) | {x["id"] for x in losers})
        vals: dict[str, Any] = {"features": feats}
        if not sv["locked"]:  # a person's interval is theirs; an agent's becomes the union of what the sources say
            ivs = bt.coalesce([(x["valid_from"], x["valid_to"]) for x in [sv, *losers]])
            vf, vt = ivs[0] if len(ivs) == 1 else (sv["valid_from"], sv["valid_to"])
            vals.update(valid_from=vf, valid_to=vt, confidence=max(x["confidence"] or 0 for x in [sv, *losers]))
            if sv["status"] == "superseded" and vt is None:
                vals["status"] = "committed"
            if sv["status"] == "pending" and any(x["status"] == "committed" for x in losers) and not feats.get("violations"):
                vals["status"] = "committed"
        store.update(S.assertions, S.assertions.c.id == survivor_id, **vals)
        store.log_abox({"op": "merge_facts", "id": survivor_id, "merged": [x["id"] for x in losers], "reason": reason},
                       a0.get("author_kind") or "agent", a0.get("author") or "dedupe")
    return {"survivor": survivor_id, "merged": [x["id"] for x in losers], "evidence_moved": moved}


def merge_duplicates(store: S.Store, entity_ids: list[str] | None = None, reason: str = "near-duplicate") -> dict[str, Any]:
    out = [r for g in find_duplicates(store, entity_ids) if (r := merge_facts(store, g[0]["id"], [x["id"] for x in g[1:]], reason))]
    return {"merged": sum(len(r["merged"]) for r in out), "groups": out}
