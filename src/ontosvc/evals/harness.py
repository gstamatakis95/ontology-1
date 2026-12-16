"""Evaluation harness: runs the pipeline on a gold set and scores the five tiers.

One call takes a backend, a gold version and a config, and returns a single results dict with the
alignment map, per-document counts (for bootstrap and paired tests) and error samples. Everything
that affects a score is pinned in results["pins"].
"""
from __future__ import annotations

import json
import random
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from .. import PIPELINE_VERSION
from .. import ingest as I
from .. import store as S
from ..backends.base import StepBackend
from ..discovery import Discovery, Params
from ..export import RES, iri, kb_graph
from ..ontology import Ontology
from ..population import Calibrator, Population, PopParams
from ..review import Review
from ..store import Store
from ..text import HashEmbedder, cosine, norm_label
from ..validate import validate_all
from ..backends.heuristic import pred_key
from ..extraction import evidence_text
from ..values import normalize, tolerant_equal
from . import metrics as M
from .align import Alignment, Element, link_entities, match, strict_match


@dataclass
class EvalConfig:
    theta: float = 0.5  # alignment threshold (guess; calibrate on human-judged pairs when real gold exists)
    alpha: float = 0.5
    split: str = "test"
    bootstrap: int = 1000
    stability_runs: int = 3
    commit_threshold: float = 0.75
    seed: int = 13
    use_rules: bool = True
    judge_n: int = 40  # facts sent to the judge model for tier 4, when the backend has one
    subsample: bool = True  # also run discovery on 85% subsamples (reported, not gated; three more discoveries)
    stability_resamples: int = 400  # pairs of disjoint reading subsets averaged when the backend makes several readings


class Gold:
    def __init__(self, data: dict[str, Any]):
        self.data = data
        self.version = data["gold_version"]
        o = data["ontology"]
        self.classes = {c["id"]: c for c in o["classes"]}
        self.relations = {r["id"]: r for r in o["relations"]}
        self.attributes = {a["id"]: a for a in o["attributes"]}
        self.entities = {e["id"]: e for e in data["entities"]}
        self.parent = {c: self.classes[c].get("parent") for c in self.classes}

    @classmethod
    def load(cls, path: str | Path) -> "Gold":
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    def is_a(self, c: str, anc: str) -> bool:
        while c:
            if c == anc:
                return True
            c = self.parent.get(c)  # type: ignore[assignment]
        return False

    def docs(self, *splits: str) -> list[dict[str, Any]]:
        return [d for d in self.data["documents"] if not splits or d["split"] in splits]

    def norm_value(self, prop: str, v: Any) -> str:
        dt = self.attributes[prop]["datatype"]
        s = str(v)
        if "@" in s:
            s = I.RegexRedactor().redact(s)[0]
            return s
        return normalize(s, None if dt in ("string", "enum") else dt)[1]


def ingest_gold(store: Store, gold: Gold, docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Ingest gold documents and locate every tagged piece in the stored (redacted) body."""
    red = I.RegexRedactor()
    out: dict[str, dict[str, Any]] = {}
    for d in docs:
        raw = (I.parse_transcript_json(d["raw"], d["id"]) if d["source_type"] == "transcript" else
               I.parse_confluence_storage(d["raw"]["storage"], d["id"], d["title"], {"date": d["date"]}))
        doc_id = I.ingest(store, raw, red)
        body = store.get(S.documents, doc_id)["body"]  # type: ignore[index]
        cursor, mentions, facts = 0, [], []
        for p in d["pieces"]:
            text, edits, _ = red.redact(p["text"])
            pos = body.find(text, cursor)
            if pos < 0:
                raise AssertionError(f"gold piece not found in {d['id']}: {text!r}")
            cursor = pos + len(text)
            for m in p["mentions"]:
                mentions.append({"doc": doc_id, "start": pos + I._remap(m["start"], edits), "end": pos + I._remap(m["end"], edits),
                                 "entity": m["entity"], "kind": m["kind"]})
            for f in p["facts"]:
                o = f["o"] if "o" in f else gold.norm_value(f["p"], f["v"])
                facts.append({"doc": doc_id, "s": f["s"], "p": f["p"], "o": o, "kind": f["kind"], "status": f["status"],
                              "start": pos, "end": pos + len(text)})
        out[d["id"]] = {"doc_id": doc_id, "mentions": mentions, "facts": facts, "source_type": d["source_type"],
                        "split": d["split"]}
    return out


def seed_gold_ontology(store: Store, gold: Gold) -> None:
    """Gold-schema setting: the extractor is given O* (labels, definitions, a few curated aliases)."""
    ops: list[dict[str, Any]] = []
    order = sorted(gold.classes, key=lambda c: len([1 for a in gold.classes if gold.is_a(c, a)]))
    for cid in order:
        c = gold.classes[cid]
        ops.append({"op": "add_class", "id": cid, "label": c["label"], "definition": c["definition"],
                    "aliases": c.get("aliases") or [], "parent": c.get("parent")})
    for r in gold.relations.values():
        ops.append({"op": "add_property", "id": r["id"], "kind": "object", "label": r["label"], "domain": r["domain"],
                    "range": r["range"], "cardinality": r["cardinality"], "definition": r["definition"], "aliases": r["aliases"]})
    for a in gold.attributes.values():
        ops.append({"op": "add_property", "id": a["id"], "kind": "data", "label": a["label"], "domain": a["domain"],
                    "range": a["datatype"], "cardinality": "one", "definition": a["definition"],
                    "aliases": a.get("aliases", []), "enum_values": a.get("enum_values", [])})
        if a.get("key"):
            ops.append({"op": "set_key", "target": a["domain"], "property": a["id"]})
    for x, y in gold.data["ontology"]["disjoint"]:
        ops.append({"op": "set_disjoint", "a": x, "b": y, "value": True})
    cs = store.insert(S.change_sets, status="accepted", kind="seed", author="gold", base_version="0.0.0", rationale="gold schema")
    _, failed, _ = store.apply_ops(ops, "seed", "gold", cs)
    assert not failed, failed


# ---- linking and alignment ---------------------------------------------------------------------

def _pred_mentions(store: Store, doc_ids: set[str]) -> list[dict[str, Any]]:
    out = []
    for m in store.rows(S.mentions):
        if m["doc_id"] in doc_ids:
            e = store.entity(m["entity_id"])
            if e:
                out.append({"doc": m["doc_id"], "start": m["start"], "end": m["end"], "entity": e["id"], "class": e["class_id"]})
    return out


def _live_assertions(store: Store) -> list[dict[str, Any]]:
    return [a for a in store.rows(S.assertions) if a["status"] in ("committed", "pending", "superseded")]


def build_alignment(store: Store, onto: Ontology, gold: Gold, located: dict[str, dict[str, Any]], cfg: EvalConfig,
                    embedder: Any) -> tuple[Alignment, dict[str, str], list[tuple], dict[str, list[Element]]]:
    doc_ids = {v["doc_id"] for v in located.values()}
    gold_ments = [m for v in located.values() for m in v["mentions"] if m["kind"] != "pronoun"]
    pred_ments = _pred_mentions(store, doc_ids)
    ents = {e["id"]: e for e in store.active_entities()}
    link, pairs = link_entities(pred_ments, gold_ments, {k: e["name"] for k, e in ents.items()},
                                {k: e["name"] for k, e in gold.entities.items()})
    seen_gold = {m["entity"] for m in gold_ments} | {f["s"] for v in located.values() for f in v["facts"]}
    # extensions
    pc_ext: dict[str, set] = defaultdict(set)
    for eid, e in ents.items():
        if eid in link:
            cid = onto.resolve(e["class_id"])
            for c in [cid, *onto.ancestors(cid or "")]:
                pc_ext[c].add(link[eid])  # type: ignore[index]
    pr_ext: dict[str, set] = defaultdict(set)
    for a in _live_assertions(store):
        if a["assertion_status"] != "asserted" or a["subject_id"] not in link:
            continue
        pid = onto.resolve(a["property_id"])
        if a["object_id"]:
            if a["object_id"] in link:
                pr_ext[pid].add((link[a["subject_id"]], link[a["object_id"]]))  # type: ignore[index]
        else:
            pr_ext[pid].add((link[a["subject_id"]], a["value_norm"]))  # type: ignore[index]
    g_ext: dict[str, set] = defaultdict(set)
    for v in located.values():
        for f in v["facts"]:
            if f["status"] == "asserted":
                g_ext[f["p"]].add((f["s"], f["o"]))
    el: dict[str, list[Element]] = {
        "pred_class": [Element(c.id, c.label, c.aliases, pc_ext.get(c.id, set()), parent=c.parent, definition=c.definition)
                       for c in onto.active_classes()],
        "gold_class": [Element(c["id"], c["label"], c.get("aliases") or [],
                               {e for e in seen_gold if gold.is_a(gold.entities[e]["cls"], c["id"])}, parent=c.get("parent"))
                       for c in gold.classes.values()],
        "pred_relation": [Element(p.id, p.label, p.aliases, pr_ext.get(p.id, set()), p.domain, p.range)
                          for p in onto.active_properties("object")],
        "gold_relation": [Element(r["id"], r["label"], r["aliases"], g_ext.get(r["id"], set()), r["domain"], r["range"])
                          for r in gold.relations.values()],
        "pred_attribute": [Element(p.id, p.label, p.aliases, pr_ext.get(p.id, set()), p.domain, p.range)
                           for p in onto.active_properties("data")],
        "gold_attribute": [Element(a["id"], a["label"], a.get("aliases", []), g_ext.get(a["id"], set()), a["domain"], a["datatype"])
                           for a in gold.attributes.values()],
    }
    al = Alignment(cfg.theta, cfg.alpha, embedder.version)
    al.pairs["class"] = match(el["pred_class"], el["gold_class"], embedder, cfg.theta, cfg.alpha)
    al.pairs["relation"] = match(el["pred_relation"], el["gold_relation"], embedder, cfg.theta, cfg.alpha, allow_inverse=True)
    al.pairs["attribute"] = match(el["pred_attribute"], el["gold_attribute"], embedder, cfg.theta, cfg.alpha)
    return al, link, pairs, el


# ---- tier 1 -----------------------------------------------------------------------------------------

def schema_metrics(onto: Ontology, gold: Gold, al: Alignment, el: dict[str, list[Element]], embedder: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    cm = {p: g for p, (g, _, _) in al.pairs["class"].items()}
    for kind in ("class", "relation", "attribute"):
        pred, gl = el[f"pred_{kind}"], el[f"gold_{kind}"]
        fuzzy = al.pairs[kind]
        strict = strict_match(pred, gl)
        out[kind] = {"strict": M.prf(len(strict), len(pred), len(gl)), "fuzzy": M.prf(len(fuzzy), len(pred), len(gl)),
                     "continuous": M.prf(round(sum(s for _, s, _ in fuzzy.values()), 4), len(pred), len(gl))}
        if kind != "class":
            gby = {g.id: g for g in gl}
            typed = 0
            for p in pred:
                if p.id not in fuzzy:
                    continue
                g, _, inv = fuzzy[p.id]
                dom, rng = (p.range, p.domain) if inv else (p.domain, p.range)
                ok_dom = cm.get(dom or "") == gby[g].domain
                ok_rng = cm.get(rng or "") == gby[g].range if kind == "relation" else p.range == gby[g].range or (
                    {p.range, gby[g].range} <= {"string", "enum"})
                typed += ok_dom and ok_rng
            out[kind]["typed"] = M.prf(typed, len(pred), len(gl))
            out[kind]["inverse_matched"] = sum(1 for _, _, inv in fuzzy.values() if inv)
        labels_ok = sum(1 for p in pred if p.id in fuzzy and norm_label(p.label) == norm_label(next(g for g in gl if g.id == fuzzy[p.id][0]).label))
        out[kind]["label_exact_on_matched"] = round(labels_ok / len(fuzzy), 4) if fuzzy else None
    pp = {c.id: c.parent for c in onto.active_classes()}
    tax = M.taxonomic_f1(pp, gold.parent, cm)
    recall = out["class"]["fuzzy"]["r"]
    out["taxonomy"] = {**tax, "tf_prime": round(M.hmean(tax["tf"], recall), 4), "edge": M.edge_f1(pp, gold.parent, cm),
                       "motif_distance": M.motif_distance(pp, gold.parent),
                       "pred_shape": M.shape(pp), "gold_shape": M.shape(gold.parent)}
    out["taxonomy"]["depth_error"] = round(abs(out["taxonomy"]["pred_shape"]["mean_depth"] - out["taxonomy"]["gold_shape"]["mean_depth"]), 3)
    out["taxonomy"]["branching_error"] = round(abs(out["taxonomy"]["pred_shape"]["mean_branching"] - out["taxonomy"]["gold_shape"]["mean_branching"]), 3)
    pcs = el["pred_class"]
    kids = {c.parent for c in onto.active_classes() if c.parent}
    orphans = [c for c in pcs if not c.parent and c.id not in kids and not c.ext]
    vec = {c.id: embedder.embed(c.label) for c in pcs}
    red = sum(1 for i, a in enumerate(pcs) for b in pcs[i + 1:] if cosine(vec[a.id], vec[b.id]) >= 0.9)
    gal = {g.id: set(map(norm_label, g.aliases)) for g in el["gold_class"]}
    syn_hit = syn_all = 0
    for p in pcs:
        if p.id in cm:
            have = set(map(norm_label, [p.label, *p.aliases]))
            syn_all += len(gal[cm[p.id]])
            syn_hit += len(gal[cm[p.id]] & have)
    out["structure"] = {"orphan_rate": round(len(orphans) / len(pcs), 4) if pcs else 0.0,
                        "redundant_pairs": red, "multi_parent_rate": 0.0,
                        "synonym_recall": round(syn_hit / syn_all, 4) if syn_all else None,
                        "properties_without_definition": sum(1 for p in onto.active_properties() if not p.definition)}
    return out


# ---- tier 2 and tier 4 --------------------------------------------------------------------------------

def _pred_triples(store: Store, onto: Ontology, al: Alignment, link: dict[str, str]) -> dict[str, list[dict[str, Any]]]:
    """Predicted facts per document, mapped into gold ids where the alignment allows."""
    by_doc: dict[str, list[dict[str, Any]]] = defaultdict(list)
    ev_by: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in store.rows(S.evidence, S.evidence.c.target_kind == "assertion"):
        ev_by[e["target_id"]].append(e)
    for a in _live_assertions(store):
        pid = onto.resolve(a["property_id"]) or a["property_id"]
        prop = onto.properties.get(pid)
        kind = "rel" if a["object_id"] else "attr"
        gp = al.gold_of("relation" if kind == "rel" else "attribute", pid) or f"?{prop.label if prop else pid}"
        s = link.get(a["subject_id"], f"?{a['subject_id']}")
        o = link.get(a["object_id"], f"?{a['object_id']}") if a["object_id"] else a["value_norm"]
        if kind == "rel" and al.inverse(pid):
            s, o = o, s
        rec = {"id": a["id"], "s": s, "p": gp, "o": o, "kind": kind, "status": a["assertion_status"],
               "state": a["status"], "confidence": a["confidence"], "violations": (a["features"] or {}).get("violations", []),
               "label": prop.label if prop else pid}
        for e in ev_by.get(a["id"], []):
            by_doc[e["doc_id"]].append({**rec, "start": e["start"], "end": e["end"], "quote": e["quote"]})
    return by_doc


def instance_metrics(store: Store, onto: Ontology, gold: Gold, al: Alignment, link: dict[str, str], pairs: list[tuple],
                     located: dict[str, dict[str, Any]], eval_docs: list[str], cfg: EvalConfig,
                     known_before: set[str] | None = None, link_before: dict[str, str] | None = None) -> dict[str, Any]:
    by_doc = _pred_triples(store, onto, al, link)
    all_gold = {(f["s"], f["p"], f["o"], f["status"]) for v in located.values() for f in v["facts"]}
    per_doc, errors = [], {"false_positive": [], "false_negative": []}
    status_hit = status_all = false_assert = nonasserted_gold = 0
    attr_exact = attr_tol = attr_gold = 0
    prov_ok = prov_all = 0
    halluc = Counter()
    unjudged: set[str] = set()
    conf_rows: list[tuple[float, bool, str]] = []
    for gid in eval_docs:
        v = located[gid]
        d = v["doc_id"]
        preds = by_doc.get(d, [])
        gf = v["facts"]
        gset = {(f["s"], f["p"], f["o"]) for f in gf if f["status"] == "asserted"}
        pset = {(p["s"], p["p"], p["o"]) for p in preds if p["status"] == "asserted"}
        counts = {}
        for kind in ("rel", "attr", "all"):
            g_k = {t for t in gset if kind == "all" or (t[1] in gold.relations) == (kind == "rel")}
            p_k = {(p["s"], p["p"], p["o"]) for p in preds if p["status"] == "asserted" and (kind == "all" or p["kind"] == kind)}
            counts[kind] = (len(g_k & p_k), len(p_k), len(g_k))
        per_doc.append({"doc": gid, "source_type": v["source_type"], **counts})
        for t in sorted(pset - gset)[:3]:
            q = next(p["quote"] for p in preds if (p["s"], p["p"], p["o"]) == t)
            errors["false_positive"].append({"doc": gid, "triple": list(map(str, t)), "quote": q})
        for t in sorted(gset - pset)[:3]:
            errors["false_negative"].append({"doc": gid, "triple": list(map(str, t))})
        # attributes: exact and tolerant value match
        for f in gf:
            if f["status"] == "asserted" and f["kind"] == "attr":
                attr_gold += 1
                same_sp = [p for p in preds if p["kind"] == "attr" and p["status"] == "asserted" and (p["s"], p["p"]) == (f["s"], f["p"])]
                attr_exact += any(p["o"] == f["o"] for p in same_sp)
                attr_tol += any(tolerant_equal(str(p["o"]), str(f["o"]), gold.attributes[f["p"]]["datatype"]) for p in same_sp)
        # assertion status
        pred_status = defaultdict(set)
        for p in preds:
            pred_status[(p["s"], p["p"], p["o"])].add(p["status"])
        for f in gf:
            st = pred_status.get((f["s"], f["p"], f["o"]))
            if st:
                status_all += 1
                status_hit += f["status"] in st
            if f["status"] != "asserted":
                nonasserted_gold += 1
                false_assert += bool(st and "asserted" in st and f["status"] not in st)
        # grounding: does the cited span entail the fact, and is the fact supported anywhere?
        seen: set[str] = set()
        for p in preds:
            if str(p["p"]).startswith("?"):  # property with no gold counterpart: gold cannot judge entailment
                unjudged.add(p["id"])
                continue
            key = (p["s"], p["p"], p["o"], p["status"])
            entailed = any((f["s"], f["p"], f["o"], f["status"]) == key and f["start"] < p["end"] and p["start"] < f["end"] for f in gf)
            prov_all += 1
            prov_ok += entailed
            if p["id"] in seen:
                continue
            seen.add(p["id"])
            correct = key in all_gold
            conf_rows.append((p["confidence"], correct, p["state"]))
            if not correct:
                s_ok = any(g[1:] == key[1:] for g in all_gold)
                r_ok = any((g[0], g[2], g[3]) == (key[0], key[2], key[3]) for g in all_gold)
                o_ok = any((g[0], g[1], g[3]) == (key[0], key[1], key[3]) for g in all_gold)
                st_ok = any(g[:3] == key[:3] for g in all_gold)
                halluc["status" if st_ok else "object" if o_ok else "relation" if r_ok else "subject" if s_ok else "unsupported"] += 1
            halluc["total"] += 1

    def micro(kind: str, rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        rows = per_doc if rows is None else rows
        c = [r[kind] for r in rows]
        res = M.prf(sum(x[0] for x in c), sum(x[1] for x in c), sum(x[2] for x in c))
        f1s = [M.prf(*x)["f1"] for x in c if x[1] or x[2]]
        res["macro_f1"] = round(sum(f1s) / len(f1s), 4) if f1s else 0.0
        res["ci95"] = M.bootstrap_ci(c, M.micro_f1, cfg.bootstrap, cfg.seed)
        return res

    out: dict[str, Any] = {"triples": {k: micro(k) for k in ("all", "rel", "attr")},
                           "slices": {st: {"all": micro("all", [r for r in per_doc if r["source_type"] == st])}
                                      for st in sorted({r["source_type"] for r in per_doc})},
                           "attributes": {"exact_recall": round(attr_exact / attr_gold, 4) if attr_gold else None,
                                          "tolerant_recall": round(attr_tol / attr_gold, 4) if attr_gold else None},
                           "assertion_status": {"accuracy": round(status_hit / status_all, 4) if status_all else None, "n": status_all,
                                                "false_assert_rate": round(false_assert / nonasserted_gold, 4) if nonasserted_gold else None}}
    # mentions and entity resolution over the evaluated documents
    eval_ids = {located[g]["doc_id"] for g in eval_docs}
    gm = [m for g in eval_docs for m in located[g]["mentions"] if m["kind"] != "pronoun"]
    pm = [m for m in _pred_mentions(store, eval_ids)]
    cm = {p: g for p, (g, _, _) in al.pairs["class"].items()}
    gkey = {(m["doc"], m["start"], m["end"]): m for m in gm}
    strict = sum(1 for p in pm if (g := gkey.get((p["doc"], p["start"], p["end"]))) and cm.get(onto.resolve(p["class"]) or "") == gold.entities[g["entity"]]["cls"])
    ev_pairs = [(p, g, ov) for p, g, ov in pairs if p["doc"] in eval_ids and g["kind"] != "pronoun"]
    relaxed = sum(1 for p, g, _ in ev_pairs if (gc := cm.get(onto.resolve(p["class"]) or "")) and gold.is_a(gold.entities[g["entity"]]["cls"], gc))
    out["mentions"] = {"strict_typed": M.prf(strict, len(pm), len(gm)), "relaxed_typed": M.prf(relaxed, len(pm), len(gm)),
                       "relaxed_untyped": M.prf(len({(g["doc"], g["start"]) for _, g, _ in ev_pairs}), len(pm), len(gm))}
    gold_cl = {(m["doc"], m["start"], m["end"]): m["entity"] for m in gm}
    pred_cl = {(g["doc"], g["start"], g["end"]): p["entity"] for p, g, _ in ev_pairs}
    out["entity_resolution"] = M.conll(pred_cl, gold_cl)
    hs = {c for c, v in gold.classes.items() if v.get("high_stakes")}
    spread: dict[str, set] = defaultdict(set)
    for p, g, _ in pairs:
        if any(gold.is_a(gold.entities[g["entity"]]["cls"], h) for h in hs):
            spread[p["entity"]].add(g["entity"])
    out["entity_resolution"]["false_merge_rate_high_stakes"] = round(sum(1 for s in spread.values() if len(s) > 1) / len(spread), 4) if spread else None
    out["entity_resolution"]["high_stakes_entities"] = len(spread)
    if known_before is not None and link_before is not None:  # linking new mentions against the existing KB
        gold_known = set(link_before.values())
        inkb_tp = inkb_pred = inkb_gold = nil_tp = nil_pred = nil_gold = 0
        matched = {(g["doc"], g["start"], g["end"]): p["entity"] for p, g, _ in ev_pairs}
        for m in gm:
            pe = matched.get((m["doc"], m["start"], m["end"]))
            g_in = m["entity"] in gold_known
            inkb_gold += g_in
            nil_gold += not g_in
            if pe is None:
                continue
            if pe in known_before:
                inkb_pred += 1
                inkb_tp += g_in and link_before.get(pe) == m["entity"]
            else:
                nil_pred += 1
                nil_tp += not g_in
        out["entity_linking"] = {"inkb": M.prf(inkb_tp, inkb_pred, inkb_gold), "nil": M.prf(nil_tp, nil_pred, nil_gold)}
    live = [a for a in _live_assertions(store)]
    out["conformance"] = {"relation_level": 1.0 if live else None,
                          "typed": round(sum(1 for a in live if not (a["features"] or {}).get("violations")) / len(live), 4) if live else None}
    n = halluc.pop("total", 0)
    out["grounding"] = {"provenance_precision": round(prov_ok / prov_all, 4) if prov_all else None, "n_cited_spans": prov_all,
                        "hallucination_rate": round(sum(halluc.values()) / n, 4) if n else None, "n_facts": n,
                        "hallucination_split": dict(halluc), "unjudged_facts_unaligned_property": len(unjudged),
                        "note": "exact on synthetic gold (span entailment is known) for facts whose property aligns to gold; facts of "
                                "unaligned properties are counted in T1 and T2 precision, not here; production uses an NLI or LLM judge"}
    thr = cfg.commit_threshold
    avail = [(c, ok) for c, ok, state in conf_rows if state in ("committed", "superseded")]
    committed = [(c, ok) for c, ok in avail if c >= thr]  # available and not flagged for a look
    flagged = [(c, ok) for c, ok in avail if c < thr]     # available at once, with an open review item
    held = [(c, ok) for c, ok, state in conf_rows if state == "pending"]  # schema violation or conflicting value
    share = lambda xs: round(sum(not ok for _, ok in xs) / len(xs), 4) if xs else None  # noqa: E731
    out["confidence"] = {"calibration": M.ece([c for c, _, _ in conf_rows], [ok for _, ok, _ in conf_rows]),
                         "auto_commit": {"n": len(committed), "precision": round(sum(ok for _, ok in committed) / len(committed), 4) if committed else None,
                                         "wilson_lower_95": M.wilson_lower(sum(ok for _, ok in committed), len(committed))},
                         "available": {"n": len(avail), "share_of_all_facts": round(len(avail) / len(conf_rows), 4) if conf_rows else None,
                                       "precision": round(sum(ok for _, ok in avail) / len(avail), 4) if avail else None},
                         "review_queue": {"n": len(flagged) + len(held), "flagged_but_available": len(flagged), "held": len(held),
                                          "share_needing_change": share(flagged + held)}}
    out["per_doc"] = per_doc
    out["errors"] = {k: v[:30] for k, v in errors.items()}
    return out


# ---- competency questions ---------------------------------------------------------------------------------

def _gold_graph(gold: Gold, located: dict[str, dict[str, Any]]):
    from rdflib import RDF, Graph, Literal, Namespace

    G = Namespace("https://gold.example/")
    g = Graph()
    seen = {m["entity"] for v in located.values() for m in v["mentions"]}
    for e in seen:
        c = gold.entities[e]["cls"]
        while c:
            g.add((G[_q(e)], RDF.type, G[c]))
            c = gold.parent.get(c)
    evid = {(f["s"], f["p"], f["o"]) for v in located.values() for f in v["facts"] if f["status"] == "asserted"}
    stale = {(f["s"], f["p"], f["o"]) for f in gold.data["facts"] if f.get("valid_to") and "o" in f}
    for s, p, o in evid - stale:
        g.add((G[_q(s)], G[p], G[_q(o)] if p in gold.relations else Literal(str(o))))
    return g, G


def _q(s: str) -> str:
    from urllib.parse import quote

    return quote(str(s), safe="")


def competency_coverage(store: Store, onto: Ontology, gold: Gold, al: Alignment, link: dict[str, str],
                        located: dict[str, dict[str, Any]], cfg: EvalConfig) -> dict[str, Any]:
    """Each question is a SPARQL query over O*, rewritten through the alignment and run on the predicted KB."""
    from urllib.parse import unquote

    gg, G = _gold_graph(gold, located)
    pg = kb_graph(store, onto)
    rev: dict[str, list[str]] = defaultdict(list)
    for pe, ge in link.items():
        rev[ge].append(pe)
    rng = random.Random(cfg.seed)
    results, answerable = [], 0

    def patterns(spec: dict[str, Any], side: str) -> list[str] | None:
        tr: list[tuple[str, str, str]] = []
        if "cls" in spec:
            c = f"<{G[spec['cls']]}>" if side == "gold" else (f"<{iri(al.pred_of('class', spec['cls']))}>" if al.pred_of("class", spec["cls"]) else None)
            return None if c is None else [f"?x a {c} ."]
        for prop, var in spec.get("path", []):
            tr.append((spec["s"], prop, var))
        if "then" in spec:
            tr.append(spec["then"])
        out = []
        for s, p, o in tr:
            if side == "gold":
                out.append(f"{s} <{G[p]}> {o} .")
                continue
            kind = "relation" if p in gold.relations else "attribute"
            pp = al.pred_of(kind, p)
            if pp is None:
                return None
            if kind == "relation" and al.inverse(pp):
                s, o = o, s
            out.append(f"{s} <{iri(pp)}> {o} .")
        return out

    for spec in gold.data["competency_questions"]:
        binds: list[Any] = [None]
        if "bind" in spec:
            pool = sorted(e for e in {m["entity"] for v in located.values() for m in v["mentions"]}
                          if gold.is_a(gold.entities[e]["cls"], spec["bind"][1]))
            binds = rng.sample(pool, min(4, len(pool)))
        for b in binds:
            sel = spec["select"]
            gp, pp = patterns(spec, "gold"), patterns(spec, "pred")
            flt_g = flt_p = ""
            if b is not None:
                flt_g = f"VALUES {spec['bind'][0]} {{ <{G[_q(b)]}> }}"
                flt_p = f"VALUES {spec['bind'][0]} {{ {' '.join(f'<{RES[p]}>' for p in rev.get(b, []))} }}"
            if "bindlit" in spec:
                flt_g = flt_p = f"FILTER(STR({spec['bindlit'][0]}) = \"{spec['bindlit'][1]}\")"
            want = {unquote(str(r[0]).replace(str(G), "")) for r in gg.query(f"SELECT DISTINCT {sel} WHERE {{ {' '.join(gp)} {flt_g} }}")}  # type: ignore[arg-type]
            if not want:
                continue
            answerable += 1
            got: set[str] = set()
            if pp is not None and not (b is not None and not rev.get(b)):
                for r in pg.query(f"SELECT DISTINCT {sel} WHERE {{ {' '.join(pp)} {flt_p} }}"):
                    v = str(r[0])  # type: ignore[index]
                    got.add(link.get(v.replace(str(RES), ""), v) if v.startswith(str(RES)) else v)
            inter = len(want & got)
            p_, r_ = (inter / len(got) if got else 0.0), inter / len(want)
            results.append({"question": spec["text"], "bound": b, "rewritable": pp is not None, "correct": want == got,
                            "answer_f1": round(M.hmean(p_, r_), 4), "n_expected": len(want), "n_returned": len(got)})
    n = len(results)
    return {"coverage": round(sum(r["correct"] for r in results) / n, 4) if n else None, "n_questions": n,
            "rewritable": round(sum(r["rewritable"] for r in results) / n, 4) if n else None,
            "mean_answer_f1": round(sum(r["answer_f1"] for r in results) / n, 4) if n else None, "questions": results}


def judge_sample(store: Store, backend: Any, cfg: EvalConfig) -> dict[str, Any]:
    """Tier 4 without gold: a stronger model reads each cited span alone and says whether it entails the fact."""
    from ..backends.base import RawFact

    onto = store.ontology()
    live = [a for a in _live_assertions(store) if a["origin"] == "agent"]
    random.Random(cfg.seed).shuffle(live)
    rows, ok = [], 0
    for a in live[: cfg.judge_n]:
        ev = store.evidence_for(a["id"])
        s, o, p = store.entity(a["subject_id"]), store.entity(a["object_id"]) if a["object_id"] else None, onto.properties.get(a["property_id"])
        if not ev or s is None or p is None:
            continue
        fact = RawFact(subject=s["name"], predicate=p.label, object=o["name"] if o else None, value=None if o else str(a["value_norm"]),
                       status=a["assertion_status"])
        entailed, reason = backend.judge_entailment(fact, evidence_text(ev[0]))
        ok += entailed
        rows.append({"fact": [s["name"], p.label, o["name"] if o else a["value_norm"], a["assertion_status"]],
                     "span": ev[0]["quote"], "context": ev[0].get("context"), "entailed": entailed, "reason": reason})
    return {"n": len(rows), "provenance_precision_judged": round(ok / len(rows), 4) if rows else None,
            "judge_model": getattr(getattr(backend, "cfg", None), "models", {}).get("judge"),
            "not_entailed": [r for r in rows if not r["entailed"]][:20]}


# ---- orchestration ------------------------------------------------------------------------------------------

def _class_keys(o: Ontology) -> tuple[set, set]:
    cls = {norm_label(c.label) for c in o.active_classes()}
    lab = {c.id: norm_label(c.label) for c in o.classes.values()}
    edges = {("isa", lab[c.id], lab[c.parent]) for c in o.active_classes() if c.parent}
    # a property is identified by its predicate key, as it is when a later run binds a wording to an existing
    # property: "is evaluating" and "evaluates" are the same label for this purpose
    edges |= {("prop", lab[p.domain], pred_key(p.label), lab.get(p.range, p.range)) for p in o.active_properties()}
    return cls, edges


def run_end_to_end(gold: Gold, backend_factory: Callable[[], StepBackend], cfg: EvalConfig,
                   discovery_params: Params | None = None) -> dict[str, Any]:
    """Discover on train, accept everything unreviewed (the no-human setting), populate train then the
    evaluation split, and score every tier. Returns results plus the live store for further experiments."""
    embedder = HashEmbedder()
    store = Store()
    train, evald = gold.docs("train"), gold.docs(cfg.split)
    located = ingest_gold(store, gold, train + evald)
    train_ids = [located[d["id"]]["doc_id"] for d in train]
    eval_ids = [located[d["id"]]["doc_id"] for d in evald]
    backend = backend_factory()
    disc = Discovery(store, backend, discovery_params, embedder).run(train_ids)
    review = Review(store, backend)
    if disc["changeset_id"]:
        review.decide_changeset(disc["changeset_id"], [], "eval:auto-accept", accept_rest=True)
    onto = store.ontology()
    pp = PopParams(commit_threshold=cfg.commit_threshold, use_rules=cfg.use_rules)
    pop_train = Population(store, backend, pp, embedder).run(train_ids)
    known_before = {e["id"] for e in store.active_entities()}
    train_located = {d["id"]: located[d["id"]] for d in train}
    _, link_before, _, _ = build_alignment(store, onto, gold, train_located, cfg, embedder)
    pop_eval = Population(store, backend, pp, embedder).run(eval_ids)
    al, link, pairs, el = build_alignment(store, onto, gold, located, cfg, embedder)
    res: dict[str, Any] = {
        "t1_schema": schema_metrics(onto, gold, al, el, embedder),
        "t2_instances": instance_metrics(store, onto, gold, al, link, pairs, located, [d["id"] for d in evald], cfg,
                                         known_before, link_before),
        "t3_validity": {k: v for k, v in validate_all(store).items() if k != "violations"},
        "competency": competency_coverage(store, onto, gold, al, link, located, cfg),
        "runs": {"discovery": disc, "population_train": pop_train, "population_eval": pop_eval},
        "alignment": al.to_dict(), "usage": backend.usage.model_dump(),
        "counts": {"train_docs": len(train), "eval_docs": len(evald), "classes": len(onto.active_classes()),
                   "properties": len(onto.active_properties()), "entities": len(store.active_entities()),
                   "assertions": store.count(S.assertions)},
    }
    if cfg.judge_n and hasattr(backend, "judge_entailment"):
        res["t4_judge"] = judge_sample(store, backend, cfg)
        res["usage"] = backend.usage.model_dump()
    res["t1_schema"]["competency_coverage"] = res["competency"]["coverage"]
    res["_store"], res["_located"], res["_link"], res["_alignment"] = store, located, link, al
    return res


def run_gold_schema(gold: Gold, backend_factory: Callable[[], StepBackend], cfg: EvalConfig) -> dict[str, Any]:
    """Gold-schema setting: the extractor is given O*, which isolates instance extraction."""
    embedder = HashEmbedder()
    store = Store()
    train, evald = gold.docs("train"), gold.docs(cfg.split)
    located = ingest_gold(store, gold, train + evald)
    seed_gold_ontology(store, gold)
    onto = store.ontology()
    backend = backend_factory()
    pp = PopParams(commit_threshold=cfg.commit_threshold, use_rules=cfg.use_rules)
    Population(store, backend, pp, embedder).run([located[d["id"]]["doc_id"] for d in train])
    known_before = {e["id"] for e in store.active_entities()}
    _, link_before, _, _ = build_alignment(store, onto, gold, {d["id"]: located[d["id"]] for d in train}, cfg, embedder)
    Population(store, backend, pp, embedder).run([located[d["id"]]["doc_id"] for d in evald])
    al, link, pairs, _ = build_alignment(store, onto, gold, located, cfg, embedder)
    for kind, ids in (("class", gold.classes), ("relation", gold.relations), ("attribute", gold.attributes)):
        al.pairs[kind] = {i: (i, 1.0, False) for i in ids}  # identity: the schema is the gold schema
    res = {"t2_instances": instance_metrics(store, onto, gold, al, link, pairs, located, [d["id"] for d in evald], cfg,
                                            known_before, link_before),
           "t3_validity": {k: v for k, v in validate_all(store).items() if k != "violations"},
           "competency": competency_coverage(store, onto, gold, al, link, located, cfg), "usage": backend.usage.model_dump()}
    res["_store"], res["_located"], res["_link"], res["_alignment"] = store, located, link, al
    return res


def run_stability(gold: Gold, backend_factory: Callable[[], StepBackend], cfg: EvalConfig, subsample: bool | None = None) -> dict[str, Any]:
    """Seed stability. Gate: the same train corpus in a different document order (and, for a sampling
    backend, a different seed). Also reported, not gated: discovery on 85% subsamples of the corpus.

    A backend whose discovery merges K independent readings gives 3K readings over the three runs. They are
    exchangeable samples of the same corpus, so every pair of disjoint K-subsets is a pair of possible runs.
    The mean Jaccard over many such pairs estimates the same quantity as the three-run number, with far less
    noise and no further model call; when it is available the gate reads that mean (`resampled`)."""
    train = gold.docs("train")
    subsample = cfg.subsample if subsample is None else subsample

    def one(docs: list[dict[str, Any]], salt: str = "") -> tuple[set, set, list[Any]]:
        store = Store()
        located = ingest_gold(store, gold, docs)
        backend = backend_factory()
        if salt and hasattr(getattr(backend, "cfg", None), "cache_salt"):
            backend.cfg.cache_salt = salt  # a sampling backend must answer afresh, not replay its cache
        d = Discovery(store, backend)
        r = d.run([located[x["id"]]["doc_id"] for x in docs])
        if r["changeset_id"]:
            Review(store, backend).decide_changeset(r["changeset_id"], [], "eval", accept_rest=True)
        return (*_class_keys(store.ontology()), list(getattr(d, "views", []) or []))

    same, sub = [], []
    for i in range(cfg.stability_runs):
        rng = random.Random(cfg.seed + i)
        docs = list(train)
        rng.shuffle(docs)
        same.append(one(docs, f"seed{i}" if i else ""))
        if subsample:
            sub.append(one([d for d in docs if "glossary" in d["id"] or rng.random() < 0.85]))
    out = {"runs": cfg.stability_runs, "class_jaccard": M.jaccard_sets([c for c, _, _ in same]),
           "run_sets": [{"classes": sorted(c), "edges": sorted(map(list, e))} for c, e, _ in same],
           "edge_jaccard": M.jaccard_sets([e for _, e, _ in same]),
           "subsample_class_jaccard": M.jaccard_sets([c for c, _, _ in sub]) if subsample else None,
           "subsample_edge_jaccard": M.jaccard_sets([e for _, e, _ in sub]) if subsample else None,
           "method": "gate: same train corpus, shuffled order, fresh model samples for runs after the first, label-level class and edge sets; subsample: 85% samples"}
    k = len(same[0][2])
    if k > 1 and all(len(v) == k for _, _, v in same):
        out["resampled"] = resample_stability([v for _, _, vs in same for v in vs], k, cfg.stability_resamples, cfg.seed)
        out["method"] += f"; resampled: mean over pairs of disjoint {k}-subsets of the {k * len(same)} readings (the gate value)"
    return out


def resample_stability(views: list[Any], k: int, pairs: int = 400, seed: int = 13, by_k: bool = True) -> dict[str, Any]:
    """Mean class and edge Jaccard between the consensus schemas of two disjoint k-subsets of the readings."""
    import itertools

    from ..discovery import schema_of_views

    cache: dict[tuple[int, ...], tuple[set, set]] = {}

    def schema(idx: tuple[int, ...]) -> tuple[set, set]:
        if idx not in cache:
            cache[idx] = _class_keys(schema_of_views([views[i] for i in idx]))
        return cache[idx]

    def at(size: int) -> dict[str, Any]:
        combos = list(itertools.combinations(range(len(views)), size))
        ps = [(a, b) for a in combos for b in combos if a < b and not set(a) & set(b)]
        if len(ps) > pairs:
            ps = random.Random(seed).sample(ps, pairs)
        jac = lambda x, y: len(x & y) / len(x | y) if x | y else 1.0  # noqa: E731
        cj = [jac(schema(a)[0], schema(b)[0]) for a, b in ps]
        ej = sorted(jac(schema(a)[1], schema(b)[1]) for a, b in ps)
        return {"pairs": len(ps), "class_jaccard": round(sum(cj) / len(cj), 4), "edge_jaccard": round(sum(ej) / len(ej), 4),
                "edge_p10": round(ej[len(ej) // 10], 4), "edge_p90": round(ej[9 * len(ej) // 10], 4), "edge_min": round(ej[0], 4)}

    out = {"readings": len(views), "k": k, **at(k)}
    if by_k:  # how the same readings would do with fewer or more of them per run
        out["by_k"] = {str(size): at(size) for size in range(2, len(views) // 2 + 1) if size != k}
    return out


def pins(gold: Gold, cfg: EvalConfig, backend_name: str) -> dict[str, Any]:
    return {"gold_version": gold.version, "pipeline_version": PIPELINE_VERSION, "backend": backend_name,
            "embedder": HashEmbedder().version, **asdict(cfg)}


def strip_private(res: dict[str, Any]) -> dict[str, Any]:
    return {k: (strip_private(v) if isinstance(v, dict) else v) for k, v in res.items() if not k.startswith("_")}
