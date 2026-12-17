"""What alignment adds to the exports: mapping axioms in OWL, an SSSOM mapping table, a JSON-LD context, and the
instance graph restated in standard terms."""
from __future__ import annotations

import csv
import io
import json
from typing import Any

from rdflib import OWL, RDF, RDFS, SKOS, XSD, BNode, Graph, Literal, Namespace, URIRef

from .. import store as S
from ..ontology import Ontology
from . import vocab as V

ALIGN = Namespace("https://ontosvc.example/align#")
SEMAPV = "https://w3id.org/semapv/vocab/"


def bind_vocabularies(g: Graph, rows: list[dict[str, Any]]) -> None:
    used = {r["term"].split(":", 1)[0] for r in rows}
    for v in V.registry().values():
        for pfx, ns in v.prefixes.items():
            if pfx in used:
                g.bind(pfx, Namespace(ns), override=True)
    g.bind("align", ALIGN)


def add_mappings(g: Graph, o: Ontology, rows: list[dict[str, Any]], iri: Any) -> int:
    """Write mappings into an OWL graph.

    An accepted mapping becomes a SKOS mapping assertion and, where the relation has one, the OWL axiom a reasoner
    can use: exactMatch -> owl:equivalentClass / owl:equivalentProperty, broadMatch -> rdfs:subClassOf /
    rdfs:subPropertyOf. A suggestion nobody decided is written only as an annotated axiom (owl:Axiom) carrying its
    confidence and `align:status "suggested"`, never as a bare triple, so no tool takes it for a fact.
    """
    bind_vocabularies(g, rows)
    for p in (ALIGN.confidence, ALIGN.status, ALIGN.decidedBy, ALIGN.decidedAt, ALIGN.evidence):
        g.add((p, RDF.type, OWL.AnnotationProperty))
    n = 0
    for r in rows:
        el = o.get(r["element_id"])
        if el is None or not r.get("relation"):
            continue
        s, t, pred = iri(el.id), URIRef(r["iri"]), SKOS[r["relation"]]
        is_class = r["element_kind"] == "class"
        accepted = r["status"] == "accepted"
        if accepted:
            g.add((s, pred, t))
            if r["relation"] == "exactMatch":
                g.add((s, OWL.equivalentClass if is_class else OWL.equivalentProperty, t))
            elif r["relation"] == "broadMatch":
                g.add((s, RDFS.subClassOf if is_class else RDFS.subPropertyOf, t))
            g.add((t, RDFS.label, Literal(r["label"])))
            g.add((t, RDFS.isDefinedBy, URIRef(V.registry()[r["vocab"]].homepage)))
        ax = BNode()
        g.add((ax, RDF.type, OWL.Axiom))
        g.add((ax, OWL.annotatedSource, s))
        g.add((ax, OWL.annotatedProperty, pred))
        g.add((ax, OWL.annotatedTarget, t))
        g.add((ax, ALIGN.status, Literal(r["status"])))
        g.add((ax, ALIGN.confidence, Literal(round(float(r["confidence"]), 3), datatype=XSD.decimal)))
        if r.get("decided_by"):
            g.add((ax, ALIGN.decidedBy, Literal(r["decided_by"])))
            g.add((ax, ALIGN.decidedAt, Literal(r["decided_at"], datatype=XSD.dateTime)))
        for w in r.get("why") or []:
            g.add((ax, ALIGN.evidence, Literal(w)))
        n += 1
    return n


def sssom(o: Ontology, rows: list[dict[str, Any]], ont_ns: str) -> str:
    """The mappings as an SSSOM table (https://w3id.org/sssom), the interchange format mapping tools read."""
    prefixes = {"ont": ont_ns, "skos": str(SKOS), "semapv": SEMAPV}
    used = {r["term"].split(":", 1)[0] for r in rows}
    for v in V.registry().values():
        prefixes.update({p: ns for p, ns in v.prefixes.items() if p in used})
    head = ["# curie_map:"] + [f"#   {p}: \"{ns}\"" for p, ns in sorted(prefixes.items())]
    head += [f"# mapping_set_id: \"{ont_ns}mappings\"", f"# mapping_set_version: \"{o.version_str}\"",
             "# license: \"https://creativecommons.org/publicdomain/zero/1.0/\"",
             "# mapping_tool: \"ontosvc align\"", f"# mapping_date: \"{S.now()[:10]}\""]
    buf = io.StringIO()
    w = csv.writer(buf, delimiter="\t", lineterminator="\n")
    w.writerow(["subject_id", "subject_label", "subject_type", "predicate_id", "object_id", "object_label", "mapping_justification",
                "confidence", "reviewer_label", "mapping_date", "comment"])
    for r in sorted(rows, key=lambda r: (r["element_kind"], o.get(r["element_id"]).label, r["term"])):  # type: ignore[union-attr]
        el = o.get(r["element_id"])
        human = r["origin"] == "human"
        just = "semapv:ManualMappingCuration" if human else "semapv:LexicalMatching"
        comment = ("accepted by a reviewer" if r["status"] == "accepted" else "suggested, not reviewed") + (f"; {r['note']}" if r.get("note") else "")
        w.writerow([f"ont:{el.id}", el.label, "owl:Class" if r["element_kind"] == "class" else "owl:ObjectProperty" if el.kind == "object" else "owl:DatatypeProperty",  # type: ignore[union-attr]
                    f"skos:{r['relation']}", r["term"], r["label"], just, f"{float(r['confidence']):.2f}",
                    r.get("decided_by") or "", (r.get("decided_at") or "")[:10], comment])
    return "\n".join(head) + "\n" + buf.getvalue()


def jsonld_context(o: Ontology, rows: list[dict[str, Any]], ont_ns: str) -> str:
    """A JSON-LD context that names every class and property by its label and points it at the standard IRI where
    an exact or close match was accepted, and at our own IRI otherwise."""
    best: dict[str, dict[str, Any]] = {}
    order = {"exactMatch": 0, "closeMatch": 1}
    for r in rows:
        if r["status"] == "accepted" and r["relation"] in order:
            cur = best.get(r["element_id"])
            if cur is None or (order[r["relation"]], r["vocab"] != "schema") < (order[cur["relation"]], cur["vocab"] != "schema"):
                best[r["element_id"]] = r
    ctx: dict[str, Any] = {"ont": ont_ns}

    def key(label: str, is_class: bool) -> str:
        parts = [w for w in label.replace("-", " ").split() if w]
        s = "".join(w[:1].upper() + w[1:] for w in parts)
        return s if is_class else s[:1].lower() + s[1:]

    for c in o.active_classes():
        ctx[key(c.label, True)] = best[c.id]["iri"] if c.id in best else f"ont:{c.id}"
    for p in o.active_properties():
        k = key(p.label, False)
        k = k if k not in ctx else k + "Of" + key(o.classes[p.domain].label, True)
        d: dict[str, Any] = {"@id": best[p.id]["iri"] if p.id in best else f"ont:{p.id}"}
        if p.kind == "object":
            d["@type"] = "@id"
        elif p.range == "date":
            d["@type"] = str(XSD.date)
        elif p.range in ("integer", "boolean"):
            d["@type"] = str(XSD[p.range])
        ctx[k] = d
    return json.dumps({"@context": ctx}, indent=2, ensure_ascii=False)


def restate(kb: Graph, o: Ontology, rows: list[dict[str, Any]], iri: Any) -> Graph:
    """The instance graph in standard terms: every entity also typed with the standard classes its class maps to
    (exact, close or broader), every fact repeated with the standard property (exact or close, or broader)."""
    g = Graph()
    for pfx, ns in kb.namespaces():
        g.bind(pfx, ns)
    bind_vocabularies(g, rows)
    cls: dict[Any, list[URIRef]] = {}
    prop: dict[Any, list[URIRef]] = {}
    for r in rows:
        if r["status"] == "accepted" and r["relation"] in ("exactMatch", "closeMatch", "broadMatch"):
            (cls if r["element_kind"] == "class" else prop).setdefault(iri(r["element_id"]), []).append(URIRef(r["iri"]))
    for s, p, ob in kb:
        g.add((s, p, ob))
        if p == RDF.type:
            for t in cls.get(ob, ()):
                g.add((s, RDF.type, t))
        else:
            for t in prop.get(p, ()):
                g.add((s, t, ob))
    return g
