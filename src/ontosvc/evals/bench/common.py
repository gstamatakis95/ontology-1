"""Shared plumbing for the public benchmarks: download cache, the closed-schema runner that pushes
benchmark documents through the real population loop, name matching and micro-averaged scores."""
from __future__ import annotations

import hashlib
import html
import json
import os
import random
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ... import ingest as I
from ... import store as S
from ...population import PopParams, Population
from ...store import Store
from ...text import norm_name
from .. import metrics as M

CACHE = Path(os.environ.get("ONTOSVC_BENCH_CACHE", Path.home() / ".cache" / "ontosvc-bench"))


def fetch(name: str, url: str, gunzip: bool = False) -> Path:
    """Download one benchmark file into the cache (once) and return its path."""
    path = CACHE / name
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(url, headers={"User-Agent": "ontosvc-bench"})
        with urllib.request.urlopen(req, timeout=180) as r:  # noqa: S310 (fixed https URLs from the registry)
            data = r.read()
        if gunzip:
            import gzip

            data = gzip.decompress(data)
        path.write_bytes(data)
    return path


def stable_sample(items: list[Any], n: int | None, seed: int, key: Callable[[Any], str]) -> list[Any]:
    """A reproducible subsample that does not depend on file order: sort by a salted hash of the item key."""
    ranked = sorted(items, key=lambda x: hashlib.sha256(f"{seed}:{key(x)}".encode()).hexdigest())
    return ranked if n is None else ranked[:n]


@dataclass
class Schema:
    """A benchmark's relation inventory, expressed as an ontology the service can be seeded with."""
    classes: list[dict[str, Any]]  # id, label, definition, parent
    relations: list[dict[str, Any]]  # id, label, definition, domain, range, aliases, literal (bool), inverse_of, symmetric
    root: str = "thing"


@dataclass
class Doc:
    id: str
    kind: str  # transcript | page
    turns: list[dict[str, str]] = field(default_factory=list)
    text: str = ""
    title: str = ""
    focus: list[str] = field(default_factory=list)  # argument names the benchmark supplies (standard settings only)
    focus_pairs: list[list[str]] = field(default_factory=list)  # argument pairs the benchmark supplies


@dataclass
class Pred:
    s: list[str]  # subject name and aliases
    p: str  # benchmark relation id
    o: list[str]  # object name and aliases, or [raw literal, normalised literal]
    status: str
    confidence: float
    state: str
    quote: str = ""
    context: str = ""


def seed(store: Store, schema: Schema) -> dict[str, str]:
    """Seed the benchmark ontology. A relation whose object may be a literal gets a data property as well as an
    object property, so that the extractor may report it either way. Returns property id -> benchmark relation id."""
    ops: list[dict[str, Any]] = []
    back: dict[str, str] = {}
    for c in schema.classes:
        ops.append({"op": "add_class", "id": c["id"], "label": c["label"], "definition": c.get("definition", ""),
                    "aliases": c.get("aliases", []), "parent": c.get("parent")})
    for i, r in enumerate(schema.relations):
        pid = f"p{i}"
        back[pid] = r["id"]
        ops.append({"op": "add_property", "id": pid, "kind": "object", "label": r["label"], "domain": r.get("domain") or schema.root,
                    "range": r.get("range") or schema.root, "cardinality": "many", "definition": r.get("definition", ""),
                    "aliases": r.get("aliases", [])})
        if r.get("literal"):
            back[pid + "d"] = r["id"]
            ops.append({"op": "add_property", "id": pid + "d", "kind": "data", "label": r["label"], "domain": r.get("domain") or schema.root,
                        "range": "string", "cardinality": "many", "definition": r.get("definition", ""), "aliases": r.get("aliases", [])})
    cs = store.insert(S.change_sets, status="accepted", kind="seed", author="benchmark", base_version="0.0.0", rationale="benchmark schema")
    _, failed, _ = store.apply_ops(ops, "seed", "benchmark", cs)
    assert not failed, failed[:3]
    return back


def _ingest(store: Store, doc: Doc) -> str:
    meta: dict[str, Any] = {"focus_entities": doc.focus} if doc.focus else {}
    if doc.focus_pairs:
        meta["focus_pairs"] = doc.focus_pairs
    if doc.kind == "transcript":
        raw = I.parse_transcript_json({"id": doc.id, "title": doc.title or doc.id, "turns": doc.turns, **meta}, doc.id)
    else:
        paras = "".join(f"<p>{html.escape(p)}</p>" for p in doc.text.split("\n") if p.strip())
        raw = I.parse_confluence_storage(paras, doc.id, doc.title or doc.id, meta)
    return I.ingest(store, raw, None)


def read_preds(store: Store, back: dict[str, str]) -> list[Pred]:
    out: list[Pred] = []
    for a in store.rows(S.assertions):
        if a["status"] in ("rejected", "retracted") or a["property_id"] not in back:
            continue
        s = store.entity(a["subject_id"])
        if s is None:
            continue
        ev = store.evidence_for(a["id"])
        if a["object_id"]:
            o = store.entity(a["object_id"])
            if o is None:
                continue
            obj = [o["name"], *(o["aliases"] or [])]
        else:
            raw = a["value"]
            raw = raw.get("raw") if isinstance(raw, dict) else raw
            obj = [str(x) for x in (raw, a["value_norm"]) if x not in (None, "")]
        out.append(Pred([s["name"], *(s["aliases"] or [])], back[a["property_id"]], obj, a["assertion_status"],
                        float(a["confidence"] or 0.0), a["status"], ev[0]["quote"] if ev else "", (ev[0].get("context") or "") if ev else ""))
    return out


def run_closed(schema: Schema, docs: list[Doc], backend: Any, workers: int = 6, params: PopParams | None = None,
               log: Callable[[str], None] = print) -> dict[str, list[Pred]]:
    """Each document goes through the service's own population loop (closed-schema extraction, grounding,
    verification, entity resolution, constraints, confidence) in a store of its own, seeded with the benchmark
    schema. Documents are independent in these benchmarks, so nothing is shared between them."""
    params = params or PopParams(audit_rate=0.0, audit_rate_cold=0.0)

    def one(doc: Doc) -> tuple[str, list[Pred]]:
        store = Store()
        back = seed(store, schema)
        doc_id = _ingest(store, doc)
        Population(store, backend, params).run([doc_id])
        return doc.id, read_preds(store, back)

    out: dict[str, list[Pred]] = {}
    with ThreadPoolExecutor(workers) as pool:
        for i, (k, v) in enumerate(pool.map(one, docs)):
            out[k] = v
            if (i + 1) % 25 == 0:
                log(f"    {i + 1}/{len(docs)} documents, ${getattr(backend.usage, 'cost_usd', 0):.2f} this run")
    return out


def nk(s: str) -> str:
    """Name key for matching arguments: case, punctuation and spacing are ignored."""
    return re.sub(r"[^a-z0-9]+", "", norm_name(str(s)).lower())


def names_match(pred: list[str], gold: list[str]) -> bool:
    g = {nk(x) for x in gold} - {""}
    return any(nk(x) in g for x in pred)


def close_inverses(preds: list[Pred], schema: Schema) -> list[Pred]:
    """Entailments of the schema's inverse and symmetric axioms (what an OWL reasoner adds to the export)."""
    inv = {r["id"]: r["inverse_of"] for r in schema.relations if r.get("inverse_of")}
    sym = {r["id"] for r in schema.relations if r.get("symmetric")}
    out = list(preds)
    for p in preds:
        if p.p in sym:
            out.append(Pred(p.o, p.p, p.s, p.status, p.confidence, p.state, p.quote, p.context))
        if p.p in inv:
            out.append(Pred(p.o, inv[p.p], p.s, p.status, p.confidence, p.state, p.quote, p.context))
    return out


def prf_counts(counts: list[tuple[float, float, float]], bootstrap: int = 1000, seed: int = 13) -> dict[str, Any]:
    """Micro P, R, F1 from per-document (true positives, predicted, gold) with a document-level bootstrap interval."""
    tp, npred, ngold = (sum(c[i] for c in counts) for i in range(3))
    out = M.prf(tp, npred, ngold)
    rng = random.Random(seed)
    f1s = sorted(M.micro_f1([counts[rng.randrange(len(counts))] for _ in counts]) for _ in range(bootstrap)) if counts else []
    out.update({"tp": tp, "n_pred": npred, "n_gold": ngold, "n_docs": len(counts),
                "f1_ci95": [round(f1s[int(0.025 * len(f1s))], 4), round(f1s[int(0.975 * len(f1s)) - 1], 4)] if f1s else None})
    return out


def dump(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=1, default=str), encoding="utf-8")


def slim(obj: Any, max_errors: int = 12) -> Any:
    """A copy without benchmark text: source sentences and quotes are dropped and error samples cut short, so a
    result file can be committed without redistributing the dataset. Names of entities and relations stay."""
    if isinstance(obj, dict):
        return {k: (slim(v, max_errors)[:max_errors] if k == "errors_sample" and isinstance(v, list) else slim(v, max_errors))
                for k, v in obj.items() if not ((k in ("predictions", "induced") and isinstance(v, (dict, list)))
                                               or (k in ("sent", "evidence", "quote", "text") and isinstance(v, str)))}
    if isinstance(obj, list):
        return [slim(v, max_errors) for v in obj]
    return obj

