"""Alignment to standard vocabularies: the matcher, people's decisions, and what the exports say."""
import json

import pytest
from rdflib import OWL, RDF, RDFS, SKOS, Graph, Namespace, URIRef

from ontosvc.align import vocab as V
from ontosvc.align.matcher import SUGGEST_AT, Matcher, get_index, search_terms
from ontosvc.align.service import Aligner
from ontosvc.evals import alignment as A
from ontosvc.export import ONT, REV, export, iri

from fastapi.testclient import TestClient

from ontosvc.api import create_app
from ontosvc.config import Settings
from ontosvc.evals import gold as G
from ontosvc.evals import harness as H
from ontosvc.service import Service


def loaded():
    """The SaaS demo corpus, read by both agents, behind the API."""
    s = Settings.from_env()
    s.database_url, s.backend = "sqlite://", "heuristic"
    svc = Service(settings=s)
    g = H.Gold(G.generate("saas_support"))
    H.ingest_gold(svc.store, g, g.data["documents"])
    for kind in ("discovery", "population"):
        assert svc.run(kind)["status"] == "done"
    c = TestClient(create_app(svc))
    c.store = svc.store
    return c

SDO = Namespace("https://schema.org/")
ALIGN = Namespace("https://ontosvc.example/align#")


@pytest.fixture(scope="module")
def saas():
    return A.demo_ontology("saas_support")


def by_label(o, kind, label):
    pool = o.active_classes() if kind == "class" else o.active_properties()
    return next(e for e in pool if e.label == label)


def test_vocabularies_are_shipped_and_the_labelled_set_names_real_terms():
    reg = V.registry()
    assert list(reg)[0] == "schema" and "fibo" in reg
    assert reg["schema"].meta()["classes"] > 800 and reg["fibo"].meta()["properties"] > 800
    assert V.find("schema:Organization").parents == ("schema:Thing",)
    assert "fibo-fnd-agr-ctr:WrittenContract" in reg["fibo"].ancestors("fibo-fbc-dae-gty:InsurancePolicy")
    assert A.check_gold() == []
    assert search_terms("works for", "property", "schema")[0].id == "schema:worksFor"


def test_matcher_ranks_reads_relations_and_resists_homonyms(saas):
    res = Matcher(saas, get_index("none")).run()
    top = lambda kind, label, vid: res[by_label(saas, kind, label).id][vid][0]  # noqa: E731
    acc = top("class", "account", "schema")
    assert acc.term.id == "schema:Organization" and acc.relation == "closeMatch" and acc.confidence > 0.9  # through the alias, backed by the definition
    assert top("class", "person", "schema").relation == "exactMatch"
    child = top("class", "support agent", "schema")  # nothing matches the name; inherited from "person" as a broader term
    assert child.term.id == "schema:Person" and child.relation == "broadMatch" and child.signals.get("inherited")
    assert child.confidence < top("class", "person", "schema").confidence
    works = top("property", "from", "schema")
    assert works.term.id == "schema:worksFor" and works.signals["structure"] == 1.0  # domain and range both fit
    # a ledger account is not a customer: the equal name alone must not outrank the supported match
    fibo = res[by_label(saas, "class", "account").id]["fibo"]
    assert fibo[0].term.id == "cmns-org:Organization"
    ledger = next(c for c in fibo if c.term.id == "fibo-fbc-pas-caa:Account")
    assert ledger.confidence < fibo[0].confidence - 0.2
    # no counterpart, no suggestion
    assert all(c.confidence < SUGGEST_AT for cs in res[by_label(saas, "class", "outage").id].values() for c in cs)


def test_matcher_is_deterministic(saas):
    a = {k: {v: [c.to_dict() for c in cs] for v, cs in by.items()} for k, by in Matcher(saas, get_index("none")).run().items()}
    b = {k: {v: [c.to_dict() for c in cs] for v, cs in by.items()} for k, by in Matcher(saas, get_index("none")).run().items()}
    assert a == b


def test_labelled_set_floors():
    r = A.run("none")
    m = r["all"]
    assert m["hit@1"] >= 0.70 and m["hit@3"] >= 0.80 and m["suggestion_precision"] >= 0.80
    assert m["suggestion_recall"] >= 0.60 and m["restraint"] >= 0.85 and m["ece"] <= 0.20
    assert r["domains"]["insurance_claims"]["hit@1"] >= 0.70  # the domain the confidence curve never saw


def test_decisions_survive_a_new_matching_run_and_export_only_what_was_accepted():
    c = loaded()
    assert c.get("/ui/align").json()["state"] is None
    assert c.post("/ui/align/refresh", json={}).json()["suggestions"] > 10
    v = c.get("/ui/align").json()
    assert [x["id"] for x in v["vocabularies"]] == ["schema", "fibo"] and v["stale"] == 0
    el = {(e["kind"], e["label"]): e for e in v["elements"]}
    person = el[("class", "person")]
    first = person["slots"]["schema"]["suggestion"]
    assert person["slots"]["schema"]["state"] == "suggested" and first["why"]

    # nothing is a fact before a person says so: the plain export has no mapping triple, `all` has an annotated axiom only
    g = Graph().parse(data=c.get("/ontology/export?format=owl").text, format="turtle")
    assert not list(g.triples((None, SKOS.exactMatch, None))) and not list(g.triples((None, SKOS.closeMatch, None)))
    g = Graph().parse(data=c.get("/ontology/export?format=owl&mappings=all").text, format="turtle")
    ax = [a for a in g.subjects(RDF.type, OWL.Axiom) if str(g.value(a, ALIGN.status)) == "suggested"]
    assert ax and not list(g.triples((iri(person["id"]), SKOS[first["relation"]], None)))

    # reject the first candidate, pick another by hand, with a relation
    assert c.post("/ui/align/decide", json={"id": person["id"], "vocab": "schema", "action": "reject", "term": first["term"]}).json()["state"] == "rejected"
    slot = c.get("/ui/align").json()["elements"]
    slot = next(e for e in slot if e["id"] == person["id"])["slots"]["schema"]
    assert first["term"] in [r["term"] for r in slot["rejected"]] and (slot["suggestion"] or {}).get("term") != first["term"]
    assert c.post("/ui/align/decide", json={"id": person["id"], "vocab": "schema", "action": "accept", "term": "schema:Patient"}).status_code == 200
    assert c.post("/ui/align/decide", json={"id": person["id"], "vocab": "schema", "action": "accept", "term": first["term"], "relation": "exactMatch", "reviewer": "dana"}).json()["state"] == "accepted"
    assert c.post("/ui/align/decide", json={"id": person["id"], "vocab": "fibo", "action": "no_match"}).json()["state"] == "no_match"
    assert c.post("/ui/align/decide", json={"id": person["id"], "vocab": "schema", "action": "accept", "term": "schema:email"}).status_code == 400  # a property for a class
    assert c.post("/ui/align/decide", json={"id": "cls_nope", "vocab": "schema", "action": "no_match"}).status_code == 404

    again = c.post("/ui/align/refresh", json={}).json()
    assert again["suggestions"] > 0
    after = next(e for e in c.get("/ui/align").json()["elements"] if e["id"] == person["id"])["slots"]
    assert after["schema"]["state"] == "accepted" and after["schema"]["accepted"]["term"] == first["term"] and after["schema"]["accepted"]["decided_by"] == "dana"
    assert after["fibo"]["state"] == "no_match" and after["fibo"]["suggestion"] is None
    assert [r["term"] for r in after["schema"]["rejected"]] == []  # the rejection was replaced by the acceptance of the same term

    g = Graph().parse(data=c.get("/ontology/export?format=owl").text, format="turtle")
    u, t = iri(person["id"]), URIRef(first["iri"])
    assert (u, SKOS.exactMatch, t) in g and (u, OWL.equivalentClass, t) in g
    ax = next(a for a in g.subjects(OWL.annotatedSource, u))
    assert str(g.value(ax, ALIGN.status)) == "accepted" and str(g.value(ax, ALIGN.decidedBy)) == "dana"

    # undo puts the slot back in the matcher's hands
    assert c.post("/ui/align/decide", json={"id": person["id"], "vocab": "fibo", "action": "reset"}).json()["state"] == "reset"
    assert next(e for e in c.get("/ui/align").json()["elements"] if e["id"] == person["id"])["slots"]["fibo"]["state"] != "no_match"


def test_owl_export_carries_review_tags_of_schema_entities_and_facts():
    c = loaded()
    g0 = c.get("/ui/graph").json()
    cls = g0["classes"][0]
    assert c.post("/review/tags", json={"kind": "class", "id": cls["id"], "review": "ACCEPTED", "reviewer": "dana"}).status_code == 200
    g = Graph().parse(data=c.get("/ontology/export?format=owl").text, format="turtle")
    assert (iri(cls["id"]), REV.status, REV.ACCEPTED) in g and str(g.value(iri(cls["id"]), REV.reviewedBy)) == "dana"
    assert g.value(iri(cls["id"]), REV.reviewedAt) is not None
    others = [x for x in g0["classes"][1:] + g0["properties"]]
    assert all((iri(x["id"]), REV.status, REV.UNREVIEWED) in g for x in others)
    assert (REV.status, RDF.type, OWL.AnnotationProperty) in g and (REV.ACCEPTED, RDF.type, REV.ReviewStatus) in g
    assert (iri(cls["id"]), REV.status, None) not in Graph().parse(data=c.get("/ontology/export?format=owl&review=false").text, format="turtle")

    ent = c.get("/ui/entities?limit=1").json()["items"][0]
    assert c.post("/review/tags", json={"kind": "entity", "id": ent["id"], "review": "ACCEPTED", "reviewer": "dana"}).status_code == 200
    inst = Graph().parse(data=c.get("/ontology/export?format=instances").text, format="turtle")
    assert (URIRef(f"https://ontosvc.example/id/{ent['id']}"), REV.status, REV.ACCEPTED) in inst
    hist = Graph().parse(data=c.get("/temporal/export").text, format="turtle")
    assert len(list(hist.triples((None, REV.status, None)))) > 5  # every current fact version says its review state


def test_other_formats_and_the_instance_graph_in_standard_terms():
    c = loaded()
    c.post("/ui/align/refresh", json={})
    n = c.post("/ui/align/bulk", json={"min_confidence": 0.6, "reviewer": "dana"}).json()["accepted"]
    assert n >= 3
    v = c.get("/ui/align").json()
    acc = [(e, s["accepted"]) for e in v["elements"] for s in e["slots"].values() if s["accepted"]]
    assert len(acc) == n and all(a["decided_by"] == "dana" for _, a in acc)

    tsv = c.get("/ontology/export?format=sssom").text
    body = [ln.split("\t") for ln in tsv.splitlines() if not ln.startswith("#")]
    assert body[0][:5] == ["subject_id", "subject_label", "subject_type", "predicate_id", "object_id"] and len(body) == n + 1
    assert all(r[3].startswith("skos:") and r[8] == "dana" and 0 <= float(r[7]) <= 1 for r in body[1:])
    assert "#   schema: \"https://schema.org/\"" in tsv

    ctx = json.loads(c.get("/ontology/export?format=jsonld-context").text)["@context"]
    assert ctx["ont"] == str(ONT) and any(isinstance(x, str) and x.startswith("https://schema.org/") for x in ctx.values())

    cls_maps = [(e, a) for e, a in acc if e["kind"] == "class" and a["vocab"] == "schema"]
    inst = Graph().parse(data=c.get("/ontology/export?format=instances").text, format="turtle")
    e, a = cls_maps[0]
    ours = set(inst.subjects(RDF.type, iri(e["id"])))
    assert ours and ours <= set(inst.subjects(RDF.type, URIRef(a["iri"])))
    json.loads(c.get("/ontology/export?format=instances-jsonld").text)

    shapes = Graph().parse(data=c.get("/ontology/export?format=shacl").text, format="turtle")
    SH = Namespace("http://www.w3.org/ns/shacl#")
    assert len(list(shapes.triples((None, SH.name, None)))) >= len(v["elements"])
    dl = c.get("/ui/align/export?format=owl")
    assert 'filename="ontology.ttl"' in dl.headers["content-disposition"] and "skos:" in dl.text
    assert c.get("/ui/align/export?format=nope").status_code == 400
    assert c.get("/ui/align/term?id=schema:Organization").json()["path"][0]["id"] == "schema:Thing"
    assert c.get("/ui/align/terms?q=insurance policy&kind=class").json()[0]["id"] == "fibo-fbc-dae-gty:InsurancePolicy"


def test_shacl_still_validates_and_decisions_have_history():
    from ontosvc.validate import validate_all

    import time

    from ontosvc import store as S

    c = loaded()
    before = validate_all(c.store)
    c.post("/ui/align/refresh", json={})
    t0 = S.now()
    time.sleep(0.02)
    c.post("/ui/align/bulk", json={"min_confidence": 0.6})
    states = lambda v: {s["state"] for e in v["elements"] for s in e["slots"].values()}  # noqa: E731
    assert "accepted" in states(c.get("/ui/align").json())
    assert "accepted" not in states(c.get("/ui/align", params={"tx_at": t0}).json())  # as we knew it before the decisions
    assert validate_all(c.store) == before  # mappings and shape names change nothing about validity
    assert c.store.temporal.range("alignments", limit=5)  # written through the store, so both time axes apply


def test_a_vocabulary_can_be_added_from_any_rdf_file(tmp_path, monkeypatch):
    ttl = """@prefix ex: <https://example.org/crm#> . @prefix owl: <http://www.w3.org/2002/07/owl#> . @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
    ex:SupportTicket a owl:Class ; rdfs:label "support ticket" ; rdfs:comment "A record of a customer problem handled by support." .
    ex:assignedTo a owl:ObjectProperty ; rdfs:label "assigned to" ; rdfs:domain ex:SupportTicket ."""
    v = V.from_rdf(Graph().parse(data=ttl, format="turtle"), "crm", "CRM", ["https://example.org/crm#"], prefix="crm")
    assert set(v.terms) == {"crm:SupportTicket", "crm:assignedTo"} and v.terms["crm:assignedTo"].domains == ("crm:SupportTicket",)
    monkeypatch.setenv("ONTOSVC_STATE_DIR", str(tmp_path))
    V.dump(v, V.user_dir() / "crm.json.gz")
    assert "crm" in V.registry() and V.find("crm:SupportTicket").label == "support ticket"
    o = A.demo_ontology("saas_support")
    res = Matcher(o, get_index("none")).run()
    top = res[by_label(o, "property", "owner").id]["crm"][0]  # "assigned to" is an alias of the learned property
    assert top.term.id == "crm:assignedTo" and top.confidence >= SUGGEST_AT
