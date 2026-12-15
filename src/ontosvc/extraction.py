"""Shared extraction plumbing: schema view for the extractor, grounding filter, per-document run."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import store as S
from .backends.base import Extraction, Mention, RawFact, SchemaView, StepBackend, TypeHint
from .ingest import load_chunks
from .ontology import Ontology
from .store import Store
from .text import norm_name, norm_text


def name_key(name: str) -> str:
    """Blocking key for entity names: case, punctuation and spacing insensitive."""
    return norm_name(name).replace(" ", "")


@dataclass
class DocExtraction:
    doc_id: str
    source_type: str
    date: str
    revision: int
    mentions: list[Mention] = field(default_factory=list)  # document-level offsets
    facts: list[RawFact] = field(default_factory=list)
    hints: list[TypeHint] = field(default_factory=list)
    dropped_ungrounded: int = 0


def schema_view(onto: Ontology, store: Store | None = None, closed: bool = False,
                lexicon: list[str] | None = None) -> SchemaView:
    def lab(cid: str | None) -> str | None:
        c = onto.classes.get(cid or "")
        return c.label if c else None

    classes = [{"label": c.label, "definition": c.definition, "aliases": c.aliases, "parent": lab(c.parent),
                "examples": c.examples} for c in onto.active_classes()]
    props = [{"label": p.label, "kind": p.kind, "domain": lab(p.domain),
              "range": lab(p.range) if p.kind == "object" else p.range, "definition": p.definition,
              "aliases": p.aliases, "enum_values": p.enum_values, "cardinality": p.cardinality}
             for p in onto.active_properties()]
    examples, forbidden = [], []
    if store is not None:
        for r in store.active_rules():
            if r["kind"] in ("fact_example", "type_example"):
                examples.append(r["payload"])
            elif r["kind"] in ("forbid_type", "forbid_term"):
                forbidden.append(r["payload"]["label"])
    return SchemaView(classes=classes, properties=props, examples=examples[-20:], forbidden=forbidden,
                      closed=closed, type_lexicon=lexicon or [])


def context_of(text: str, start: int, width: int = 300) -> str:
    """What a reader needs before a quote to resolve "we", "they" and a table row: the preceding text, and for a
    table row the header line of its table."""
    head = ""
    line_start = text.rfind("\n", 0, start) + 1
    if text[line_start:line_start + 1] == "|":
        pos = line_start
        while pos > 0:
            prev = text.rfind("\n", 0, pos - 1) + 1
            if text[prev:prev + 1] != "|":
                break
            pos = prev
        if pos < line_start:
            head = text[pos:text.find("\n", pos)] + "\n"
    before = text[max(0, start - width):start]
    return (head if head.strip() and head.strip() not in before else "") + before


def ground(chunk_text: str, ex: Extraction) -> tuple[Extraction, int]:
    """Grounding filter: a fact survives only if its quote occurs in the chunk and names its arguments.

    Spans are repaired when the backend's offsets are off but the quote is found verbatim. This removes
    most hallucinated facts at zero model cost."""
    kept, dropped = [], 0
    ntext = norm_text(chunk_text)
    for f in ex.facts:
        q = f.quote.strip()
        if not q:
            dropped += 1
            continue
        if chunk_text[f.start:f.end] != f.quote:
            pos = chunk_text.find(q)
            if pos < 0:
                if norm_text(q) not in ntext:
                    dropped += 1
                    continue
                pos = max(0, min(f.start, len(chunk_text) - 1))
                f.start, f.end = pos, min(len(chunk_text), pos + len(q))
            else:
                f.start, f.end = pos, pos + len(q)
        nq = norm_text(f.quote)
        target = f.object if f.object is not None else (f.value or "")
        if target and norm_text(target) not in nq and name_key(target) not in nq.replace(" ", ""):
            dropped += 1
            continue
        f.context = context_of(chunk_text, f.start)
        kept.append(f)
    ments = [m for m in ex.mentions if m.pronoun or chunk_text[m.start:m.end] == m.text
             or norm_text(m.text) in norm_text(chunk_text[max(0, m.start - 5):m.end + 5])]
    return Extraction(mentions=ments, facts=kept, hints=ex.hints), dropped


def prefetch(store: Store, backend: StepBackend, doc_ids: list[str], schema: SchemaView, verify: bool = False) -> None:
    """Warm a caching backend in parallel: every chunk's extraction and, optionally, every grounded fact's
    verification. The sequential pipeline then reads the answers from the backend's cache, so results do
    not depend on thread timing. A no-op for backends without a `workers` attribute (the heuristic one)."""
    workers = int(getattr(backend, "workers", 0) or 0)
    if workers <= 1:
        return
    from concurrent.futures import ThreadPoolExecutor

    jobs = []
    for d in doc_ids:
        chunks = load_chunks(store, d)
        context = backend.prepare(chunks)
        jobs += [(ch, context) for ch in chunks]

    def one(job: tuple[Any, dict[str, Any]]) -> list[RawFact]:
        ch, context = job
        try:
            return ground(ch.text, backend.extract(ch, schema, context))[0].facts
        except Exception:  # budget or transport errors surface again, in order, in the sequential pass
            return []

    with ThreadPoolExecutor(workers) as pool:
        facts = [f for fs in pool.map(one, jobs) for f in fs]
        if verify:
            def ver(f: RawFact) -> None:
                try:
                    backend.verify(f, f.quote)
                except Exception:
                    pass
            list(pool.map(ver, facts))


def extract_document(store: Store, backend: StepBackend, doc_id: str, schema: SchemaView) -> DocExtraction:
    doc = store.get(S.documents, doc_id)
    assert doc is not None, doc_id
    chunks = load_chunks(store, doc_id)
    context = backend.prepare(chunks)
    out = DocExtraction(doc_id, doc["source_type"], (doc["meta"] or {}).get("date", ""), doc["revision"])
    seen_f: set[tuple] = set()
    seen_m: set[tuple] = set()
    for ch in chunks:
        ex, dropped = ground(ch.text, backend.extract(ch, schema, context))
        out.dropped_ungrounded += dropped
        for m in ex.mentions:
            m.start, m.end = m.start + ch.start, m.end + ch.start
            if (m.start, m.end) not in seen_m:
                seen_m.add((m.start, m.end))
                out.mentions.append(m)
        for f in ex.facts:
            f.start, f.end = f.start + ch.start, f.end + ch.start
            key = (f.start, name_key(f.subject), f.predicate, f.object or f.value)
            if key not in seen_f:
                seen_f.add(key)
                out.facts.append(f)
        for h in ex.hints:
            h.start, h.end = h.start + ch.start, h.end + ch.start
            out.hints.append(h)
    return out


def evidence_of(dx: DocExtraction, f: RawFact) -> dict[str, Any]:
    return {"doc_id": dx.doc_id, "revision": dx.revision, "start": f.start, "end": f.end, "quote": f.quote,
            "speaker": f.speaker}
