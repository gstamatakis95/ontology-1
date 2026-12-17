"""Standard vocabularies the learned ontology is aligned to.

A vocabulary is a flat list of terms (classes and properties) read from a compact gzip JSON file in `data/`,
built once from the publisher's own RDF by `scripts/build_vocab.py`, so matching needs no network. Any other
OWL or RDFS vocabulary can be added with `ontosvc align add-vocab`, which writes the same format into the
state directory.
"""
from __future__ import annotations

import gzip
import json
import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

DATA = Path(__file__).parent / "data"
_TAG = re.compile(r"<[^>]+>")
_MDLINK = re.compile(r"\[\[([^\]]+)\]\]|\[([^\]]+)\]\([^)]+\)")


@dataclass(frozen=True)
class Term:
    id: str  # CURIE, e.g. schema:Organization
    iri: str
    vocab: str
    kind: str  # class | property
    label: str
    comment: str = ""
    parents: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()
    ranges: tuple[str, ...] = ()
    alt: tuple[str, ...] = ()

    def brief(self) -> dict[str, Any]:
        return {"id": self.id, "iri": self.iri, "vocab": self.vocab, "kind": self.kind, "label": self.label,
                "comment": self.comment}


@dataclass
class Vocabulary:
    id: str
    name: str
    version: str
    license: str
    homepage: str
    prefixes: dict[str, str]
    terms: dict[str, Term] = field(default_factory=dict)
    about: str = ""

    def meta(self) -> dict[str, Any]:
        n = sum(1 for t in self.terms.values() if t.kind == "class")
        return {"id": self.id, "name": self.name, "version": self.version, "license": self.license,
                "homepage": self.homepage, "about": self.about, "classes": n, "properties": len(self.terms) - n}

    def ancestors(self, tid: str, limit: int = 12) -> list[str]:
        """Nearest first, breadth first, following every parent."""
        out, queue, seen = [], [tid], {tid}
        while queue and len(out) < limit:
            t = self.terms.get(queue.pop(0))
            for p in (t.parents if t else ()):
                if p not in seen:
                    seen.add(p)
                    out.append(p)
                    queue.append(p)
        return out

    def path(self, tid: str) -> list[str]:
        """One chain from the root down to the term, following first parents (what a breadcrumb shows)."""
        out, cur, seen = [], tid, set()
        while cur and cur not in seen:
            seen.add(cur)
            out.append(cur)
            t = self.terms.get(cur)
            cur = t.parents[0] if t and t.parents else None
        return out[::-1]


def clean(text: str, limit: int = 420) -> str:
    text = _MDLINK.sub(lambda m: m.group(1) or m.group(2), _TAG.sub(" ", text or ""))
    text = re.sub(r"\s+", " ", text.replace("\\n", " ")).strip()
    if len(text) > limit:
        cut = text[:limit]
        text = (cut[:cut.rfind(". ") + 1] if cut.rfind(". ") > limit * 0.5 else cut.rsplit(" ", 1)[0] + "…")
    return text


def dump(v: Vocabulary, path: Path) -> None:
    rows = [{k: val for k, val in (("id", t.id), ("iri", t.iri), ("k", t.kind[0]), ("l", t.label), ("d", t.comment),
                                   ("sup", list(t.parents)), ("dom", list(t.domains)), ("rng", list(t.ranges)),
                                   ("alt", list(t.alt))) if val} for t in sorted(v.terms.values(), key=lambda t: t.id)]
    head = {"id": v.id, "name": v.name, "version": v.version, "license": v.license, "homepage": v.homepage,
            "about": v.about, "prefixes": v.prefixes, "terms": rows}
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.GzipFile(path, "wb", mtime=0) as f:
        f.write(json.dumps(head, ensure_ascii=False, separators=(",", ":")).encode())


def load_file(path: Path) -> Vocabulary:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        d = json.load(f)
    v = Vocabulary(d["id"], d["name"], d.get("version", ""), d.get("license", ""), d.get("homepage", ""),
                   d.get("prefixes", {}), about=d.get("about", ""))
    for r in d["terms"]:
        v.terms[r["id"]] = Term(r["id"], r["iri"], v.id, "class" if r["k"] == "c" else "property", r["l"], r.get("d", ""),
                                tuple(r.get("sup", ())), tuple(r.get("dom", ())), tuple(r.get("rng", ())), tuple(r.get("alt", ())))
    return v


def user_dir() -> Path:
    return Path(os.environ.get("ONTOSVC_STATE_DIR", ".ontosvc")) / "vocab"


@lru_cache(maxsize=4)
def _load_all(stamp: tuple[tuple[str, float], ...]) -> dict[str, Vocabulary]:
    out: dict[str, Vocabulary] = {}
    loaded = [load_file(Path(p)) for p, _ in stamp]
    for v in sorted(loaded, key=lambda v: (v.id != "schema", v.id)):  # the general vocabulary first, then by id
        out[v.id] = v
    return out


def registry() -> dict[str, Vocabulary]:
    """Every vocabulary on disk: the ones shipped with the package, then the ones added by the operator."""
    files = sorted(DATA.glob("*.json.gz")) + (sorted(user_dir().glob("*.json.gz")) if user_dir().is_dir() else [])
    return _load_all(tuple((str(p), p.stat().st_mtime) for p in files))


def find(term_id: str) -> Term | None:
    for v in registry().values():
        if term_id in v.terms:
            return v.terms[term_id]
    return None


def from_rdf(graph: Any, vid: str, name: str, namespaces: Iterable[str], version: str = "", license: str = "",
             homepage: str = "", about: str = "", prefix: str | None = None) -> Vocabulary:
    """Read classes and properties out of any OWL or RDFS graph. Only terms whose IRI starts with one of
    `namespaces` are kept. Works for OWL (owl:Class, owl:ObjectProperty...) and plain RDFS vocabularies."""
    from rdflib import OWL, RDF, RDFS, SKOS, Namespace, URIRef

    SDO = Namespace("https://schema.org/")
    DCT = Namespace("http://purl.org/dc/terms/")
    ns = tuple(namespaces)
    nm = graph.namespace_manager
    prefixes: dict[str, str] = {}

    def curie(u: Any) -> str | None:
        if not isinstance(u, URIRef) or not str(u).startswith(ns):
            return None
        s = str(u)
        if prefix and len(ns) == 1:
            prefixes[prefix] = ns[0]
            return f"{prefix}:{s[len(ns[0]):]}"
        try:
            p, base, local = nm.compute_qname(s, generate=False)
        except (KeyError, ValueError):
            return None
        if not p or not local:
            return None
        prefixes[p] = str(base)
        return f"{p}:{local}"

    def text(u: Any, *preds: Any) -> str:
        for p in preds:
            vals = [o for o in graph.objects(u, p) if getattr(o, "language", None) in (None, "en", "en-US", "en-us")]
            if vals:
                return str(sorted(vals, key=lambda x: len(str(x)))[-1] if p != RDFS.label else vals[0])
        return ""

    def refs(u: Any, *preds: Any) -> tuple[str, ...]:
        out = []
        for p in preds:
            for o in graph.objects(u, p):
                c = curie(o)
                if c and c not in out:
                    out.append(c)
        return tuple(sorted(out))

    v = Vocabulary(vid, name, version, license, homepage, prefixes, about=about)
    kinds = [(OWL.Class, "class"), (RDFS.Class, "class"), (OWL.ObjectProperty, "property"), (OWL.DatatypeProperty, "property"),
             (RDF.Property, "property")]
    for typ, kind in kinds:
        for s in set(graph.subjects(RDF.type, typ)):
            c = curie(s)
            if c is None or c in v.terms:
                continue
            if (s, OWL.deprecated, None) in graph and str(graph.value(s, OWL.deprecated)).lower() == "true":
                continue
            if (s, SDO.supersededBy, None) in graph:
                continue
            label = text(s, RDFS.label, SKOS.prefLabel) or c.split(":", 1)[1]
            alt = tuple(sorted({str(o) for o in graph.objects(s, SKOS.altLabel)} - {label}))[:6]
            v.terms[c] = Term(c, str(s), vid, kind, label,
                              clean(text(s, SKOS.definition, RDFS.comment, DCT.description)),
                              refs(s, RDFS.subClassOf) if kind == "class" else refs(s, RDFS.subPropertyOf),
                              refs(s, RDFS.domain, SDO.domainIncludes) if kind == "property" else (),
                              refs(s, RDFS.range, SDO.rangeIncludes) if kind == "property" else (), alt)
    return v
