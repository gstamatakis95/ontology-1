"""The Elasticsearch read models against a real cluster. Runs only when ONTOSVC_TEST_ES_URL is set, for example
http://localhost:9200 (`docker compose up -d es`). Every test works in its own index prefix and removes it.

What is checked: every workbench read answers the same from Elasticsearch as from the database; the change
stream (fed here with hand-made Debezium events, no Kafka needed) keeps the indices current, including deletes
and the derived history; rebuilds switch over without losing concurrent writes; time travel on both axes.
"""
import os
import uuid

import pytest
from fastapi.testclient import TestClient

from ontosvc import store as S
from ontosvc.api import create_app
from ontosvc.backends.heuristic import HeuristicBackend
from ontosvc.config import Settings
from ontosvc.evals import gold as G
from ontosvc.evals import harness as H
from ontosvc.search.cdc import Syncer
from ontosvc.search.core import When
from ontosvc.search.project import now_us
from ontosvc.search.views import Views
from ontosvc.service import Service
from ontosvc.store import Store

ES = os.environ.get("ONTOSVC_TEST_ES_URL")
pytestmark = pytest.mark.skipif(not ES, reason="set ONTOSVC_TEST_ES_URL to run")


@pytest.fixture(scope="module")
def world():
    """One corpus, discovered and populated, behind two services: reads from the database, reads from Elasticsearch."""
    os.environ["ONTOSVC_ES_PREFIX"] = prefix = f"t{uuid.uuid4().hex[:8]}"
    st = Store()
    plain = Service(st, HeuristicBackend(), Settings(database_url="sqlite://"))
    g = H.Gold(G.generate("saas_support", n_calls=14, n_briefs=4))
    H.ingest_gold(st, g, g.data["documents"])
    for kind in ("discovery", "population"):
        assert plain.run(kind)["status"] == "done"
    a = st.rows(S.assertions, S.assertions.c.status == "committed", limit=3)
    plain.review.decide_item  # noqa: B018  (reviews below go through the store so both tag paths are covered)
    st.set_tag("assertion", a[0]["id"], "ACCEPTED", "ana")
    st.set_tag("assertion", a[1]["id"], "REJECTED", "ana")
    st.update(S.assertions, S.assertions.c.id == a[1]["id"], status="rejected")
    st.set_tag("entity", st.active_entities()[0]["id"], "ACCEPTED", "ana")
    es = Service(st, HeuristicBackend(), Settings(database_url="sqlite://", es_url=ES))
    es.search.ensure()
    yield {"st": st, "pg": TestClient(create_app(plain)), "es": TestClient(create_app(es)), "svc": es, "prefix": prefix}
    es.search.es.drop_all()


def scrub(x):
    """Drop what legitimately differs: highlight snippets, and keys only the Elasticsearch rows carry."""
    if isinstance(x, dict):
        x = {k: scrub(v) for k, v in x.items() if k not in ("snippet", "open_item", "summary")}
        if isinstance(x.get("evidence"), list):
            x["evidence"] = sorted(x["evidence"], key=lambda e: str(e.get("id")))
        if isinstance(x.get("facts"), list) and x["facts"] and isinstance(x["facts"][0], str):
            x["facts"] = sorted(x["facts"])
        return x
    return [scrub(i) for i in x] if isinstance(x, list) else x


def same_list(world, path, params, key=None):
    """Same total, same facets, same rows; and the same order wherever the sort key decides it (ties may differ)."""
    a = world["pg"].get(path, params={**params, "limit": 500}).json()
    r = world["es"].get(path, params={**params, "limit": 500})
    assert r.status_code == 200, r.text
    b = r.json()
    assert a["total"] == b["total"], (path, params, a["total"], b["total"])
    for name, f in a["facets"].items():
        norm = (lambda v: sorted(v, key=lambda i: (-i["n"], i["id"]))) if isinstance(f, list) else (lambda v: v)
        assert norm(f) == norm(b["facets"][name]), (path, params, name)
    ia, ib = {i["id"]: scrub(i) for i in a["items"]}, {i["id"]: scrub(i) for i in b["items"]}
    assert ia == ib, (path, params)
    if key:
        assert [key(i) for i in a["items"]] == [key(i) for i in b["items"]], (path, params, "order")
    return b


def test_lists_answer_the_same_from_elasticsearch(world):
    pg = world["pg"]
    g = pg.get("/ui/graph").json()
    cls = max(g["classes"], key=lambda c: c["instances"])["id"]
    prop = max(g["properties"], key=lambda p: p["facts"])["id"]
    ent = pg.get("/ui/entities", params={"sort": "facts"}).json()["items"][0]
    doc = pg.get("/ui/documents").json()["items"][0]["id"]
    name = lambda i: i["name"].lower()  # noqa: E731
    for params, key in [({}, name), ({"sort": "facts"}, lambda i: i["facts"]), ({"sort": "documents"}, lambda i: i["documents"]),
                        ({"sort": "recent"}, lambda i: i["created_at"]), ({"sort": "class"}, lambda i: (i["class"], i["name"].lower())),
                        ({"class_id": cls}, name), ({"q": ent["name"][:4].lower()}, name), ({"review": "ACCEPTED"}, name),
                        ({"review": "UNREVIEWED", "class_id": cls}, name), ({"q": "zzzz-no-such"}, None)]:
        same_list(world, "/ui/entities", params, key)
    conf = lambda f: f["confidence"] or 0  # noqa: E731
    for params, key in [({}, lambda f: f["created_at"]), ({"sort": "-confidence"}, conf), ({"sort": "confidence"}, conf),
                        ({"sort": "subject"}, lambda f: ((f["subject"] or {}).get("name") or "").lower()), ({"sort": "property"}, lambda f: f["property"]["label"]),
                        ({"property_id": prop}, None), ({"class_id": cls}, None), ({"entity_id": ent["id"]}, None), ({"doc_id": doc}, None),
                        ({"q": ent["name"].lower()}, None), ({"q": ent["name"][:5]}, None), ({"state": "all"}, None), ({"review": "REJECTED"}, None),
                        ({"review": "ACCEPTED,UNREVIEWED"}, None), ({"state": "rejected"}, None), ({"min_conf": 0.8}, None), ({"max_conf": 0.7}, None),
                        ({"min_conf": 0.0, "max_conf": 0.01}, None), ({"flagged": "true"}, None), ({"flagged": "false", "review": "UNREVIEWED"}, None)]:
        same_list(world, "/ui/facts", params, key)
    for params in [{}, {"source_type": "transcript"}, {"source_type": "page"}]:
        same_list(world, "/ui/documents", params, lambda d: (d["date"] or "", d["title"]))
    page = world["es"].get("/ui/facts", params={"offset": 10, "limit": 7}).json()
    assert len(page["items"]) == 7 and page["total"] == pg.get("/ui/facts").json()["total"]


def test_document_search_stems_and_shows_the_matching_passage(world):
    hit = world["es"].get("/ui/documents", params={"q": "renewal"}).json()
    old = world["pg"].get("/ui/documents", params={"q": "renewal"}).json()
    assert hit["total"] >= old["total"] > 0  # "renews" and "renewed" now match as well
    assert all(d["snippet"] and "renew" in d["snippet"].lower() for d in hit["items"])
    assert {d["id"] for d in old["items"]} <= {d["id"] for d in world["es"].get("/ui/documents", params={"q": "renewal", "limit": 500}).json()["items"]}


def test_counts_detail_and_quality_match(world):
    pg, es = world["pg"], world["es"]
    assert pg.get("/ui/graph").json() == es.get("/ui/graph").json()
    ma, mb = pg.get("/metrics").json(), es.get("/metrics").json()
    assert {k: v for k, v in ma.items() if k != "usage"} == {k: v for k, v in mb.items() if k != "usage"}
    assert pg.get("/ui/summary").json()["review"] == es.get("/ui/summary").json()["review"]
    ent = pg.get("/ui/entities", params={"sort": "facts"}).json()["items"][0]["id"]
    a, b = scrub(pg.get(f"/ui/entities/{ent}").json()), scrub(es.get(f"/ui/entities/{ent}").json())
    for k in ("facts", "documents", "history", "possible_duplicates", "merged_from"):
        assert sorted(a.pop(k), key=str) == sorted(b.pop(k), key=str), k
    assert a == b
    assert es.get("/ui/entities/ent_nope").status_code == 404
    qa, qb = pg.get("/ui/team/quality").json(), es.get("/ui/team/quality").json()
    gaps = lambda q: [{**g, "items": sorted(g["items"], key=lambda i: i["id"])} for g in q["gaps"]]  # noqa: E731
    assert qa["headline"] == qb["headline"] and qa["bands"] == qb["bands"] and gaps(qa) == gaps(qb) and qa["conflicts"] == qb["conflicts"]
    assert {c["id"]: c for c in qa["classes"]} == {c["id"]: c for c in qb["classes"]}
    by = {p["id"]: p for p in qb["properties"]}
    assert all(by[p["id"]] == p for p in qa["properties"] if p["id"] in by)


def test_instance_graph_matches(world):
    pg, es = world["pg"], world["es"]
    g = pg.get("/ui/graph").json()
    cls = max(g["classes"], key=lambda c: c["instances"])["id"]
    prop = max((p for p in g["properties"] if p["kind"] == "object"), key=lambda p: p["facts"])["id"]
    hub = pg.get("/ui/instances/graph", params={"limit": 1}).json()["nodes"][0]["id"]
    for params in [{}, {"limit": 12}, {"focus": hub}, {"focus": hub, "depth": 2}, {"focus": hub, "limit": 5}, {"class_id": cls}, {"property_id": prop},
                   {"review": "UNREVIEWED", "min_conf": 0.8}, {"flagged": "true"}, {"focus": hub, "hide": "ent_x", "class_id": cls}]:
        a, b = pg.get("/ui/instances/graph", params=params).json(), es.get("/ui/instances/graph", params=params).json()
        for k in ("total", "truncated", "reachable", "focus"):
            assert a[k] == b[k], (params, k, a[k], b[k])
        assert {n["id"]: n for n in a["nodes"]} == {n["id"]: n for n in b["nodes"]}, params
        strip = lambda e: {**e, "facts": sorted(e["facts"]), "stance": None}  # noqa: E731  (stance of a mixed edge depends on row order)
        assert [strip(e) for e in a["edges"]] == [strip(e) for e in b["edges"]], params
        for name in ("class", "property"):
            assert sorted(a["facets"][name], key=lambda i: i["id"]) == sorted(b["facets"][name], key=lambda i: i["id"]), (params, name)
    ids = ",".join(pg.get("/ui/instances/graph").json()["edges"][0]["facts"])
    assert scrub(pg.get("/ui/instances/facts", params={"ids": ids}).json()) == scrub(es.get("/ui/instances/facts", params={"ids": ids}).json())


def test_search_box_and_hybrid_search(world):
    pg, es, st = world["pg"], world["es"], world["st"]
    ent = st.active_entities()[5]
    q = ent["name"][:4].lower()
    a, b = pg.get("/ui/search", params={"q": q}).json(), es.get("/ui/search", params={"q": q}).json()
    for k in ("classes", "properties", "entities"):
        assert {x["id"] for x in a[k]} == {x["id"] for x in b[k]}, k
    r = es.get("/search", params={"q": ent["name"], "trace": "true"}).json()
    assert r["trace"]["engine"] == "elasticsearch" and {x["retriever"] for x in r["trace"]["retrievers"]} == {"lexical", "vector"}
    assert r["by_kind"]["entities"][0]["id"] == ent["id"] and set(r["by_kind"]["entities"][0]["ranks"]) == {"lexical", "vector"}
    typo = ent["name"][:-1] + ("x" if ent["name"][-1] != "x" else "y")
    assert es.get("/search", params={"q": typo, "kinds": "entities"}).json()["results"][0]["id"] == ent["id"]  # one wrong letter still finds it
    facts = es.get("/search", params={"q": ent["name"], "kinds": "facts", "entity_id": ent["id"], "limit": 50}).json()["results"]
    assert facts and all(ent["id"] in (f["subject_id"], f["object_id"]) and f["evidence"] is not None for f in facts)
    small = es.get("/search", params={"q": "renewal date", "budget_tokens": 30, "limit": 50}).json()
    assert small["tokens"] <= 30 or len(small["results"]) == 1
    assert es.get("/search", params={"q": "x", "mode": "nope"}).status_code == 400
    assert es.get(f"/search/similar/{ent['id']}").status_code == 200
    status = es.get("/search/status").json()
    assert all(m["in_sync"] for k, m in status["models"].items() if "rows" in m), status


def event(table, after=None, before=None, op="u", lsn=None, ts_us=None):
    return {"op": op, "after": after, "before": before, "ts_ms": 0,
            "source": {"table": table, "lsn": lsn or now_us(), "ts_us": ts_us or now_us()}}


def test_change_stream_keeps_the_indices_current(world):
    st, svc = world["st"], world["svc"]
    es, sync, v = svc.search.es, Syncer(svc.search), Views(svc)
    e = next(x for x in st.active_entities() if v.entities(q=x["name"])["items"][0]["facts"] > 0)
    before = v.entities(q=e["name"])["items"][0]
    # rename an entity: its own document and the text of every fact about it follow
    st.update(S.entities, S.entities.c.id == e["id"], name="Quorvex Holdings", norm="quorvex holdings")
    res = sync.handle([event("entities", {"id": e["id"], "name": "Quorvex Holdings"}), event("cdc_marks", {"id": 1, "seq": 41})])
    assert res["seq"] == 41 and es.checkpoint()["seq"] == 41
    assert v.entities(q="quorvex")["items"][0]["id"] == e["id"]
    facts = v.facts(entity_id=e["id"], limit=500)
    assert facts["total"] == before["facts"] and all("Quorvex Holdings" in (f["subject"]["name"], (f["object"] or {}).get("name")) for f in facts["items"])
    assert es.search("facts", {"query": {"match": {"text": "quorvex"}}})["hits"]["total"]["value"] == before["facts"]
    # a review tag arrives: the facet moves
    fid = facts["items"][0]["id"]
    st.set_tag("assertion", fid, "ACCEPTED", "ana")
    sync.handle([event("review_tags", {"target_id": fid, "target_kind": "assertion", "tag": "ACCEPTED", "by": "ana", "at": S.now()}, op="c")])
    assert v.facts(entity_id=e["id"], review="ACCEPTED")["items"][0]["id"] == fid
    # a fact is re-pointed at another entity: the old end loses the fact, the new one gains it (the stream has no old row)
    a = st.get(S.assertions, fid)
    other = next(x for x in st.active_entities() if x["id"] not in (a["subject_id"], a["object_id"]))
    n_other = v.entities(q=other["name"])["items"][0]["facts"]
    st.update(S.assertions, S.assertions.c.id == fid, subject_id=other["id"])
    sync.handle([event("assertions", {**{k: a[k] for k in ("id", "object_id", "property_id", "status", "value_norm", "created_at")}, "subject_id": other["id"]})])
    assert v.entities(q=other["name"])["items"][0]["facts"] == n_other + 1
    old_end = a["subject_id"]
    assert es.mget("entities", [old_end], ["facts"])[old_end]["facts"] == st.count(
        S.assertions, ((S.assertions.c.subject_id == old_end) | (S.assertions.c.object_id == old_end)), S.assertions.c.status.in_(("committed", "pending")))
    # applying the same events again changes nothing
    n = es.count("facts")
    sync.handle([event("entities", {"id": e["id"]}), event("assertions", {"id": fid, "subject_id": other["id"]})])
    assert es.count("facts") == n == st.count(S.assertions)


def test_deleting_a_source_removes_what_was_derived_from_it(world):
    st, svc = world["st"], world["svc"]
    es, sync = svc.search.es, Syncer(svc.search)
    sync.native_versions = False  # this test is about history derived from row events; the versions table has its own below
    doc = st.rows(S.documents, limit=1)[0]
    ev = st.rows(S.evidence, S.evidence.c.doc_id == doc["id"])
    only_here = [f for f in {e["target_id"] for e in ev} if st.count(S.evidence, S.evidence.c.target_id == f, S.evidence.c.doc_id != doc["id"]) == 0]
    assert es.count("chunks", {"term": {"doc_id": doc["id"]}}) > 0 and only_here
    with st.engine.begin() as c:  # what the write side does on a delete: the source, its passages, its evidence, the facts left with no source
        for t, col, ids in ((S.documents, "id", [doc["id"]]), (S.chunks, "doc_id", [doc["id"]]), (S.evidence, "doc_id", [doc["id"]]), (S.assertions, "id", only_here)):
            c.execute(t.delete().where(t.c[col].in_(ids)))
    sync.handle([event("documents", None, {"id": doc["id"]}, "d"), *[event("evidence", None, e, "d") for e in ev],
                 *[event("assertions", None, {"id": f}, "d") for f in only_here]])
    assert es.count("documents", {"ids": {"values": [doc["id"]]}}) == 0 and es.count("chunks", {"term": {"doc_id": doc["id"]}}) == 0
    assert es.count("facts", {"ids": {"values": only_here}}) == 0 and es.count("facts", {"term": {"doc_ids": doc["id"]}}) == 0
    assert es.count("facts") == st.count(S.assertions) and es.count("chunks") == st.count(S.chunks)
    closed = es.search("versions", {"size": 50, "query": {"terms": {"key": [f"assertions:{f}" for f in only_here]}}})["hits"]["hits"]
    assert closed and all(h["_source"]["tx_to"] and not h["_source"]["current"] for h in closed)  # history keeps them, closed


def test_history_is_derived_from_the_stream_and_answers_both_time_axes(world):
    st, svc = world["st"], world["svc"]
    sync, v = Syncer(svc.search), Views(svc)
    sync.native_versions = False
    eid = st.add_entity(st.active_entities()[0]["class_id"], "Halcyon Ltd")
    row = st.get(S.entities, eid)
    t1, t2, t3 = "2026-03-01T00:00:00.000000+00:00", "2026-06-01T00:00:00.000000+00:00", "2026-09-01T00:00:00.000000+00:00"
    us = lambda t: int(__import__("datetime").datetime.fromisoformat(t).timestamp() * 1e6)  # noqa: E731
    sync.handle([event("entities", row, op="c", lsn=100, ts_us=us(t1))])
    sync.handle([event("entities", {**row, "name": "Halcyon Group"}, lsn=200, ts_us=us(t2))])
    sync.handle([event("entities", {**row, "name": "Halcyon Group"}, lsn=200, ts_us=us(t2))])  # a replay records nothing new
    hist = v.as_of("entities", When(tx_from="2026-01-01", tx_to="2027-01-01"), filters={"logical_id": eid})
    assert [(h["name"], h["tx_from"], h["tx_to"]) for h in sorted(hist["items"], key=lambda h: h["tx_from"])] == [("Halcyon Ltd", t1, t2), ("Halcyon Group", t2, None)]
    assert [h["name"] for h in v.as_of("entities", When(tx_at="2026-04-15"), filters={"logical_id": eid})["items"]] == ["Halcyon Ltd"]
    assert [h["name"] for h in v.as_of("entities", When(tx_at="2026-07-15"), filters={"logical_id": eid})["items"]] == ["Halcyon Group"]
    assert v.as_of("entities", When(tx_at="2026-02-01"), filters={"logical_id": eid})["total"] == 0  # not yet known
    assert [h["name"] for h in v.as_of("entities", When(), filters={"logical_id": eid})["items"]] == ["Halcyon Group"]  # current belief
    # a fact with a valid period: found by a point inside it and by a period that overlaps it, on either axis
    a = st.rows(S.assertions, S.assertions.c.status == "committed", limit=1)[0]
    fact = {**a, "subject_id": eid, "valid_from": "2026-01-01", "valid_to": "2026-05-01"}
    sync.handle([event("assertions", fact, op="c", lsn=300, ts_us=us(t2))])
    sync.handle([event("assertions", None, {"id": a["id"]}, "d", lsn=400, ts_us=us(t3))])
    key = {"logical_id": a["id"]}
    assert v.as_of("assertions", When(valid_at="2026-02-01", tx_at="2026-07-01"), filters=key)["items"][0]["subject"] == "Halcyon Group"
    assert v.as_of("assertions", When(valid_at="2026-05-01", tx_at="2026-07-01"), filters=key)["total"] == 0  # the period is half-open
    assert v.as_of("assertions", When(valid_at="2026-02-01", tx_at="2026-10-01"), filters=key)["total"] == 0  # deleted by then
    assert v.as_of("assertions", When(valid_from="2026-04-01", valid_to="2026-08-01", tx_from="2026-08-01", tx_to="2026-12-01"), filters=key)["total"] == 1
    assert v.as_of("assertions", When(valid_from="2026-05-01", valid_to="2026-08-01", tx_at="2026-07-01"), filters=key)["total"] == 0
    r = world["es"].get("/search/asof/assertions", params={"tx_at": "2026-07-01", "valid_at": "2026-02-01", "logical_id": a["id"]})
    assert r.status_code == 200 and r.json()["total"] == 1
    assert world["es"].get("/search/asof/assertions", params={"tx_at": "yesterday"}).status_code == 400


def test_a_versions_table_is_indexed_as_it_is(world):
    """The bitemporal write model keeps one `versions` row per belief; its rows go into the index unchanged."""
    svc = world["svc"]
    sync, v = Syncer(svc.search), Views(svc)
    sync.native_versions = True
    e = world["st"].active_entities()[1]
    base = {"kind": "entities", "id": e["id"], "valid_from": "2026-01-01T00:00:00+00:00", "valid_to": None, "author_kind": "human", "author": "ana",
            "reason": "rename"}
    v1 = {**base, "vid": "ver_a1", "tx_from": "2026-02-01T00:00:00.000000+00:00", "tx_to": "2026-03-01T00:00:00.000000+00:00",
          "data": '{"name": "Old Name", "class_id": "%s", "status": "active"}' % e["class_id"], "prev_vid": None}
    v2 = {**base, "vid": "ver_a2", "tx_from": "2026-03-01T00:00:00.000000+00:00", "tx_to": None,
          "data": '{"name": "New Name", "class_id": "%s", "status": "active"}' % e["class_id"], "prev_vid": "ver_a1"}
    res = sync.handle([event("versions", v1, op="c"), event("versions", v2, op="c"), event("versions", None, {"vid": "ver_a1"}, "d")])
    assert res["written"]["versions"]["indexed"] == 2 and "entities" in res["written"]  # the current document is rebuilt too
    key = {"logical_id": e["id"], "author": "ana"}
    assert [h["name"] for h in v.as_of("entities", When(tx_at="2026-02-15"), filters=key)["items"]] == ["Old Name"]
    assert [h["vid"] for h in v.as_of("entities", When(), filters=key)["items"]] == ["ver_a2"]
    assert v.as_of("entities", When(tx_from="2026-01-01", tx_to="2026-12-31"), filters=key)["total"] == 2  # a prune in Postgres removed nothing here


def test_rebuild_switches_over_and_never_loses_or_reverts_a_write(world):
    st, svc = world["st"], world["svc"]
    es, search = svc.search.es, svc.search
    old = es.serving("entities")
    building = es.create("entities")  # a rebuild in progress: the stream must write to both indices
    e = st.active_entities()[2]
    st.update(S.entities, S.entities.c.id == e["id"], name="Midstream Rename")
    Syncer(search).handle([event("entities", {"id": e["id"]})])
    for idx in (old, building):
        assert es.req("GET", f"/{idx}/_source/{e['id']}")["name"] == "Midstream Rename"
    stale = search.projector.entities([e["id"]])[0] | {"name": "Stale Value"}
    assert es.bulk("entities", [stale], version=now_us() - 60_000_000)["stale"] == 2  # built from an older read: refused in both
    es.req("DELETE", f"/{building}")
    es._targets.clear()
    n = search.reindex(["entities", "facts"])
    assert es.serving("entities") != old and es.physical("entities") == [es.serving("entities")]
    assert n["entities"] == st.count(S.entities) and es.mget("entities", [e["id"]], ["name"])[e["id"]]["name"] == "Midstream Rename"


# ---- time travel on the normal routes, answered from the versions index -------------------------------------

@pytest.fixture(scope="module")
def past(tmp_path_factory):
    """A store with a real history (dated calls read one at a time, a person's edits, a merge, a source deletion),
    behind two services on the same database file: one reads the past from the versions table, one from Elasticsearch."""
    from ontosvc.cascade import delete_document
    from ontosvc.evals import temporal as TE
    from ontosvc.temporal_api import ValidityIn, set_fact_validity

    os.environ["ONTOSVC_ES_PREFIX"] = prefix = f"t{uuid.uuid4().hex[:8]}"
    url = f"sqlite:///{tmp_path_factory.mktemp('past')}/past.db"
    st = Store(url)
    svc = Service(st, HeuristicBackend(), Settings(database_url=url))
    run = TE.Run(svc.backend, svc)
    docs = sorted(TE.build_world(n_accounts=4)["docs"], key=lambda d: (d["date"], d["ref"]))
    marks = []
    for i, d in enumerate(docs[3:] + docs[:3]):  # the three oldest calls arrive last
        run.read(d)
        if i % 9 == 4:
            marks.append(S.bt.micros(S.bt.dt.datetime.fromtimestamp(st._last_us / 1e6, S.bt.dt.timezone.utc)))
    live = [a for a in st.rows(S.assertions) if a["status"] == "committed" and a["assertion_status"] == "asserted"]
    set_fact_validity(svc, live[0]["id"], ValidityIn(valid_from="2025-12-01", valid_to=None, reviewer="dana", reason="test"))
    st.set_tag("assertion", live[1]["id"], "REJECTED", "dana")
    e = st.active_entities()[0]
    with st.acting("human", "dana", "renamed in the world"):
        st.update(S.entities, S.entities.c.id == e["id"], _effective="2026-05-01", name=e["name"] + " Group")
    marks.append(S.bt.micros(S.bt.dt.datetime.fromtimestamp(st._last_us / 1e6, S.bt.dt.timezone.utc)))
    delete_document(st, run.doc_ids[docs[5]["ref"]], "dana")
    st2 = Store(url)
    es = Service(st2, HeuristicBackend(), Settings(database_url=url, es_url=ES))
    es.search.ensure()
    assert es.store.reader is not es.store.temporal and st.reader is st.temporal
    yield {"st": st, "st2": st2, "svc": es, "pg": TestClient(create_app(svc)), "es": TestClient(create_app(es)), "marks": marks,
           "entity": e["id"], "fact": live[0]["id"], "reader": es.store.reader}
    es.search.es.drop_all()


def test_version_reads_from_elasticsearch_equal_the_table(past):
    """Every read of bitemporal.Temporal, at points chosen to sit exactly on version boundaries (to the microsecond,
    which is finer than Elasticsearch stores) and around valid-time days."""
    T, R = past["st2"].temporal, past["reader"]
    with past["st"].raw_engine.connect() as c:
        bounds = sorted({x for r in c.execute(S.versions.select()) for x in (r.tx_from, r.tx_to) if x})
    us = lambda t, d: S.bt.micros(S.bt.dt.datetime.fromisoformat(t) + S.bt.dt.timedelta(microseconds=d))  # noqa: E731
    txs = [None, *past["marks"], *[us(b, d) for b in bounds[:: max(1, len(bounds) // 12)] for d in (-1, 0, 1)], "2026-01-01", "2030-01-01"]
    valids = [None, "2026-02-01", "2026-05-01", "2026-04-30", "2026-07-15", "2026-05-01T00:00:00.000000+00:00", "2025-12-01"]
    n = 0
    for kind in ("assertions", "entities", "evidence", "documents", "review_tags", "mentions"):
        for tx in txs:
            for va in valids:
                for world in ((True, False) if va else (True,)):
                    assert R.snapshot(kind, va, tx, valid_filter=world) == T.snapshot(kind, va, tx, valid_filter=world), (kind, va, tx, world)
                    n += 1
    assert n > 500
    for fid in [past["fact"], *[v["id"] for v in T.snapshot("assertions")[:15]]]:
        assert R.history("assertions", fid) == T.history("assertions", fid)
        for tx in txs[:8]:
            assert R.get("assertions", fid, tx) == T.get("assertions", fid, tx)
    assert R.history("entities", past["entity"]) == T.history("entities", past["entity"]) and len(R.history("entities", past["entity"])) > 1
    mid = past["marks"][len(past["marks"]) // 2]
    for kw in ({}, {"kind": "assertions"}, {"kind": "assertions", "valid_from": "2026-03-01", "valid_to": "2026-06-01"},
               {"tx_from": past["marks"][0], "tx_to": mid}, {"kind": "entities", "tx_to": mid}, {"kind": "assertions", "limit": 7},
               {"tx_from": mid, "limit": 3}, {"valid_to": "2026-03-01", "tx_from": bounds[40], "tx_to": bounds[90]}):
        assert R.range(**kw) == T.range(**kw), kw
    for a in ((None, None), (past["marks"][0], mid), (mid, None), (bounds[10], bounds[11]), (None, bounds[30])):
        for kw in ({}, {"kind": "assertions"}, {"limit": 5}):
            assert R.learned(*a, **kw) == T.learned(*a, **kw), (a, kw)
    assert R.axes() == T.axes()
    assert R.diff("assertions", S.bt.Point("2026-04-01", past["marks"][0]), S.bt.Point(None, mid)) == \
        T.diff("assertions", S.bt.Point("2026-04-01", past["marks"][0]), S.bt.Point(None, mid))
    assert R.stats["fallback"] == 0 and R.stats["elasticsearch"] > 600


def test_every_route_answers_the_same_about_the_past_from_elasticsearch(past):
    """The routes of the workbench and the API with valid_at / tx_at: same answer whether the past is rebuilt from the
    versions table or from Elasticsearch, and Elasticsearch is the one that answered."""
    pg, es, R = past["pg"], past["es"], past["reader"]
    before = dict(R.stats)
    points = [{"valid_at": "2026-04-01"}, {"valid_at": "2026-07-15"}, {"tx_at": past["marks"][0]}, {"tx_at": past["marks"][-1]},
              {"valid_at": "2026-03-10", "tx_at": past["marks"][1]}, {"valid_at": "2026-06-01", "tx_at": past["marks"][-1]}]
    routes = [("/ui/facts", {"limit": 500}), ("/ui/facts", {"state": "all", "limit": 500}), ("/ui/entities", {"limit": 500}),
              (f"/ui/entities/{past['entity']}", {}), ("/ui/summary", {}), ("/ui/documents", {"limit": 500}), ("/ui/graph", {}),
              ("/assertions", {"limit": 1000}), ("/entities", {"limit": 1000}), ("/ontology", {}),
              ("/temporal/snapshot/assertions", {}), (f"/temporal/timeline/{past['entity']}", {})]
    n = 0
    for p in points:
        for path, params in routes:
            a, b = pg.get(path, params={**params, **p}), es.get(path, params={**params, **p})
            assert a.status_code == b.status_code == 200, (path, p, a.text[:200], b.text[:200])
            assert scrub(a.json()) == scrub(b.json()), (path, p)
            n += 1
    # the past differs from the present, so the comparison above is not between two copies of today
    assert es.get("/ui/facts", params={"limit": 500, **points[2]}).json()["total"] != es.get("/ui/facts", params={"limit": 500}).json()["total"]
    for path, params in [(f"/temporal/history/fact/{past['fact']}", {}), ("/temporal/axes", {}), ("/temporal/learned", {"tx_from": past["marks"][0], "limit": 50}),
                         ("/temporal/range", {"kind": "assertions", "valid_from": "2026-03-01", "valid_to": "2026-06-01"}),
                         (f"/temporal/plane/{past['entity']}/subscribesTo", {})]:
        a, b = pg.get(path, params=params).json(), es.get(path, params=params).json()
        a.pop("now", None), b.pop("now", None)
        assert a == b, path
    assert R.stats["fallback"] == before["fallback"] == 0 and R.stats["elasticsearch"] > before["elasticsearch"] + 20


def test_an_index_that_is_behind_does_not_answer_for_the_latest_belief(past, monkeypatch):
    """A write the index has not seen yet: the latest belief comes from the table (a snapshot is kept once built, so
    a stale one must never be built), while a past moment the index covers is still answered from it."""
    st2, R = past["st2"], past["reader"]
    monkeypatch.setattr(past["svc"].search, "wait_ms", 60)
    e = st2.active_entities()[1]
    st2.update(S.entities, S.entities.c.id == e["id"], name=e["name"] + " Renamed")  # no change stream in this test: the index is now behind
    before = dict(R.stats)
    with S.view(valid_at="2026-07-15"):
        assert st2.get(S.entities, e["id"])["name"] == e["name"] + " Renamed"
    assert R.stats["fallback"] > before["fallback"]
    served = R.stats["elasticsearch"]
    # the same versions with the same content; only the end of belief of the version closed a moment ago is not in the index yet
    open_end = lambda vs: [{**v, "tx_to": None} for v in vs]  # noqa: E731
    assert open_end(R.snapshot("entities", None, past["marks"][0])) == open_end(st2.temporal.snapshot("entities", None, past["marks"][0]))
    assert R.stats["elasticsearch"] == served + 1
    past["svc"].search.reindex(["versions"])  # caught up again
    falls = R.stats["fallback"]
    assert R.snapshot("entities") == st2.temporal.snapshot("entities") and R.stats["fallback"] == falls
