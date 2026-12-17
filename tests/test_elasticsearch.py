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


# ---- the past, served from Elasticsearch -------------------------------------------------------------------------

@pytest.fixture(scope="module")
def past():
    """Dated calls read one at a time, then a correction, a rename and a deleted source: a log with history on both axes.
    Two services over the one store: `pg` reads the past from the versions table, `es` from the versions index."""
    import sqlalchemy as sa

    from ontosvc.cascade import delete_document
    from ontosvc.evals import temporal as TE

    os.environ["ONTOSVC_ES_PREFIX"] = f"t{uuid.uuid4().hex[:8]}"
    run = TE.Run(HeuristicBackend())
    st, plain, marks = run.st, run.svc, []
    docs = sorted(TE.build_world()["docs"], key=lambda d: (d["date"], d["ref"]))[:36]
    for d in docs[4:] + docs[:4]:  # the four oldest calls turn up last
        run.read(d)
        marks.append(S.bt.today())
    e = max(st.active_entities(), key=lambda e: st.count(S.assertions, S.assertions.c.subject_id == e["id"]))
    with st.acting("human", "ana", "renamed"):
        st.update(S.entities, S.entities.c.id == e["id"], name="Brightwater Renamed", norm="brightwater renamed")
    a = st.rows(S.assertions, S.assertions.c.subject_id == e["id"], S.assertions.c.status == "committed", limit=2)
    st.set_tag("assertion", a[0]["id"], "ACCEPTED", "ana")
    st.update(S.assertions, S.assertions.c.id == a[1]["id"], valid_to="2026-05-01", _effective="2026-05-01")  # a change in the world
    marks.append(S.bt.today())
    gone = st.rows(S.documents, limit=1)[0]
    delete_document(st, gone["id"], "ana")
    marks.append(S.bt.today())
    svc = Service(st, HeuristicBackend(), Settings(database_url="sqlite://", es_url=ES))
    svc.search.ensure()
    svc.search.asof.wait_ms = 60_000  # a read waits for the read models of its point, so every answer below comes from them
    sql: list[str] = []
    sa.event.listen(st.raw_engine, "before_cursor_execute", lambda conn, cur, stmt, *a: sql.append(stmt))
    yield {"st": st, "pg": TestClient(create_app(plain)), "es": TestClient(create_app(svc)), "svc": svc, "marks": marks, "entity": e, "gone": gone,
           "sql": sql, "points": [{"tx_at": marks[10]}, {"valid_at": "2026-04-01"}, {"valid_at": "2026-03-10", "tx_at": marks[-3]}, {"tx_at": marks[-2]}]}
    svc.search.es.drop_all()


def test_every_read_at_a_past_point_answers_the_same_from_elasticsearch(past):
    pg, es = past["pg"], past["es"]
    for pt in past["points"]:
        n0 = past["svc"].search.asof.built
        ents = same_list(past, "/ui/entities", {**pt, "sort": "facts"}, lambda i: i["facts"])
        assert past["svc"].search.asof.built == n0 + 1  # the read models of this point were built, once
        top = ents["items"][0]
        g = pg.get("/ui/graph", params=pt).json()
        assert g == es.get("/ui/graph", params=pt).json()
        cls = max(g["classes"], key=lambda c: c["instances"])["id"]
        prop = max(g["properties"], key=lambda p: p["facts"])["id"]
        for params in ({}, {"class_id": cls}, {"q": top["name"][:4].lower()}, {"review": "UNREVIEWED"}, {"sort": "recent"}):
            same_list(past, "/ui/entities", {**pt, **params})
        for params in ({}, {"state": "all"}, {"property_id": prop}, {"class_id": cls}, {"entity_id": top["id"]}, {"q": top["name"].lower()},
                       {"review": "ACCEPTED,UNREVIEWED"}, {"min_conf": 0.8}, {"sort": "subject"}, {"flagged": "false"}):
            same_list(past, "/ui/facts", {**pt, **params})
        same_list(past, "/ui/documents", pt, lambda d: (d["date"] or "", d["title"]))
        ma, mb = pg.get("/metrics", params=pt).json(), es.get("/metrics", params=pt).json()
        assert {k: v for k, v in ma.items() if k != "usage"} == {k: v for k, v in mb.items() if k != "usage"}
        assert pg.get("/ui/summary", params=pt).json()["review"] == es.get("/ui/summary", params=pt).json()["review"]
        a, b = scrub(pg.get(f"/ui/entities/{top['id']}", params=pt).json()), scrub(es.get(f"/ui/entities/{top['id']}", params=pt).json())
        for k in ("facts", "documents", "history", "possible_duplicates", "merged_from"):
            assert sorted(a.pop(k), key=str) == sorted(b.pop(k), key=str), (pt, k)
        assert a == b
        for params in ({}, {"focus": top["id"], "depth": 2}, {"class_id": cls}):
            x, y = pg.get("/ui/instances/graph", params={**pt, **params}).json(), es.get("/ui/instances/graph", params={**pt, **params}).json()
            assert {n["id"]: n for n in x["nodes"]} == {n["id"]: n for n in y["nodes"]} and x["total"] == y["total"], (pt, params)
            assert [{**e, "facts": sorted(e["facts"]), "stance": None} for e in x["edges"]] == [{**e, "facts": sorted(e["facts"]), "stance": None} for e in y["edges"]]
        qa, qb = pg.get("/ui/team/quality", params=pt).json(), es.get("/ui/team/quality", params=pt).json()
        med = lambda q: {k: v for k, v in q["headline"].items() if k != "median_confidence"}  # noqa: E731  (the two engines pick the median of an even count differently)
        assert med(qa) == med(qb) and qa["bands"] == qb["bands"]
        assert past["svc"].search.asof.built == n0 + 1  # and every later read of the point used them
    # the points differ from each other and from now: the comparison above was not of one state with itself
    totals = {es.get("/ui/facts", params={**pt, "state": "all"}).json()["total"] for pt in [*past["points"], {}]}
    assert len(totals) >= 4
    # the renamed entity carries its old name before the rename, and the deleted source is still there before its deletion
    old = es.get(f"/ui/entities/{past["entity"]["id"]}", params={"tx_at": past["marks"][-3]}).json()
    assert old["name"] == past["entity"]["name"] != "Brightwater Renamed"
    assert past["gone"]["id"] in {d["id"] for d in es.get("/ui/documents", params={"tx_at": past["marks"][-2], "limit": 500}).json()["items"]}
    assert past["gone"]["id"] not in {d["id"] for d in es.get("/ui/documents", params={"limit": 500}).json()["items"]}
    src = es.get(f"/ui/documents/{past['gone']['id']}", params={"tx_at": past["marks"][-2]})
    assert src.status_code == 200 and past["gone"]["body"][:40] in str(src.json())  # its text comes from the blobs index


def test_a_past_read_does_not_touch_the_write_database(past):
    es, sql = past["es"], past["sql"]
    for pt in past["points"]:
        top = es.get("/ui/entities", params={**pt, "sort": "facts"}).json()["items"][0]["id"]  # builds the point if it is not there
        del sql[:]
        for path in ("/ui/facts", "/ui/entities", "/ui/documents", "/ui/graph", "/metrics", "/ui/summary", "/ui/instances/graph",
                     f"/ui/entities/{top}", "/ui/team/quality", "/ui/history", "/ui/search?q=bright", "/ontology", "/assertions"):
            r = es.get(path, params=pt)
            assert r.status_code == 200, (path, r.text[:200])
        assert sql == [], sql[:5]
    past["pg"].get("/ui/facts", params=past["points"][0])
    assert sql  # the same read without Elasticsearch does read the database (the listener works)


def test_the_version_log_reads_the_same_from_the_index_to_the_microsecond(past):
    st, svc = past["st"], past["svc"]
    T, E = st.temporal, svc.search.history
    assert svc.history() is E and E.ready()
    log = T.range(limit=10**7)
    txs = sorted({v["tx_from"] for v in log})
    close = [(a, b) for a, b in zip(txs, txs[1:]) if a[:23] == b[:23]]
    assert close, "the fixture has versions written within one millisecond of each other"
    snap = lambda vs: sorted(vs, key=lambda v: (v["id"], v["tx_from"], v["vid"]))  # noqa: E731  (the table leaves the slices of one thing unordered)
    probes = [*txs[::max(1, len(txs) // 25)], *[t for pair in close[:10] for t in pair], "2026-03-01", "2031-01-01"]
    for tx in probes:
        for kind, valid in (("assertions", None), ("assertions", "2026-04-01"), ("entities", "2026-06-15T12:00:00.000000+00:00"), ("evidence", None), ("class", None)):
            assert snap(T.snapshot(kind, valid, tx)) == E.snapshot(kind, valid, tx), (kind, valid, tx)
    assert snap(T.snapshot("assertions")) == E.snapshot("assertions")
    assert snap(T.snapshot("assertions", "2026-04-01", valid_filter=False)) == E.snapshot("assertions", "2026-04-01", valid_filter=False)
    fid = max((v for v in log if v["kind"] == "assertions"), key=lambda v: sum(1 for x in log if x["id"] == v["id"]))["id"]
    assert T.history("assertions", fid) == E.history("assertions", fid) and len(E.history("assertions", fid)) > 1
    assert T.get("assertions", fid, txs[len(txs) // 2]) == E.get("assertions", fid, txs[len(txs) // 2]) and T.get("assertions", fid) == E.get("assertions", fid)
    order = lambda vs: sorted(vs, key=lambda v: (v["tx_from"], v["vid"]))  # noqa: E731  (the table leaves ties in tx_from unordered)
    for kw in ({}, {"kind": "assertions", "valid_from": "2026-03-01", "valid_to": "2026-05-01"}, {"tx_from": close[0][0], "tx_to": close[0][1]},
               {"kind": "entities", "tx_from": txs[len(txs) // 3]}, {"kind": "assertions", "valid_from": "2026-05-01", "tx_to": txs[len(txs) // 2]}):
        assert order(T.range(**kw, limit=10**6)) == E.range(**kw, limit=10**6), kw
    assert [v["vid"] for v in E.range("assertions", limit=7)] == [v["vid"] for v in order(T.range("assertions", limit=10**6))[:7]]
    for a, b, kind in ((txs[5], txs[40], None), (close[0][1], None, "assertions"), (None, close[0][1], "evidence")):
        assert order(T.learned(a, b, kind, 10**6)) == E.learned(a, b, kind, 10**6), (a, b, kind)
    eid = past["entity"]["id"]
    assert order(T.facts_of(eid)) == E.facts_of(eid) and E.facts_of(eid)
    d1, d2 = S.bt.Point.of("2026-03-01", txs[len(txs) // 2]), S.bt.Point.of("2026-06-01", None)
    assert T.diff("assertions", d1, d2) == E.diff("assertions", d1, d2)
    xa, xb = T.axes(), E.axes()
    key = lambda m: (m["at"], m["author_kind"] or "")  # noqa: E731
    assert {**xa, "tx_marks": sorted(xa["tx_marks"], key=key)} == {**xb, "tx_marks": sorted(xb["tx_marks"], key=key)}
    # and over HTTP: the /temporal routes of the two services agree
    pg, es = past["pg"], past["es"]
    for path, params in ((f"/temporal/history/fact/{fid}", {}), (f"/temporal/timeline/{eid}", {}), (f"/temporal/timeline/{eid}", {"tx_at": txs[len(txs) // 2]}),
                         ("/temporal/snapshot/assertions", {"valid_at": "2026-04-01", "tx_at": txs[len(txs) // 2]}),
                         ("/temporal/diff", {"from_valid": "2026-03-01", "to_valid": "2026-06-01"}), ("/temporal/learned", {"tx_from": txs[-30], "kind": "assertions"})):
        ra, rb = pg.get(path, params=params), es.get(path, params=params)
        assert ra.status_code == rb.status_code == 200 and ra.json() == rb.json(), path
    prop = next(v["data"]["property_id"] for v in E.facts_of(eid) if v["data"]["subject_id"] == eid)
    assert pg.get(f"/temporal/plane/{eid}/{prop}").json() == es.get(f"/temporal/plane/{eid}/{prop}").json()


def test_the_timeline_film_is_the_same_from_the_index(past, monkeypatch):
    """The film behind the timeline screen reads the version log through `svc.history()`: same answer from either reader."""
    from ontosvc.timeline_api import film

    st, svc = past["st"], past["svc"]
    assert svc.history() is svc.search.history
    from_index = [film(svc), film(svc, focus=past["entity"]["id"])]
    monkeypatch.setattr(svc, "history", lambda: st.temporal)
    from_table = [film(svc), film(svc, focus=past["entity"]["id"])]
    for a, b in zip(from_index, from_table):
        assert a["steps"] and a["facts"] and {**a, "now": None} == {**b, "now": None}


def test_past_read_models_follow_the_log_and_are_kept_few(past, monkeypatch):
    from ontosvc.search import history as Hs

    st, svc, es = past["st"], past["svc"], past["es"]
    asof, sync = svc.search.asof, Syncer(svc.search)
    V = S.versions
    feed = lambda since: sync.handle([event("versions", r, op="c") for r in st.raw_rows(V, (V.c.tx_from > since) | (V.c.tx_to > since))])  # noqa: E731
    # "what was true in April, as believed today" moves when today's belief moves
    open_pt, was = {"valid_at": "2026-04-01"}, S.bt.today()
    before = es.get("/ui/entities", params={**open_pt, "limit": 500}).json()
    n = asof.built
    assert es.get("/ui/entities", params={**open_pt, "limit": 500}).json() == before and asof.built == n
    eid = st.add_entity(st.active_entities()[0]["class_id"], "Kestrel Works")
    st.update(S.entities, S.entities.c.id == eid, valid_from="2026-01-01")
    feed(was)
    after = es.get("/ui/entities", params={**open_pt, "limit": 500}).json()
    assert after["total"] == before["total"] + 1 and asof.built == n + 1
    assert same_list(past, "/ui/entities", open_pt)["total"] == after["total"]
    # a settled point in the past is built once and not again, whatever is written afterwards
    monkeypatch.setattr(Hs, "SETTLE_S", 0)
    old_pt = {"tx_at": past["marks"][10]}
    es.get("/ui/facts", params=old_pt)
    n, was = asof.built, S.bt.today()
    st.add_entity(st.active_entities()[0]["class_id"], "Osprey Mills")
    feed(was)
    es.get("/ui/facts", params=old_pt)
    assert asof.built == n
    # a set removed under a running service (another process evicted it) is rebuilt by the read that misses it
    sets = asof._sets()
    asof._drop([i for v in sets.values() for i in v])
    assert asof.status()["sets"] == 0
    assert same_list(past, "/ui/facts", old_pt)["total"] > 0 and asof.built == n + 1
    # only the newest few points are kept
    monkeypatch.setattr(asof, "keep", 2)
    for m in past["marks"][3:8]:
        assert es.get("/ui/graph", params={"tx_at": m}).status_code == 200
    assert asof.status()["sets"] == 2 and asof.status()["indices"] == 10
    # erasing source text (a purge) leaves no copy of it in any read model of a past point
    sync.handle([event("blobs", None, {"sha": "0" * 64}, "d")])
    assert asof.status()["sets"] == 0


def test_closing_a_large_version_keeps_its_content(past):
    """Postgres leaves an unchanged large `data` out of the log record of the update that closes a version."""
    st, svc = past["st"], past["svc"]
    sync, V = Syncer(svc.search), S.versions
    v = st.raw_rows(V, V.c.kind == "entities", V.c.tx_to.is_(None))[0]
    closed = {k: x for k, x in v.items() if k != "data"} | {"tx_to": S.bt.today()}
    with st.raw_engine.begin() as c:
        c.execute(V.update().where(V.c.vid == v["vid"]).values(tx_to=closed["tx_to"]))
    try:
        sync.handle([event("versions", closed)])
        doc = svc.search.es.mget("versions", [v["vid"]])[v["vid"]]
        assert doc["row"] == v["data"] and doc["name"] == v["data"]["name"] and doc["raw"]["tx_to"] == closed["tx_to"] and not doc["current"]
    finally:
        with st.raw_engine.begin() as c:
            c.execute(V.update().where(V.c.vid == v["vid"]).values(tx_to=None))
        sync.handle([event("versions", v)])


def test_an_index_from_an_older_release_falls_back_until_it_is_rebuilt(past):
    svc, es = past["svc"], past["es"]
    E, raw = svc.search.history, svc.search.es
    old = raw.serving("versions")
    raw.req("PUT", f"/{old}/_mapping", {"_meta": {"dims": raw.dims, "rev": 1}})  # as an index built before whole rows were stored
    E._ready = (False, 0.0)
    try:
        assert not E.ready() and svc.history() is svc.store.temporal
        n = svc.search.asof.built
        pt = past["points"][0]
        assert same_list(past, "/ui/facts", pt)["total"] > 0 and svc.search.asof.built == n  # answered from the table, as before
        assert es.get("/search/status").json()["time_travel"]["from_elasticsearch"] is False
        assert "versions" in svc.search.ensure()  # what `ontosvc cdc run` does at start
        E._ready = (False, 0.0)
        assert E.ready() and raw.serving("versions") != old
        assert same_list(past, "/ui/facts", pt)["total"] > 0 and svc.search.asof.built == n + 1
    finally:
        E._ready = (False, 0.0)


def test_the_first_read_of_a_point_does_not_wait_for_its_read_models(past, monkeypatch):
    svc, es, sql = past["svc"], past["es"], past["sql"]
    asof = svc.search.asof
    asof.wait()
    asof.drop_all()
    monkeypatch.setattr(asof, "wait_ms", 0)
    hold = asof._slot
    hold.acquire()  # the build cannot start: every read below is answered while the point has no read models
    try:
        pt, n = {"tx_at": past["marks"][20], "valid_at": "2026-03-20"}, asof.built
        del sql[:]
        during = [same_list(past, "/ui/facts", {**pt, "state": "all"}), same_list(past, "/ui/entities", pt)]
        assert asof.built == n and asof.status()["sets"] == 0 and during[0]["total"] > 0
        del sql[:]
        assert es.get("/ui/facts", params={**pt, "state": "all", "limit": 500}).json()["total"] == during[0]["total"] and sql == []  # still not Postgres
    finally:
        hold.release()
    asof.wait()
    assert asof.built == n + 1 and asof.status()["sets"] == 1
    now = [same_list(past, "/ui/facts", {**pt, "state": "all"}), same_list(past, "/ui/entities", pt)]  # rows and facets compared inside
    assert [x["total"] for x in now] == [x["total"] for x in during] and asof.built == n + 1
