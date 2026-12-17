"""Search without Elasticsearch: the in-process fallback, rank fusion, time filters, the dependency map and the
Debezium plumbing that needs no cluster."""
import json

import pytest
from fastapi.testclient import TestClient

from ontosvc import store as S
from ontosvc.api import create_app
from ontosvc.search import cdc
from ontosvc.search.core import Search, When, rrf
from ontosvc.search.embed import HashEmbedder, make_embedder
from ontosvc.search.project import Projector, span, times

from test_workbench import loaded


def cos(a, b):
    return sum(x * y for x, y in zip(a, b))


def test_hash_embedder_puts_spelling_variants_close():
    e = HashEmbedder()
    acme, typo, other, empty = e.embed(["Acme Corporation", "Acme Corporaton", "Borealis Shipping", ""])
    assert len(acme) == e.dims == 256 and abs(cos(acme, acme) - 1) < 1e-3
    assert cos(acme, typo) > 0.6 > cos(acme, other) and any(empty)  # never a zero vector: cosine would be undefined
    assert make_embedder("hash-64").dims == 64
    with pytest.raises(ValueError):
        make_embedder("word2vec")


def test_reciprocal_rank_fusion():
    out = rrf({"lexical": ["a", "b", "c"], "vector": ["c", "a", "d"]})
    assert [d for d, _, _ in out] == ["a", "c", "b", "d"]  # found by both beats found by one
    assert out[0][2] == {"lexical": 1, "vector": 2} and out[0][1] == round(1 / 61 + 1 / 62, 6)


def test_time_filters_point_and_period_on_both_axes():
    w = When(valid_at="2026-03-01", tx_from="2026-01-01", tx_to="2026-02-01")
    assert w.travels and w.filters() == [{"range": {"valid": {"gte": "2026-03-01", "lte": "2026-03-01", "relation": "contains"}}},
                                         {"range": {"tx": {"gte": "2026-01-01", "lt": "2026-02-01", "relation": "intersects"}}}]
    doc = {"valid_from": "2026-01-01", "valid_to": "2026-06-01", "tx_from": "2026-01-15", "tx_to": None}
    assert w.holds(doc) and not When(valid_at="2026-06-01").holds(doc) and not When(tx_at="2026-01-10").holds(doc)  # half-open, not yet believed
    assert When(valid_from="2026-05-01", valid_to="2026-09-01").holds(doc) and not When(valid_from="2026-06-01").holds(doc)
    assert not When().any and not When(valid_at="2026-01-01").travels
    with pytest.raises(ValueError):
        When(tx_at="last tuesday")
    assert span("2026-01-01", None) == {"gte": "2026-01-01"} and span(None, "2026-01-01")["lt"] == "2026-01-01"
    assert "lt" not in span("2026-05-01", "2026-01-01") and span("soon", None) == {"gte": "0001-01-01T00:00:00Z"}  # bad input never breaks indexing
    t = times({"created_at": "2026-01-01T10:00:00+00:00", "valid_from": "2026-01-01"})
    assert t["current"] and t["tx_from"] == "2026-01-01T10:00:00+00:00" and t["valid"] == {"gte": "2026-01-01"}


def test_hybrid_search_runs_in_process_without_elasticsearch():
    c = loaded()
    st = c.get("/search/status").json()
    assert st["engine"] == "in-process" and st["elasticsearch"] is None
    r = c.get("/search", params={"q": "acme", "trace": "true"}).json()
    assert r["results"] and r["by_kind"]["entities"][0]["label"].lower().startswith("acme")
    assert {x["retriever"] for x in r["trace"]["retrievers"]} == {"lexical", "vector"} and r["trace"]["fusion"]["k"] == 60
    assert set(r["by_kind"]["entities"][0]["ranks"]) <= {"lexical", "vector"}
    acme = r["by_kind"]["entities"][0]
    facts = c.get("/search", params={"q": "acme", "kinds": "facts", "entity_id": acme["id"]}).json()["results"]
    assert facts and all(acme["id"] in (f["subject_id"], f["object_id"]) for f in facts) and facts[0]["evidence"]
    assert all(f["tx_from"] for f in facts)  # both time axes travel with every result
    assert c.get("/search", params={"q": "acm", "kinds": "entities", "mode": "lexical"}).json()["results"][0]["id"] == acme["id"]  # typed prefix
    assert c.get("/search", params={"q": "Akme Corp", "kinds": "entities", "mode": "vector"}).json()["results"][0]["id"] == acme["id"]  # misspelt
    assert c.get("/search", params={"q": "summit plan", "kinds": "chunks"}).json()["results"][0]["kind"] == "passage"
    assert c.get("/search", params={"q": "account", "kinds": "schema"}).json()["results"][0]["label"] == "account"
    small = c.get("/search", params={"q": "acme", "budget_tokens": 12, "limit": 50}).json()
    assert 1 <= len(small["results"]) < len(c.get("/search", params={"q": "acme", "limit": 50}).json()["results"]) and small["tokens"] <= 12 or len(small["results"]) == 1
    assert c.get("/search", params={"q": "acme", "kinds": "nope"}).status_code == 400
    assert c.get("/search", params={"q": "acme", "valid_at": "soon"}).status_code == 400
    assert c.get("/search/asof/assertions").status_code == 409  # time travel over search needs the versions index
    # the index follows the data: reject nothing, rename something, search again
    c.patch(f"/ui/entities/{acme['id']}", json={"name": "Zenith Industrial"})
    import time; time.sleep(0.6)  # noqa: E702  (the fallback checks for changes at most twice a second)
    assert c.get("/search", params={"q": "zenith", "kinds": "entities"}).json()["results"][0]["id"] == acme["id"]


def test_dependency_map_names_every_document_a_change_touches():
    from ontosvc.service import Service
    from ontosvc.backends.heuristic import HeuristicBackend
    from ontosvc.config import Settings
    from ontosvc.store import Store

    svc = Service(Store(), HeuristicBackend(), Settings(database_url="sqlite://"))
    cl = TestClient(create_app(svc))
    from test_api import CALLS

    for ref, text in CALLS:
        cl.post("/documents", json={"format": "transcript_text", "content": text.replace(". ", ".\n").replace("Agent:", "\nAgent:"), "ref": ref})
    cl.post("/runs/discovery", json={"wait": True})
    cl.post("/runs/population", json={"wait": True})
    p, st = Projector(svc.store), svc.store
    a = next(x for x in st.rows(S.assertions) if x["object_id"])
    assert p.affected("assertions", a) == {"facts": {a["id"]}, "entities": {a["subject_id"], a["object_id"]}}
    moved = p.affected("assertions", {**a, "subject_id": "ent_new"}, a)  # old and new ends both
    assert moved["entities"] == {a["subject_id"], a["object_id"], "ent_new"}
    ent = p.affected("entities", {"id": a["subject_id"]})
    assert a["id"] in ent["facts"] and ent["entities"] == {a["subject_id"]}  # an entity's facts carry its name
    ev = st.rows(S.evidence, S.evidence.c.target_id == a["id"])[0]
    assert p.affected("evidence", ev) == {"facts": {a["id"]}, "documents": {ev["doc_id"]}}
    assert p.affected("review_tags", {"target_id": a["id"], "target_kind": "assertion"}) == {"facts": {a["id"]}}
    assert p.affected("review_tags", {"target_id": "cls_1", "target_kind": "class"}) == {"schema": {"cls_1"}}
    assert p.affected("review_items", {"target_id": a["id"]}) == {"facts": {a["id"]}}
    assert p.affected("entity_summaries", {"entity_id": "ent_1"}) == {"entities": {"ent_1"}}
    doc = p.affected("documents", {"id": ev["doc_id"]})
    assert doc["documents"] == {ev["doc_id"]} and doc["chunks"] == set(p.chunk_ids_of([ev["doc_id"]])) != set()
    o = st.ontology()
    cls = st.get(S.entities, a["subject_id"])["class_id"]
    rename = p.affected("oplog", {"seq": 7, "layer": "tbox", "op": json.dumps({"op": "rename", "target": cls, "label": "client"})})
    assert rename["oplog"] == {"7"} and cls in rename["schema"] and a["subject_id"] in rename["entities"] and a["id"] in rename["facts"]
    prop = p.affected("oplog", {"seq": 8, "layer": "tbox", "op": {"op": "rename", "target": a["property_id"], "label": "x"}})
    assert a["id"] in prop["facts"] and "entities" not in prop
    assert p.affected("oplog", {"seq": 9, "layer": "abox", "op": {"op": "add_entity", "id": "ent_1"}}) == {"oplog": {"9"}}
    assert a["property_id"] in o.properties
    # the projected documents carry what the screens and the filters need
    f = p.facts([a["id"]])[0]
    assert f["link"] and f["edge_key"].count("|") == 2 and f["ends"] == [f["subject_id"], f["object_id"]] and f["view"]["evidence"] and f["current"]
    assert f["tx_from"] and f["valid"]["gte"] and set(f["classes"]) >= {f["subject_class"], f["object_class"]}
    e = p.entities([a["subject_id"]])[0]
    assert e["facts"] >= 1 and e["degree"] >= 1 and e["view"]["docs"] and e["class_path"][0] == cls
    assert p.facts(["ass_gone"]) == [] and p.entities(["ent_gone"]) == []


def test_debezium_plumbing():
    row = cdc._decode({"id": "x", "aliases": '["a", "b"]', "op": '{"op": "rename"}', "body": cdc._UNAVAILABLE, "name": "{not json"})
    assert row == {"id": "x", "aliases": ["a", "b"], "op": {"op": "rename"}, "name": "{not json"}  # unchanged large values are left out
    assert cdc._commit_time({"ts_us": 1_800_000_000_123_456}, None) == "2027-01-15T08:00:00.123456+00:00"
    assert cdc._commit_time({"ts_ms": 1_800_000_000_123}, None).startswith("2027-01-15T08:00:00.123")
    from ontosvc.store import Store

    st = Store()
    assert not cdc.is_postgres(st)
    with pytest.raises(RuntimeError, match="PostgreSQL"):
        cdc.prepare_postgres(st)
    with pytest.raises(RuntimeError, match="ONTOSVC_ES_URL"):
        cdc.Syncer(Search(st, es_url=""))
    cfg = cdc.connector_config(Store("sqlite://"), db_host="db")
    assert cfg["plugin.name"] == "pgoutput" and cfg["snapshot.mode"] == "no_data" and cfg["transforms.route.replacement"] == "onto.cdc"
    assert ("public.assertions" in cfg["table.include.list"] or "public.versions" in cfg["table.include.list"]) and "public.kv" not in cfg["table.include.list"] and "pii_map" not in cfg["table.include.list"]
    v = Projector.version_doc("assertions", "ass_1", "v1", {"subject_id": "e1", "value_norm": "42", "features": {"x": 1}, "body": "long"},
                              "2026-01-01", None, "2026-02-01T00:00:00+00:00", None)
    assert v["key"] == "assertions:ass_1" and v["current"] and v["data"] == {"subject_id": "e1", "value_norm": "42"} and v["text"] == "42"


def test_agent_tools_are_registered_on_the_mcp_server():
    pytest.importorskip("mcp")
    import asyncio

    from ontosvc.mcp_server import build_server

    server = build_server()
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert {"search", "search_facts", "neighbours", "facts_as_of"} <= names
