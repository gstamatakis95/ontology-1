"""Export formats. The internal model is typed records; OWL 2, SHACL, JSON Schema and LinkML are views."""
from __future__ import annotations

import re
from typing import Any

from rdflib import OWL, RDF, RDFS, SKOS, XSD, BNode, Graph, Literal, Namespace, URIRef
from rdflib.collection import Collection

from . import store as S
from .ontology import Ontology
from .store import Store

ONT = Namespace("https://ontosvc.example/ont/")
RES = Namespace("https://ontosvc.example/id/")
SH = Namespace("http://www.w3.org/ns/shacl#")
XSD_OF = {"string": XSD.string, "enum": XSD.string, "number": XSD.decimal, "integer": XSD.integer, "date": XSD.date,
          "money": XSD.string, "boolean": XSD.boolean}


def iri(eid: str) -> URIRef:
    return ONT[eid]


def _bind(g: Graph) -> Graph:
    for pfx, ns in (("ont", ONT), ("id", RES), ("sh", SH), ("skos", SKOS), ("owl", OWL)):
        g.bind(pfx, ns)
    return g


def to_owl(o: Ontology) -> Graph:
    g = _bind(Graph())
    g.add((ONT[""], RDF.type, OWL.Ontology))
    g.add((ONT[""], OWL.versionInfo, Literal(o.version_str)))
    for c in o.active_classes():
        u = iri(c.id)
        g.add((u, RDF.type, OWL.Class))
        g.add((u, RDFS.label, Literal(c.label)))
        if c.definition:
            g.add((u, SKOS.definition, Literal(c.definition)))
        for a in c.aliases:
            g.add((u, SKOS.altLabel, Literal(a)))
        if c.parent:
            g.add((u, RDFS.subClassOf, iri(c.parent)))
        for d in c.disjoint_with:
            g.add((u, OWL.disjointWith, iri(d)))
        if c.key:
            lst = BNode()
            Collection(g, lst, [iri(c.key)])
            g.add((u, OWL.hasKey, lst))
    for p in o.active_properties():
        u = iri(p.id)
        g.add((u, RDF.type, OWL.ObjectProperty if p.kind == "object" else OWL.DatatypeProperty))
        g.add((u, RDFS.label, Literal(p.label)))
        g.add((u, RDFS.domain, iri(p.domain)))
        g.add((u, RDFS.range, iri(p.range) if p.kind == "object" else XSD_OF[p.range]))
        if p.definition:
            g.add((u, SKOS.definition, Literal(p.definition)))
        for a in p.aliases:
            g.add((u, SKOS.altLabel, Literal(a.lstrip("~"))))
        if p.cardinality == "one":
            g.add((u, RDF.type, OWL.FunctionalProperty))
        if p.inverse:
            g.add((u, OWL.inverseOf, iri(p.inverse)))
    return g


def to_shacl(o: Ontology) -> Graph:
    """One node shape per class (range, datatype, cardinality, enum) plus a domain shape per property."""
    g = _bind(Graph())
    for c in o.active_classes():
        shape = ONT[c.id + "Shape"]
        g.add((shape, RDF.type, SH.NodeShape))
        g.add((shape, SH.targetClass, iri(c.id)))
        for p in o.active_properties():
            if p.domain != c.id:
                continue
            ps = BNode()
            g.add((shape, SH.property, ps))
            g.add((ps, SH.path, iri(p.id)))
            if p.kind == "object":
                g.add((ps, SH["class"], iri(p.range)))
            else:
                g.add((ps, SH.datatype, XSD_OF[p.range]))
                if p.range == "enum" and p.enum_values:
                    lst = BNode()
                    Collection(g, lst, [Literal(v) for v in p.enum_values])
                    g.add((ps, SH["in"], lst))
            if p.cardinality == "one":
                g.add((ps, SH.maxCount, Literal(1)))
        for d in c.disjoint_with:
            n = BNode()
            g.add((shape, SH["not"], n))
            g.add((n, SH["class"], iri(d)))
    for p in o.active_properties():
        shape = ONT[p.id + "DomainShape"]
        g.add((shape, RDF.type, SH.NodeShape))
        g.add((shape, SH.targetSubjectsOf, iri(p.id)))
        g.add((shape, SH["class"], iri(p.domain)))
    return g


def kb_graph(store: Store, o: Ontology, current_only: bool = True) -> Graph:
    """Instance graph of committed, asserted facts. Entities carry their class and all ancestors,
    so SHACL class checks need no reasoner."""
    g = _bind(Graph())
    ents = {e["id"]: e for e in store.active_entities()}
    for e in ents.values():
        u = RES[e["id"]]
        cid = o.resolve(e["class_id"])
        if cid not in o.classes:
            continue
        for c in [cid, *o.ancestors(cid)]:
            g.add((u, RDF.type, iri(c)))
        g.add((u, RDFS.label, Literal(e["name"])))
    for a in store.rows(S.assertions, S.assertions.c.status == "committed", S.assertions.c.assertion_status == "asserted"):
        p = o.properties.get(o.resolve(a["property_id"]) or "")
        if p is None or p.status != "accepted" or a["subject_id"] not in ents or (current_only and a["valid_to"]):
            continue
        if p.kind == "object":
            if a["object_id"] in ents:
                g.add((RES[a["subject_id"]], iri(p.id), RES[a["object_id"]]))
        else:
            v = a["value_norm"]
            try:
                lit = (Literal(int(v)) if p.range == "integer" else Literal(v) if XSD_OF[p.range] == XSD.string
                       else Literal(v, datatype=XSD_OF[p.range]))
            except (TypeError, ValueError):
                lit = Literal(v)
            g.add((RES[a["subject_id"]], iri(p.id), lit))
    return g


def to_jsonschema(o: Ontology) -> dict[str, Any]:
    """The structured-output contract for closed extraction: only known classes and properties are allowed."""
    classes = [c.label for c in o.active_classes()]
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema", "title": f"extraction-{o.version_str}",
        "type": "object", "additionalProperties": False, "required": ["entities", "facts"],
        "properties": {
            "entities": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                    "required": ["name", "type", "quote"],
                                                    "properties": {"name": {"type": "string"}, "type": {"enum": classes},
                                                                   "quote": {"type": "string"}}}},
            "facts": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                 "required": ["subject", "property", "status", "quote"],
                                                 "properties": {"subject": {"type": "string"},
                                                                "property": {"enum": [p.label for p in o.active_properties()]},
                                                                "object": {"type": "string"}, "value": {"type": "string"},
                                                                "status": {"enum": ["asserted", "negated", "hypothetical", "requested"]},
                                                                "quote": {"type": "string"}}}},
            "unmapped": {"type": "array", "items": {"type": "string"}}}}


def to_linkml(o: Ontology) -> dict[str, Any]:
    def slug(s: str) -> str:
        return re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_")

    lab = {c.id: slug(c.label) for c in o.active_classes()}
    rng = {"string": "string", "enum": "string", "number": "decimal", "integer": "integer", "date": "date",
           "money": "string", "boolean": "boolean"}
    classes: dict[str, Any] = {}
    for c in o.active_classes():
        slots = [slug(p.label) for p in o.active_properties() if p.domain == c.id]
        classes[lab[c.id]] = {k: v for k, v in {"description": c.definition, "is_a": lab.get(c.parent or ""),
                                                "aliases": c.aliases, "slots": slots}.items() if v}
    slots_ = {slug(p.label): {"description": p.definition, "domain": lab[p.domain],
                              "range": lab[p.range] if p.kind == "object" else rng[p.range],
                              "multivalued": p.cardinality == "many"} for p in o.active_properties()}
    return {"id": str(ONT), "name": "ontosvc", "version": o.version_str, "default_range": "string",
            "prefixes": {"ont": str(ONT), "linkml": "https://w3id.org/linkml/"}, "imports": ["linkml:types"],
            "classes": classes, "slots": slots_}


def export(o: Ontology, fmt: str) -> tuple[str, str]:
    import json

    if fmt == "owl":
        return to_owl(o).serialize(format="turtle"), "text/turtle"
    if fmt == "shacl":
        return to_shacl(o).serialize(format="turtle"), "text/turtle"
    if fmt == "jsonschema":
        return json.dumps(to_jsonschema(o), indent=2), "application/json"
    if fmt == "linkml":
        import yaml

        return yaml.safe_dump(to_linkml(o), sort_keys=False), "application/yaml"
    if fmt == "json":
        return json.dumps(o.to_dict(), indent=2), "application/json"
    raise ValueError(f"unknown format {fmt}")
