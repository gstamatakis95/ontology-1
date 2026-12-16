"""Consensus over independent readings: alignment by shared pairs, majority vote, pooled label and direction."""
from collections import Counter
from types import SimpleNamespace

from ontosvc import consensus
from ontosvc.discovery import schema_of_views
from ontosvc.evals.harness import _class_keys, resample_stability


def _cls(label, inst, members=None, stated=False):
    return {"key": label, "members": members or [label], "head": label, "label": label, "bound": None, "aliases": [],
            "inst": set(inst), "docs": {"d1", "d2"}, "definition": f"{label} def" if stated else "", "ev": [], "parent": None, "stated": stated}


def _prop(label, domain, rng, pairs, forms, kind="object", flip=None, datatype=None):
    members = list(forms)
    return {"kind": kind, "members": members, "flip": flip or {m: False for m in members}, "label": label, "labels": {m: label for m in members},
            "aliases": [], "pairs": {p: {"d1"} for p in pairs}, "docs": {"d1", "d2"}, "sig_s": Counter({domain: len(pairs)}),
            "sig_o": Counter({rng: len(pairs)}) if kind == "object" else Counter(), "dtypes": Counter({datatype or "string": len(pairs)}),
            "by_sd": {}, "forms": {m: Counter(f) for m, f in forms.items()}, "ev": [], "bound": None, "bound_inv": False,
            "domain": domain, "range": rng if kind == "object" else None, "cardinality": "many", "datatype": datatype, "enum_values": [],
            "is_key": False, "definition": ""}


PAIRS = [("acme", "t1"), ("acme", "t2"), ("bolt", "t3"), ("core", "t4")]


def _reading(word, n_word, other, n_other, *, reverse=False, extra=None, issue_split=True):
    cl = {"account": _cls("account", ["acme", "bolt", "core"]), "ticket": _cls("ticket", ["t1", "t2", "t3", "t4"]),
          "issue": _cls("issue", ["i1", "i2"], None if issue_split else ["issue", "outage"])}
    parent = {}
    if issue_split:
        cl["outage"] = _cls("outage", ["o1", "o2"])
        parent["outage"] = "issue"
    forms = {f"{word}#account>ticket": {word: n_word}, f"{other}#account>ticket": {other: n_other}}
    if reverse:  # this reading states the relation from the ticket's side
        p = _prop("opened by", "ticket", "account", [(o, s) for s, o in PAIRS], {"open by#ticket>account": {"opened by": 6}})
    else:
        p = _prop(word, "account", "ticket", PAIRS, forms)
    props = [p] + ([extra] if extra else [])
    return SimpleNamespace(cl=cl, parent=parent, props=props, surface={})


def test_majority_alignment_label_and_direction():
    junk = _prop("is a", "account", "ticket", [("acme", "x1"), ("bolt", "x2"), ("core", "x3")], {"a#account>ticket": {"is a": 3}})
    views = [_reading("opened", 9, "raised", 6), _reading("raised", 8, "opened", 7, extra=junk), _reading("opened", 5, "raised", 5, reverse=True)]
    m = consensus.merge(views)
    assert len(m["props"]) == 1  # three wordings and two directions are one property; the one-reading property is voted out
    p = m["props"][0]
    assert (p["domain"], p["label"], p["range"], p["readings"]) == ("account", "opened", "ticket", 3)  # pooled 21 against 19: both pass, the shorter wins
    assert "~opened by" in p["aliases"] and "raised" in p["aliases"]
    assert any(d["labels"] == ["is a"] for d in m["report"]["properties_dropped"])


def test_subclass_beats_synonym_and_stated_class_needs_one_reading():
    views = [_reading("opened", 9, "raised", 1), _reading("opened", 9, "raised", 1, issue_split=False), _reading("opened", 9, "raised", 1, issue_split=False)]
    views[2].cl["party"] = _cls("party", [], stated=True)
    m = consensus.merge(views)
    assert m["parent"].get("outage") == "issue"  # one reading keeps outage apart, two fold the word into issue: the distinction wins
    assert "party" in m["cl"] and m["cl"]["party"]["readings"] == 1
    onto = schema_of_views(views)
    classes, edges = _class_keys(onto)
    assert {"account", "ticket", "issue", "outage", "party"} <= classes
    assert ("isa", "outage", "issue") in edges and ("prop", "account", "open", "ticket") in edges


def test_resample_is_one_for_identical_readings():
    views = [_reading("opened", 9, "raised", 6) for _ in range(6)]
    r = resample_stability(views, 3, pairs=20, by_k=False)
    assert r["edge_jaccard"] == 1.0 and r["class_jaccard"] == 1.0 and r["pairs"] == 10
