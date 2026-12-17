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
BT = Namespace("https://ontosvc.example/bitemporal#")
PROV = Namespace("http://www.w3.org/ns/prov#")
REV = Namespace("https://ontosvc.example/review#")
REVIEW_HELP = {"UNREVIEWED": "made by an agent; nobody has looked at it", "REVIEWED": "created or changed by a person",
               "ACCEPTED": "confirmed unchanged by a person", "REJECTED": "rejected by a person; kept for audit"}
XSD_OF = {"string": XSD.string, "enum": XSD.string, "number": XSD.decimal, "integer": XSD.integer, "date": XSD.date,
          "money": XSD.string, "boolean": XSD.boolean}


def iri(eid: str) -> URIRef:
    return ONT[eid]


def _bind(g: Graph) -> Graph:
    for pfx, ns in (("ont", ONT), ("id", RES), ("sh", SH), ("skos", SKOS), ("owl", OWL), ("bt", BT), ("prov", PROV), ("rev", REV)):
        g.bind(pfx, ns)
    return g


def time_literal(v: str) -> Literal:
    return Literal(v, datatype=XSD.date if len(v) == 10 else XSD.dateTime)


def _validity(g: Graph, u: URIRef, el: Any) -> None:
    """Valid time of a schema element, as annotations (OWL has no native notion of it)."""
    for attr, pred in (("valid_from", BT.validFrom), ("valid_to", BT.validTo)):
        if getattr(el, attr, None):
            g.add((pred, RDF.type, OWL.AnnotationProperty))
            g.add((u, pred, time_literal(getattr(el, attr))))


def review_annotations(g: Graph, store: Store, targets: dict[Any, dict[str, Any]]) -> int:
    """Say on each subject what review state it is in, who put it there and when.

        ont:<class> rev:status rev:ACCEPTED ; rev:reviewedBy "dana" ; rev:reviewedAt "2026-12-17T10:02:11+00:00"^^xsd:dateTime .

    `targets` maps a subject node to the row (id, origin, status) it stands for. The four states are individuals of
    rev:ReviewStatus, and the three properties are annotation properties, so the ontology stays in OWL 2 DL and a
    reasoner ignores them. Something no person has looked at is written out as rev:UNREVIEWED rather than left bare,
    so that "not reviewed" can be told from "exported without review data"."""
    if not targets:
        return 0
    g.add((REV.ReviewStatus, RDF.type, OWL.Class))
    g.add((REV.ReviewStatus, RDFS.label, Literal("review status")))
    for p, lab in ((REV.status, "review status"), (REV.reviewedBy, "reviewed by"), (REV.reviewedAt, "reviewed at")):
        g.add((p, RDF.type, OWL.AnnotationProperty))
        g.add((p, RDFS.label, Literal(lab)))
    for tag, text in REVIEW_HELP.items():
        g.add((REV[tag], RDF.type, REV.ReviewStatus))
        g.add((REV[tag], RDF.type, OWL.NamedIndividual))
        g.add((REV[tag], RDFS.label, Literal(tag.capitalize())))
        g.add((REV[tag], SKOS.definition, Literal(text)))
    rows = {r["target_id"]: r for r in store.rows(S.review_tags)}
    tags = {k: r["tag"] for k, r in rows.items()}
    for u, row in targets.items():
        g.add((u, REV.status, REV[store.tag_of(row, tags)]))
        r = rows.get(row["id"])
        if r is not None:
            if r["by"]:
                g.add((u, REV.reviewedBy, Literal(r["by"])))
            if r["at"]:
                g.add((u, REV.reviewedAt, Literal(r["at"], datatype=XSD.dateTime)))
    return len(targets)


def schema_review(g: Graph, store: Store, o: Ontology) -> int:
    return review_annotations(g, store, {iri(e.id): {"id": e.id, "origin": e.origin, "status": e.status}
                                          for e in [*o.active_classes(), *o.active_properties()]})


def instance_review(g: Graph, store: Store) -> int:
    """Review state of every entity in an instance graph, and of every fact version in a history graph."""
    targets: dict[Any, dict[str, Any]] = {}
    for e in store.active_entities():
        if (RES[e["id"]], RDF.type, None) in g:
            targets[RES[e["id"]]] = e
    facts = {a["id"]: a for a in store.rows(S.assertions)}
    for u, _, fact in g.triples((None, BT.versionOf, None)):
        fid = str(fact).rsplit("/", 1)[-1]
        if fid in facts and (u, BT.txTo, None) not in g:  # the open version is the one a review tag speaks of
            targets[u] = facts[fid]
    return review_annotations(g, store, targets)


def to_owl(o: Ontology) -> Graph:
    g = _bind(Graph())
    g.add((ONT[""], RDF.type, OWL.Ontology))
    g.add((ONT[""], OWL.versionInfo, Literal(o.version_str)))
    v = S.current_view()
    if v is not None:  # the point of the plane this export describes
        for at, pred in ((v.valid_at, BT.validAt), (v.tx_at, BT.txAt)):
            if at:
                g.add((ONT[""], pred, time_literal(at)))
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
        _validity(g, u, c)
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
        _validity(g, u, p)
    return g


def to_shacl(o: Ontology) -> Graph:
    """One node shape per class (range, datatype, cardinality, enum) plus a domain shape per property."""
    g = _bind(Graph())
    for c in o.active_classes():
        shape = ONT[c.id + "Shape"]
        g.add((shape, RDF.type, SH.NodeShape))
        g.add((shape, SH.targetClass, iri(c.id)))
        g.add((shape, SH.name, Literal(c.label)))
        if c.definition:
            g.add((shape, SH.description, Literal(c.definition)))
        for p in o.active_properties():
            if p.domain != c.id:
                continue
            ps = BNode()
            g.add((shape, SH.property, ps))
            g.add((ps, SH.path, iri(p.id)))
            g.add((ps, SH.name, Literal(p.label)))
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
    """Instance graph of committed, asserted facts that hold at the viewed valid time (now by default), as
    believed at the viewed transaction time. Entities carry their class and all ancestors, so SHACL class
    checks need no reasoner."""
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
        if p is None or p.status != "accepted" or a["subject_id"] not in ents or (current_only and not S.holds(a)):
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


def _fact_object(o: Ontology, d: dict[str, Any]) -> Any:
    p = o.properties.get(o.resolve(d.get("property_id")) or "")
    if d.get("object_id"):
        return RES[d["object_id"]]
    v = d.get("value_norm")
    if v is None:
        return None
    try:
        if p is not None and p.kind == "data":
            return Literal(int(v)) if p.range == "integer" else Literal(v) if XSD_OF[p.range] == XSD.string else Literal(v, datatype=XSD_OF[p.range])
    except (TypeError, ValueError):
        pass
    return Literal(v)


def kb_history_graph(store: Store) -> Graph:
    """Every version of every fact as a reified statement with both intervals.

        id:<vid> a rdf:Statement, bt:FactVersion ;
            rdf:subject id:<entity> ; rdf:predicate ont:<property> ; rdf:object <entity or literal> ;
            bt:versionOf id:<fact> ; bt:validFrom / bt:validTo ; bt:txFrom / bt:txTo ;
            bt:state "committed" ; bt:assertionStatus "asserted" ; bt:confidence 0.9 ;
            prov:wasAttributedTo "human:dana" ; bt:reason "..." ; bt:previousVersion id:<vid> .

    A missing bt:validTo or bt:txTo means the interval is open. "True on day D as believed at T" is then
    FILTER(validFrom <= D && (!bound(validTo) || validTo > D) && txFrom <= T && (!bound(txTo) || txTo > T))."""
    with S.view():
        o = store.ontology()
    g = _bind(Graph())
    for pred in (BT.validFrom, BT.validTo, BT.txFrom, BT.txTo):
        g.add((pred, RDF.type, OWL.DatatypeProperty))
    for v in store.temporal.range("assertions", limit=10_000_000):
        d, u = v["data"], RES[v["vid"]]
        obj = _fact_object(o, d)
        if obj is None or not d.get("subject_id"):
            continue
        g.add((u, RDF.type, RDF.Statement))
        g.add((u, RDF.type, BT.FactVersion))
        g.add((u, RDF.subject, RES[d["subject_id"]]))
        g.add((u, RDF.predicate, iri(o.resolve(d["property_id"]) or d["property_id"])))
        g.add((u, RDF.object, obj))
        g.add((u, BT.versionOf, RES[v["id"]]))
        for key, pred in (("valid_from", BT.validFrom), ("valid_to", BT.validTo), ("tx_from", BT.txFrom), ("tx_to", BT.txTo)):
            if v[key]:
                g.add((u, pred, time_literal(v[key])))
        g.add((u, BT.state, Literal(d.get("status"))))
        g.add((u, BT.assertionStatus, Literal(d.get("assertion_status"))))
        if d.get("confidence") is not None:
            g.add((u, BT.confidence, Literal(float(d["confidence"]))))
        g.add((u, PROV.wasAttributedTo, Literal(f"{v['author_kind']}:{v['author']}")))
        if v["reason"]:
            g.add((u, BT.reason, Literal(v["reason"])))
        if v["prev_vid"]:
            g.add((u, BT.previousVersion, RES[v["prev_vid"]]))
    return g


def schema_history_graph(store: Store) -> Graph:
    """Every version of every class and property, each a bt:ElementVersion with both intervals."""
    g = _bind(Graph())
    for kind in ("class", "property"):
        for v in store.temporal.range(kind, limit=1_000_000):
            d, u = v["data"], ONT[f"{v['id']}/v/{v['vid']}"]
            g.add((u, RDF.type, BT.ElementVersion))
            g.add((u, BT.versionOf, iri(v["id"])))
            g.add((u, RDFS.label, Literal(d.get("label", ""))))
            g.add((u, BT.state, Literal(d.get("status"))))
            if d.get("definition"):
                g.add((u, SKOS.definition, Literal(d["definition"])))
            if kind == "class" and d.get("parent"):
                g.add((u, RDFS.subClassOf, iri(d["parent"])))
            if kind == "property":
                g.add((u, RDFS.domain, iri(d["domain"])))
                g.add((u, RDFS.range, iri(d["range"]) if d.get("kind") == "object" else XSD_OF.get(d["range"], XSD.string)))
            for key, pred in (("valid_from", BT.validFrom), ("valid_to", BT.validTo), ("tx_from", BT.txFrom), ("tx_to", BT.txTo)):
                if v[key]:
                    g.add((u, pred, time_literal(v[key])))
            g.add((u, PROV.wasAttributedTo, Literal(f"{v['author_kind']}:{v['author']}")))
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


FORMATS = {"owl": ("ontology.ttl", "text/turtle"), "shacl": ("shapes.ttl", "text/turtle"), "jsonschema": ("extraction.schema.json", "application/json"),
           "linkml": ("ontology.linkml.yaml", "application/yaml"), "json": ("ontology.json", "application/json"),
           "sssom": ("mappings.sssom.tsv", "text/tab-separated-values"), "jsonld-context": ("context.jsonld", "application/ld+json"),
           "instances": ("instances.ttl", "text/turtle"), "instances-jsonld": ("instances.jsonld", "application/ld+json")}


def export(o: Ontology, fmt: str, store: Store | None = None, mappings: str = "accepted", review: bool = True) -> tuple[str, str]:
    """Serialise the ontology. With a store, the OWL export also says what people decided: the review status of every
    class and property, and the mappings to standard vocabularies (`mappings`: accepted | all | none; `all` adds the
    suggestions nobody decided yet, as annotated axioms only). Formats that exist only with a store: sssom,
    jsonld-context, instances, instances-jsonld (the facts, also restated in the mapped standard terms)."""
    import json

    def rows() -> list[dict[str, Any]]:
        if store is None or mappings == "none":
            return []
        from .align.service import Aligner

        return Aligner(store).mappings(("accepted", "suggested") if mappings == "all" else ("accepted",))

    if fmt == "owl":
        g = to_owl(o)
        if store is not None:
            if review:
                schema_review(g, store, o)
            from .align.rdf import add_mappings

            add_mappings(g, o, rows(), iri)
        return g.serialize(format="turtle"), "text/turtle"
    if fmt in ("sssom", "jsonld-context", "instances", "instances-jsonld"):
        if store is None:
            raise ValueError(f"format {fmt} needs the database, not only an ontology version")
        from .align import rdf as AR

        if fmt == "sssom":
            return AR.sssom(o, rows(), str(ONT)), "text/tab-separated-values"
        if fmt == "jsonld-context":
            return AR.jsonld_context(o, rows(), str(ONT)), "application/ld+json"
        g = AR.restate(kb_graph(store, o), o, rows(), iri)
        if review:
            instance_review(g, store)
        if fmt == "instances":
            return g.serialize(format="turtle"), "text/turtle"
        return g.serialize(format="json-ld", auto_compact=True, indent=1), "application/ld+json"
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
