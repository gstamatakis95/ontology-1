"""Tier 3 logical validity: hard invariants over the ontology, the instance graph and the op log.

Each check returns violations; a release (and the eval gate) requires zero. Checks:
  tbox_refs, acyclic   every reference resolves and the hierarchy is a forest
  domain, range, datatype, enum, cardinality   committed facts conform to the schema
  disjoint, identity   no entity sits under two disjoint classes; declared keys are unique
  provenance           every committed fact cites a span that resolves and contains its quote
  human_locks          replaying the log shows no agent op that modified a locked element, and no
                       fact a human rejected is committed
  shacl                pySHACL over the exported shapes and instance graph
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from . import bitemporal as bt
from . import store as S
from .ontology import GUARDED, Ontology, OpError, apply_op
from .store import Store
from .values import compatible, normalize


def check_tbox(o: Ontology) -> list[dict[str, Any]]:
    v = []
    for c in o.active_classes():
        if c.parent and (c.parent not in o.classes or o.classes[c.parent].status != "accepted"):
            v.append({"check": "tbox_refs", "target": c.id, "detail": f"{c.label}: parent {c.parent} is not an active class"})
        seen, cur = {c.id}, c.parent
        while cur:
            if cur in seen:
                v.append({"check": "acyclic", "target": c.id, "detail": f"cycle through {c.label}"})
                break
            seen.add(cur)
            cur = o.classes[cur].parent if cur in o.classes else None
        for d in c.disjoint_with:
            if o.is_a(c.id, d) or o.is_a(d, c.id):
                v.append({"check": "disjoint", "target": c.id, "detail": f"{c.label} is disjoint with its own ancestor"})
        if c.key and (c.key not in o.properties or o.properties[c.key].status != "accepted"):
            v.append({"check": "tbox_refs", "target": c.id, "detail": f"{c.label}: key property missing"})
    labels: dict[str, str] = {}
    from .text import norm_label

    for c in o.active_classes():
        k = norm_label(c.label)
        if k in labels:
            v.append({"check": "tbox_refs", "target": c.id, "detail": f"duplicate class label {c.label}"})
        labels[k] = c.id
    for p in o.active_properties():
        dom = o.classes.get(p.domain)
        if dom is None or dom.status != "accepted":
            v.append({"check": "tbox_refs", "target": p.id, "detail": f"{p.label}: domain is not an active class"})
        if p.kind == "object":
            rng = o.classes.get(p.range)
            if rng is None or rng.status != "accepted":
                v.append({"check": "tbox_refs", "target": p.id, "detail": f"{p.label}: range is not an active class"})
    return v


def check_abox(store: Store, o: Ontology) -> list[dict[str, Any]]:
    v = []
    ents = {e["id"]: e for e in store.active_entities()}
    docs = {d["id"]: d for d in store.rows(S.documents)}
    ev_by: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in store.rows(S.evidence, S.evidence.c.target_kind == "assertion"):
        ev_by[e["target_id"]].append(e)
    current: dict[tuple[str, str], set[str]] = defaultdict(set)
    for e in ents.values():
        cid = o.resolve(e["class_id"])
        c = o.classes.get(cid or "")
        if c is None or c.status != "accepted":
            v.append({"check": "tbox_refs", "target": e["id"], "detail": f"entity {e['name']} has no active class"})
            continue
        chain = [cid, *o.ancestors(cid)]  # type: ignore[list-item]
        for x in chain:
            if any(d in chain for d in o.classes[x].disjoint_with):
                v.append({"check": "disjoint", "target": e["id"], "detail": f"{e['name']} is typed with disjoint classes"})
    for a in store.rows(S.assertions, S.assertions.c.status == "committed"):
        p = o.properties.get(o.resolve(a["property_id"]) or "")
        s = ents.get(a["subject_id"])
        tag = {"target": a["id"]}
        if p is None or p.status != "accepted" or s is None:
            v.append({"check": "tbox_refs", **tag, "detail": "assertion references a missing property or entity"})
            continue
        s_cls = o.resolve(s["class_id"])
        if not o.is_a(s_cls, p.domain):
            v.append({"check": "domain", **tag, "detail": f"{s['name']} is not in the domain of {p.label}"})
        if p.kind == "object":
            ob = ents.get(a["object_id"] or "")
            if ob is None or not o.is_a(o.resolve(ob["class_id"]), p.range):
                v.append({"check": "range", **tag, "detail": f"object of {p.label} is not a {o.classes[p.range].label}"})
        else:
            dtype, norm = normalize(a["value"], p.range if p.range != "string" else None)
            if p.range != "string" and not compatible(p.range, dtype):
                v.append({"check": "datatype", **tag, "detail": f"{p.label}: {a['value']!r} is not {p.range}"})
            if p.range == "enum" and p.enum_values and a["value_norm"] not in p.enum_values:
                v.append({"check": "enum", **tag, "detail": f"{p.label}: {a['value_norm']!r} not allowed"})
        if a["assertion_status"] == "asserted" and S.holds(a) and (a["valid_from"] or "") <= bt.today():
            current[(a["subject_id"], p.id)].add(a["object_id"] or a["value_norm"])
        evs = ev_by.get(a["id"], [])
        if not evs:
            v.append({"check": "provenance", **tag, "detail": "no evidence span"})
        for e in evs:
            d = docs.get(e["doc_id"])
            if d is None or d["body"][e["start"]:e["end"]] != e["quote"]:
                v.append({"check": "provenance", **tag, "detail": "evidence span does not resolve to its quote"})
        if a["locked"] is False and any(r["status"] == "rejected" for r in store.rows(
                S.review_items, S.review_items.c.target_id == a["id"])):
            v.append({"check": "human_locks", **tag, "detail": "a fact rejected by a reviewer is committed"})
    for (sid, pid), objs in current.items():
        if o.properties[pid].cardinality == "one" and len(objs) > 1:
            v.append({"check": "cardinality", "target": sid, "detail": f"{len(objs)} current values for functional {o.properties[pid].label}"})
    # identity: no two entities share a declared key value
    for c in o.active_classes():
        if not c.key:
            continue
        seen: dict[str, str] = {}
        for a in store.rows(S.assertions, S.assertions.c.property_id == c.key, S.assertions.c.status == "committed"):
            if a["assertion_status"] != "asserted" or a["subject_id"] not in ents:
                continue
            other = seen.setdefault(a["value_norm"], a["subject_id"])
            if other != a["subject_id"]:
                v.append({"check": "identity", "target": a["subject_id"], "detail": f"key {a['value_norm']} shared with {other}"})
    return v


def check_locks(store: Store) -> list[dict[str, Any]]:
    """Replay the log: any agent-authored op that modified an element locked at that point is a violation."""
    v, o = [], Ontology()
    for r in store.rows(S.oplog, S.oplog.c.layer == "tbox", order=S.oplog.c.seq):
        op = r["op"]
        if r["author_kind"] == "agent" and op["op"] in GUARDED:
            el = o.get(op.get(GUARDED[op["op"]], ""))
            if el is not None and el.locked:
                v.append({"check": "human_locks", "target": el.id, "detail": f"agent op {op['op']} at seq {r['seq']} on locked {el.label}"})
        try:
            apply_op(o, op, "human" if r["author_kind"] == "human" else "seed")
        except OpError as e:  # the log itself must replay cleanly
            v.append({"check": "replay", "target": str(r["seq"]), "detail": str(e)})
    return v


def check_shacl(store: Store, o: Ontology) -> list[dict[str, Any]]:
    from pyshacl import validate as shacl_validate
    from rdflib import RDF

    from .export import SH, kb_graph, to_shacl

    conforms, report, _ = shacl_validate(kb_graph(store, o), shacl_graph=to_shacl(o), inference="none", advanced=False)
    if conforms:
        return []
    out = []
    for r in report.subjects(RDF.type, SH.ValidationResult):
        if report.value(r, SH.resultSeverity) == SH.Violation:
            out.append({"check": "shacl", "target": str(report.value(r, SH.focusNode)),
                        "detail": f"{report.value(r, SH.resultPath)}: {report.value(r, SH.resultMessage)}"})
    return out


def validate_all(store: Store, shacl: bool = True) -> dict[str, Any]:
    o = store.ontology()
    violations = check_tbox(o) + check_abox(store, o) + check_locks(store)
    if shacl:
        violations += check_shacl(store, o)
    counts: dict[str, int] = defaultdict(int)
    for x in violations:
        counts[x["check"]] += 1
    return {"version": o.version_str, "violations": violations, "counts": dict(counts), "total": len(violations)}
