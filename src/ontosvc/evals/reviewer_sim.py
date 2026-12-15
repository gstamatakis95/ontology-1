"""Tier 5: human correction effort, measured with a simulated reviewer that knows the gold answer.

The oracle reviewer drives the real review API (change-set decisions, review items, direct edits), so
every correction turns into the same locks and rules a person would create. Costs use review.WEIGHTS.
Two arms are compared on the same document batches:

  control  no human at all: the schema proposal is auto-accepted and nothing is corrected
  treated  the schema proposal is reviewed once, then every batch of facts is corrected

A real timed study replaces this when reviewers exist; the simulation gives the regression signal.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Callable

from .. import store as S
from ..backends.base import StepBackend
from ..discovery import Discovery
from ..ontology import Ontology, OpError, apply_op, diff
from ..population import Population, PopParams, fit_calibrator_from_reviews
from ..review import WEIGHTS, Review
from ..store import Store
from ..text import HashEmbedder, norm_label
from ..validate import check_locks
from . import harness as H
from . import metrics as M

REVIEWER = "oracle"


def _oracle_map(gold: H.Gold, backend_factory: Callable[[], StepBackend], cfg: H.EvalConfig,
                docs: list[dict[str, Any]]) -> dict[tuple[str, str], tuple[str, bool]]:
    """Which gold element each proposed label stands for, taken from a scratch end-to-end run where the
    alignment can use extensions. Keyed by (kind, normalised label)."""
    store, emb = Store(), HashEmbedder()
    located = H.ingest_gold(store, gold, docs)
    ids = [v["doc_id"] for v in located.values()]
    be = backend_factory()
    r = Discovery(store, be, None, emb).run(ids)
    if r["changeset_id"]:
        Review(store, be).decide_changeset(r["changeset_id"], [], "scratch", accept_rest=True)
    Population(store, be, PopParams(), emb).run(ids)
    onto = store.ontology()
    al, _, _, _ = H.build_alignment(store, onto, gold, located, cfg, emb)
    out: dict[tuple[str, str], tuple[str, bool]] = {}
    for kind in ("class", "relation", "attribute"):
        for pid, (gid, _, inv) in al.pairs[kind].items():
            el = onto.get(pid)
            if el is not None:
                out[(kind, norm_label(el.label))] = (gid, inv)
    return out


def _kind(el: Any) -> str:
    return "class" if not hasattr(el, "kind") else ("relation" if el.kind == "object" else "attribute")


def review_schema(store: Store, gold: H.Gold, cs_id: str, omap: dict[tuple[str, str], tuple[str, bool]],
                  backend: StepBackend) -> dict[str, Any]:
    """Decide every op of a proposed change set the way a reviewer holding the gold ontology would."""
    rv = Review(store, backend)
    rows = store.rows(S.change_ops, S.change_ops.c.changeset_id == cs_id, order=S.change_ops.c.idx)
    preview = store.ontology().copy()
    for r in rows:
        try:
            apply_op(preview, r["op"], "seed")
        except OpError:
            pass

    def gold_of(x: str | None) -> tuple[str | None, bool]:
        el = preview.get(x or "")
        if el is None:
            return None, False
        return omap.get((_kind(el), norm_label(el.label)), (None, False))

    pred_of: dict[str, str] = {}  # gold class id -> proposed class id
    for c in preview.classes.values():
        g, _ = gold_of(c.id)
        if g:
            pred_of.setdefault(g, c.id)
    gold_labels = {"class": {norm_label(x): c["id"] for c in gold.classes.values() for x in [c["label"], *(c.get("aliases") or [])]},
                   "relation": {norm_label(x.lstrip("~")): r["id"] for r in gold.relations.values() for x in [r["label"], *r["aliases"]]},
                   "attribute": {norm_label(x): a["id"] for a in gold.attributes.values() for x in [a["label"], *a.get("aliases", [])]}}
    gdis = {frozenset(x) for x in gold.data["ontology"]["disjoint"]}
    decisions, cost, ops_cost = [], 0, Counter()
    buckets: dict[str, list[bool]] = defaultdict(list)
    kept: dict[str, dict[str, str]] = {"class": {}, "relation": {}, "attribute": {}}  # gold id -> element kept for it
    for r in rows:
        op, d = r["op"], {"op_id": r["id"], "action": "accept"}
        kinds: list[str] = []
        if op["op"] == "add_class":
            g = omap.get(("class", norm_label(op["label"])), (None, False))[0]
            if g is None or g in kept["class"]:
                d = {"op_id": r["id"], "action": "reject", "reason": "not_relevant" if g is None else "duplicate",
                     **({"merge_into": kept["class"][g]} if g else {})}
                kinds.append("delete")
            else:
                kept["class"][g] = op["id"]
                edit: dict[str, Any] = {}
                if norm_label(op["label"]) != norm_label(gold.classes[g]["label"]):
                    edit["label"] = gold.classes[g]["label"]
                    kinds.append("rename")
                if op.get("parent"):
                    gp = gold_of(op["parent"])[0]
                    want = gold.parent.get(g)
                    if gp != want:
                        edit["parent"] = pred_of.get(want) if want else None
                        kinds.append("move")
                if edit:
                    d = {"op_id": r["id"], "action": "edit", "op": edit}
        elif op["op"] == "set_parent":
            g, gp, want = gold_of(op["target"])[0], gold_of(op.get("parent"))[0], None
            want = gold.parent.get(g) if g else None
            if g is None:
                d = {"op_id": r["id"], "action": "reject", "reason": "not_relevant"}  # the class itself was rejected, no extra cost
            elif gp != want:
                kinds.append("move")
                d = ({"op_id": r["id"], "action": "edit", "op": {"parent": pred_of[want]}} if want in pred_of
                     else {"op_id": r["id"], "action": "reject", "reason": "wrong_type"})
        elif op["op"] == "add_property":
            kind = "relation" if op["kind"] == "object" else "attribute"
            g, inv = omap.get((kind, norm_label(op["label"])), (None, False))
            if g is None or g in kept[kind]:
                d = {"op_id": r["id"], "action": "reject", "reason": "not_relevant" if g is None else "duplicate"}
                kinds.append("delete")
            else:
                kept[kind][g] = op["id"]
                spec = gold.relations[g] if kind == "relation" else gold.attributes[g]
                edit = {}
                if not inv and norm_label(op["label"]) != norm_label(spec["label"]) and norm_label(op["label"]) not in {
                        norm_label(a) for a in spec.get("aliases", [])}:
                    edit["label"] = spec["label"]
                    kinds.append("rename")
                dom, rng = spec["domain"], spec.get("range")
                if kind == "relation":
                    want_d, want_r = (rng, dom) if inv else (dom, rng)
                    if gold_of(op.get("domain"))[0] != want_d or gold_of(op.get("range"))[0] != want_r:
                        if want_d in pred_of and want_r in pred_of:
                            edit["domain"], edit["range"] = pred_of[want_d], pred_of[want_r]
                        kinds.append("redomain")
                    want_card = "many" if inv else spec["cardinality"]
                    if op.get("cardinality", "many") != want_card:
                        edit["cardinality"] = want_card
                        kinds.append("edit_definition")
                else:
                    if gold_of(op.get("domain"))[0] != dom:
                        if dom in pred_of:
                            edit["domain"] = pred_of[dom]
                        kinds.append("redomain")
                    if not ({op.get("range"), spec["datatype"]} <= {"string", "enum"} or op.get("range") == spec["datatype"]):
                        edit["range"] = spec["datatype"]
                        kinds.append("retype")
                if edit:
                    d = {"op_id": r["id"], "action": "edit", "op": edit}
        elif op["op"] == "add_alias":
            el = preview.get(op["target"])
            g = gold_of(op["target"])[0]
            other = gold_labels[_kind(el)].get(norm_label(op["alias"].lstrip("~"))) if el is not None else None
            if g is None:
                d = {"op_id": r["id"], "action": "reject", "reason": "not_relevant"}
            elif other and other != g:
                d = {"op_id": r["id"], "action": "reject", "reason": "wrong_type"}
                kinds.append("delete")
        elif op["op"] == "set_key":
            g, gp = gold_of(op["target"])[0], gold_of(op["property"])[0]
            if not (gp and gold.attributes.get(gp, {}).get("key") and g and gold.is_a(g, gold.attributes[gp]["domain"])):
                d = {"op_id": r["id"], "action": "reject", "reason": "other"}
                kinds.append("delete")
        elif op["op"] == "set_disjoint":
            ga, gb = gold_of(op["a"])[0], gold_of(op["b"])[0]
            if frozenset((ga, gb)) not in gdis:
                d = {"op_id": r["id"], "action": "reject", "reason": "other"}
                kinds.append("delete")
        decisions.append(d)
        for k in kinds:
            ops_cost[k] += 1
            cost += WEIGHTS[k]
        buckets[_bucket(r["confidence"])].append(not kinds and d["action"] == "accept")
    res = rv.decide_changeset(cs_id, decisions, REVIEWER)
    # what the proposal missed: the reviewer adds it by hand
    onto = store.ontology()
    have: dict[str, dict[str, str]] = {"class": {}, "relation": {}, "attribute": {}}
    for el in [*onto.active_classes(), *onto.active_properties()]:
        k = _kind(el)
        g = gold_labels[k].get(norm_label(el.label)) or omap.get((k, norm_label(el.label)), (None,))[0]
        if g:
            have[k].setdefault(g, el.id)
    adds: list[dict[str, Any]] = []
    depth = lambda c: sum(1 for a in gold.classes if gold.is_a(c, a))  # noqa: E731
    for cid in sorted(gold.classes, key=depth):
        c = gold.classes[cid]
        if cid not in have["class"]:
            have["class"][cid] = f"cls_h_{cid.lower()}"
            adds.append({"op": "add_class", "id": have["class"][cid], "label": c["label"], "definition": c["definition"],
                         "parent": have["class"].get(c.get("parent") or "")})
            ops_cost["add"] += 1
            cost += WEIGHTS["add"]
        elif c.get("parent") and onto.classes[have["class"][cid]].parent != have["class"].get(c["parent"]):
            adds.append({"op": "set_parent", "target": have["class"][cid], "parent": have["class"][c["parent"]]})
            ops_cost["move"] += 1
            cost += WEIGHTS["move"]
    for rid, r0 in gold.relations.items():
        if rid not in have["relation"]:
            adds.append({"op": "add_property", "id": f"prp_h_{rid.lower()}", "kind": "object", "label": r0["label"],
                         "definition": r0["definition"], "domain": have["class"][r0["domain"]],
                         "range": have["class"][r0["range"]], "cardinality": r0["cardinality"], "aliases": r0["aliases"]})
            ops_cost["add"] += 1
            cost += WEIGHTS["add"]
    for aid, a0 in gold.attributes.items():
        if aid not in have["attribute"]:
            adds.append({"op": "add_property", "id": f"prp_h_{aid.lower()}", "kind": "data", "label": a0["label"],
                         "definition": a0["definition"], "domain": have["class"][a0["domain"]], "range": a0["datatype"],
                         "cardinality": "one", "aliases": a0.get("aliases", []), "enum_values": a0.get("enum_values", [])})
            ops_cost["add"] += 1
            cost += WEIGHTS["add"]
    add_res = rv.human_ops(adds, REVIEWER, "missing elements added in review") if adds else {"failed": []}
    n = len(rows)
    unchanged = sum(1 for b in buckets.values() for ok in b if ok)
    return {"proposed_ops": n, "cost": cost, "wec_per_10_schema_ops": round(10 * cost / n, 2) if n else None,
            "acceptance_rate": round(unchanged / n, 4) if n else None, "edits_by_type": dict(ops_cost),
            "acceptance_by_confidence": {k: {"n": len(v), "accepted": round(sum(v) / len(v), 4)} for k, v in sorted(buckets.items())},
            "failed_ops": len(res["failed"]) + len(add_res.get("failed", [])), "version": store.ontology().version_str}


def _bucket(c: float | None) -> str:
    c = 0.0 if c is None else c
    return "<0.5" if c < 0.5 else "0.5-0.75" if c < 0.75 else "0.75-0.9" if c < 0.9 else ">=0.9"


def _state(store: Store, gold: H.Gold, located: dict[str, dict[str, Any]], cfg: H.EvalConfig, emb: Any):
    onto = store.ontology()
    al, link, _, _ = H.build_alignment(store, onto, gold, located, cfg, emb)
    by_doc = H._pred_triples(store, onto, al, link)
    facts: dict[str, dict[str, Any]] = {}
    for recs in by_doc.values():
        for p in recs:
            facts.setdefault(p["id"], p)
    return facts


def review_batch(store: Store, gold: H.Gold, located: dict[str, dict[str, Any]], batch: list[str], seen_before: set[str],
                 cfg: H.EvalConfig, emb: Any, apply: bool, backend: StepBackend) -> dict[str, Any]:
    """Oracle pass over the facts proposed for one batch of documents. apply=False only measures."""
    rv = Review(store, backend)
    facts = _state(store, gold, located, cfg, emb)
    all_gold = {(f["s"], f["p"], f["o"]): set() for v in located.values() for f in v["facts"]}
    for v in located.values():
        for f in v["facts"]:
            all_gold[(f["s"], f["p"], f["o"])].add(f["status"])
    new = {i: p for i, p in facts.items() if i not in seen_before}
    items = {it["target_id"]: it for it in store.rows(S.review_items, S.review_items.c.status == "open")
             if it["kind"] in ("assertion", "audit", "conflict", "violation")}
    cost, kinds = 0, Counter()
    buckets: dict[str, list[bool]] = defaultdict(list)
    pairs: list[tuple[float, bool]] = []
    for aid, p in new.items():
        key = (p["s"], p["p"], p["o"])
        ok = p["status"] in all_gold.get(key, ())
        buckets[_bucket(p["confidence"])].append(ok)
        pairs.append((p["confidence"], ok))
        if ok:
            if apply and aid in items:
                rv.decide_item(items[aid]["id"], "accept", REVIEWER)
            continue
        fixable = key in all_gold  # right triple, wrong assertion status
        kinds["edit_status" if fixable else "delete"] += 1
        cost += WEIGHTS["rename"] if fixable else WEIGHTS["delete"]
        if not apply:
            continue
        a = store.get(S.assertions, aid)
        if fixable:
            edit = {"assertion_status": sorted(all_gold[key])[0]}
            if aid in items:
                rv.decide_item(items[aid]["id"], "edit", REVIEWER, "other", edit)
            else:
                rv._edit(a, edit, REVIEWER, "other")
        elif aid in items:
            rv.decide_item(items[aid]["id"], "reject", REVIEWER, "hallucinated")
        else:
            rv._reject(a, REVIEWER, "hallucinated")
    have = {(p["s"], p["p"], p["o"]) for p in facts.values() if p["status"] == "asserted"}
    want = {(f["s"], f["p"], f["o"]) for g in batch for f in located[g]["facts"] if f["status"] == "asserted"}
    missing = want - have
    kinds["add"] += len(missing)
    cost += WEIGHTS["add"] * len(missing)
    n = len(new)
    return {"proposed": n, "cost": cost, "wec_at_100": round(100 * cost / n, 2) if n else None,
            "wrong": kinds["delete"] + kinds["edit_status"], "missing": len(missing),
            "acceptance_rate": round(sum(sum(b) for b in buckets.values()) / n, 4) if n else None,
            "edits_by_type": dict(kinds), "buckets": {k: (len(v), sum(v)) for k, v in buckets.items()},
            "seen": set(facts), "pairs": pairs}


def _churn(before: Ontology, after: Ontology) -> dict[str, Any]:
    d = diff(before, after)
    pre = [*before.active_classes(), *before.active_properties()]
    structural = {"label", "parent", "domain", "range", "status", "merged_into", "kind"}
    touched = {c["id"] for c in d["changed"] if structural & set(c.get("fields", c.get("changes", {})))}
    touched |= {r["id"] for r in d["removed"]}
    touched &= {e.id for e in pre}
    return {"elements_before": len(pre), "changed": len(touched), "added": len(d["added"]),
            "churn": round(len(touched) / len(pre), 4) if pre else 0.0}


def run_review_sim(gold: H.Gold, backend_factory: Callable[[], StepBackend], cfg: H.EvalConfig, batches: int = 5) -> dict[str, Any]:
    emb = HashEmbedder()
    train, evald = gold.docs("train"), gold.docs(cfg.split)
    stream = sorted(train + evald, key=lambda d: (d["date"], d["id"]))
    size = max(1, -(-len(stream) // batches))
    parts = [stream[i:i + size] for i in range(0, len(stream), size)]
    omap = _oracle_map(gold, backend_factory, cfg, train)
    arms: dict[str, Any] = {}
    for arm in ("control", "treated"):
        store, be = Store(), backend_factory()
        located = H.ingest_gold(store, gold, train + evald)
        train_ids = [located[d["id"]]["doc_id"] for d in train]
        r = Discovery(store, be, None, emb).run(train_ids)
        # Non-blocking flow: the discovered schema is live at once and the first batch is populated before anyone
        # has looked at it. The reviewer then corrects the live schema, and the batch is extracted again.
        schema: dict[str, Any] = {"proposed_ops": r.get("ops", 0)}
        locked: dict[str, tuple] = {}
        curve, seen, done = [], set(), {}
        later: list[tuple[float, bool]] = []
        repeat_blocked = 0
        agg: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for i, part in enumerate(parts):
            pop = Population(store, be, PopParams(commit_threshold=cfg.commit_threshold), emb)
            ids = [located[d["id"]]["doc_id"] for d in part]
            stats = pop.run(ids)
            if i == 0:
                schema["facts_available_before_any_review"] = stats.get("committed", 0)
                if arm == "treated" and r["changeset_id"]:
                    schema = {**schema, **review_schema(store, gold, r["changeset_id"], omap, be)}
                    again = Population(store, be, PopParams(commit_threshold=cfg.commit_threshold), emb).run(ids)
                    schema["facts_added_by_reextraction"] = again.get("committed", 0)
                v1 = store.ontology().copy()
                locked = {e.id: (e.label, getattr(e, "parent", None), getattr(e, "domain", None), getattr(e, "range", None))
                          for e in [*v1.classes.values(), *v1.properties.values()] if e.locked and e.status == "accepted"}
            done.update({d["id"]: located[d["id"]] for d in part})
            rb = review_batch(store, gold, done, [d["id"] for d in part], seen, cfg, emb, arm == "treated", be)
            seen = rb.pop("seen") | seen
            pr = rb.pop("pairs")
            if i > 0:
                later.extend(pr)
            for k, (n, ok) in rb.pop("buckets").items():
                agg[k][0] += n
                agg[k][1] += ok
            repeat_blocked += stats.get("rule_blocked", 0)
            if arm == "treated":
                fit_calibrator_from_reviews(store)
            curve.append({"batch": i + 1, "documents": len(part), **rb, "rule_blocked": stats.get("rule_blocked", 0)})
        tot_cost, tot_n = sum(c["cost"] for c in curve), sum(c["proposed"] for c in curve)
        out: dict[str, Any] = {"schema_review": schema, "curve": curve,
                               "wec_at_100": round(100 * tot_cost / tot_n, 2) if tot_n else None,
                               "instance_acceptance_rate": round(sum(v[1] for v in agg.values()) / max(1, sum(v[0] for v in agg.values())), 4),
                               "acceptance_by_confidence": {k: {"n": v[0], "accepted": round(v[1] / v[0], 4)} for k, v in sorted(agg.items()) if v[0]},
                               "repeat_errors_blocked_by_rules": repeat_blocked,
                               "calibration_after_first_batch": M.ece([c for c, _ in later], [ok for _, ok in later])}
        # growing corpus: discover again on everything, without a human, and see what moved
        before = store.ontology().copy()
        all_ids = [v["doc_id"] for v in located.values()]
        r2 = Discovery(store, be, None, emb).run(all_ids)
        if r2["changeset_id"]:
            Review(store, be).decide_changeset(r2["changeset_id"], [], "auto", accept_rest=True)
        after = store.ontology()
        ents_before = {e["id"]: e["class_id"] for e in store.active_entities()}
        rejected = {a["id"]: (a["subject_id"], a["property_id"], a["object_id"] or a["value_norm"], a["assertion_status"])
                    for a in store.rows(S.assertions, S.assertions.c.status == "rejected")}
        Population(store, be, PopParams(commit_threshold=cfg.commit_threshold), emb).run(all_ids)
        ents_after = {e["id"]: e["class_id"] for e in store.active_entities()}
        retyped = sum(1 for k, c in ents_before.items() if k in ents_after and ents_after[k] != c)
        live = {(a["subject_id"], a["property_id"], a["object_id"] or a["value_norm"], a["assertion_status"])
                for a in store.rows(S.assertions) if a["status"] in ("committed", "pending") and a["origin"] == "agent"}
        kept = sum(1 for e_id, snap in locked.items() if (e := after.get(e_id)) is not None and
                   (e.label, getattr(e, "parent", None), getattr(e, "domain", None), getattr(e, "range", None)) == snap)
        cq_ids = [p.id for p in before.active_properties()] + [c.id for c in before.active_classes()]
        out["stability"] = {
            "schema_churn": _churn(before, after), "rediscovery_ops": r2.get("ops", 0),
            "lock_override_proposals": r2.get("lock_conflicts", 0),
            "unrequested_lock_overrides": len(check_locks(store)),
            "edit_durability": round(kept / len(locked), 4) if locked else None, "human_touched_elements": len(locked),
            "rejected_facts": len(rejected), "rejected_facts_reasserted": sum(1 for k in rejected.values() if k in live),
            "instance_retyping_rate": round(retyped / len(ents_before), 4) if ents_before else 0.0,
            "backward_compatible_ids": round(sum(1 for i in cq_ids if (e := after.get(i)) is not None and e.status != "deprecated" and not e.merged_into) / len(cq_ids), 4) if cq_ids else None}
        arms[arm] = out
    # churn of an unreviewed schema on a growing corpus: first half of train by date, then all of it
    store, be = Store(), backend_factory()
    ordered = sorted(train, key=lambda d: (d["date"], d["id"]))
    located = H.ingest_gold(store, gold, ordered)
    ids = [located[d["id"]]["doc_id"] for d in ordered]
    grow = []
    for cut in (len(ids) // 2, len(ids)):
        before = store.ontology().copy()
        rr = Discovery(store, be, None, emb).run(ids[:cut])
        if rr["changeset_id"]:
            Review(store, be).decide_changeset(rr["changeset_id"], [], "auto", accept_rest=True)
        grow.append(_churn(before, store.ontology()))
    c, t = arms["control"], arms["treated"]
    xs = list(range(1, len(t["curve"]) + 1))
    ys = [b["wec_at_100"] or 0.0 for b in t["curve"]]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sum((x - mx) ** 2 for x in xs) or 1)
    wrong_seen = sum(b["wrong"] for b in t["curve"])
    return {"weights": WEIGHTS, "batches": len(parts), "arms": arms,
            "headline": {"wec_at_100_no_human": c["wec_at_100"], "wec_at_100_with_review": t["wec_at_100"],
                         "wec_per_10_schema_ops": t["schema_review"].get("wec_per_10_schema_ops"),
                         "schema_acceptance_rate": t["schema_review"].get("acceptance_rate"),
                         "instance_acceptance_rate": t["instance_acceptance_rate"],
                         "learning_curve_slope": round(slope, 3),
                         "ece_no_human": c["calibration_after_first_batch"]["ece"],
                         "ece_with_review": t["calibration_after_first_batch"]["ece"],
                         "repeat_error_rate": round(t["stability"]["rejected_facts_reasserted"] / wrong_seen, 4) if wrong_seen else 0.0,
                         "schema_churn_unreviewed": c["stability"]["schema_churn"]["churn"],
                         "schema_churn_half_to_full_corpus": grow[1]["churn"],
                         "schema_churn_after_review": t["stability"]["schema_churn"]["churn"],
                         "edit_durability": t["stability"]["edit_durability"],
                         "unrequested_lock_overrides": t["stability"]["unrequested_lock_overrides"],
                         "lock_override_proposals": t["stability"]["lock_override_proposals"]},
            "method": "oracle reviewer simulation over the real review API; weights are the tier 5 starting guesses"}


__all__ = ["run_review_sim", "review_schema", "review_batch", "M"]
