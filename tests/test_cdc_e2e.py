"""The whole path on real services: Postgres WAL -> Debezium (Kafka Connect) -> Kafka -> projector -> Elasticsearch.

Runs only when ONTOSVC_TEST_CDC=1, against `docker compose up -d db es kafka connect` on the default ports:
    ONTOSVC_TEST_CDC=1 ONTOSVC_TEST_PG_URL=postgresql+psycopg://onto:onto@localhost:5432/onto \\
    ONTOSVC_TEST_ES_URL=http://localhost:9200 ONTOSVC_CDC_DB_HOST=db pytest tests/test_cdc_e2e.py
The database named by ONTOSVC_TEST_PG_URL is wiped.
"""
import os
import threading
import time
import uuid

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from ontosvc import store as S
from ontosvc.api import create_app
from ontosvc.backends.heuristic import HeuristicBackend
from ontosvc.config import Settings
from ontosvc.evals import gold as G
from ontosvc.evals import harness as H
from ontosvc.search import cdc
from ontosvc.search.core import When
from ontosvc.search.views import Views
from ontosvc.service import Service
from ontosvc.store import Store

PG, ES = os.environ.get("ONTOSVC_TEST_PG_URL"), os.environ.get("ONTOSVC_TEST_ES_URL")
CONNECT = os.environ.get("ONTOSVC_CONNECT_URL", "http://localhost:8083")
KAFKA = os.environ.get("ONTOSVC_KAFKA_BOOTSTRAP", "localhost:29092")
pytestmark = pytest.mark.skipif(not (os.environ.get("ONTOSVC_TEST_CDC") and PG and ES), reason="set ONTOSVC_TEST_CDC=1 with the PG and ES urls to run")


def wait_for(cond, seconds=30.0, what=""):
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}")


def test_postgres_to_elasticsearch_through_debezium():
    os.environ["ONTOSVC_ES_PREFIX"] = f"e{uuid.uuid4().hex[:8]}"
    os.environ["ONTOSVC_SYNC_WAIT_MS"] = "20000"
    eng = sa.create_engine(PG)
    with eng.begin() as c:  # a clean database; the replication slot and the connector are reused if they exist
        for t in sa.inspect(c).get_table_names():
            c.execute(sa.text(f'DROP TABLE IF EXISTS "{t}" CASCADE'))
    st = Store(PG)
    plain = Service(st, HeuristicBackend(), Settings(database_url=PG))
    pg = TestClient(create_app(plain))  # creates every table, including the team and knowledge ones
    svc = Service(st, HeuristicBackend(), Settings(database_url=PG, es_url=ES))
    native = "versions" in sa.inspect(st.engine).get_table_names()  # the bitemporal write model: history comes from its versions table
    assert ("versions" if native else "assertions") in cdc.prepare_postgres(st)["tables"]
    status = cdc.register_connector(CONNECT, cdc.connector_config(st), wait=120)
    assert status["tasks"][0]["state"] == "RUNNING"
    svc.search.ensure()
    es_client = TestClient(create_app(svc))
    stop, ready, errors = threading.Event(), threading.Event(), []

    def project():
        try:
            cdc.run(svc.search, KAFKA, group=f"test-{uuid.uuid4().hex[:8]}", stop=stop, start_at="latest", ready=ready, log=lambda *_: None)
        except Exception as e:  # surfaced by the assertion below
            errors.append(e)

    th = threading.Thread(target=project, daemon=True)
    th.start()
    try:
        assert ready.wait(60), "the projector was never assigned the topic"
        es, v = svc.search.es, Views(svc)
        # 1. the agents write a whole corpus straight into Postgres; nothing in that code knows about Elasticsearch
        g = H.Gold(G.generate("saas_support", n_calls=10, n_briefs=3))
        H.ingest_gold(st, g, g.data["documents"])
        for kind in ("discovery", "population"):
            assert plain.run(kind)["status"] == "done"
        t0 = time.time()
        caught_up = lambda mark: (lambda cp: cp.get("epoch") == mark[0] and cp.get("seq", 0) >= mark[1])(es.checkpoint())  # noqa: E731
        mark = cdc.bump_marker(st)
        wait_for(lambda: caught_up(mark) or errors, 90, "the projector to catch up")
        assert not errors, errors
        catch_up = time.time() - t0
        models = svc.search.status()["models"]
        assert all(m["in_sync"] for m in models.values() if "rows" in m), models
        assert models["facts"]["documents"] > 50 and models["oplog"]["documents"] > 50 and models["versions"]["documents"] > 100
        for path, params in (("/ui/entities", {"limit": 500}), ("/ui/facts", {"limit": 500, "state": "all"}), ("/ui/documents", {"limit": 500})):
            a, b = pg.get(path, params=params).json(), es_client.get(path, params=params).json()
            assert a["total"] == b["total"] and {i["id"] for i in a["items"]} == {i["id"] for i in b["items"]}, path
        assert pg.get("/ui/graph").json() == es_client.get("/ui/graph").json()

        # 2. a person edits through the API; the very next read, served from Elasticsearch, already shows it
        ent = es_client.get("/ui/entities", params={"sort": "facts"}).json()["items"][0]
        lags = []
        for i in range(5):
            name = f"Renamed Co {i}"
            t0 = time.time()
            r = es_client.patch(f"/ui/entities/{ent['id']}", json={"name": name, "reviewer": "ana"})
            assert r.status_code == 200 and int(r.headers["x-onto-sync"].split(".")[1]) > 0
            hit = es_client.get("/ui/entities", params={"q": name}).json()
            lags.append(time.time() - t0)
            assert [x["id"] for x in hit["items"]] == [ent["id"]] and hit["items"][0]["review"] == "REVIEWED"
        facts = es_client.get("/ui/facts", params={"entity_id": ent["id"], "limit": 500}).json()
        assert facts["total"] == ent["facts"] and all("Renamed Co 4" in (f["subject"]["name"], (f["object"] or {}).get("name")) for f in facts["items"])
        fid = facts["items"][0]["id"]
        assert es_client.post("/review/tags", json={"kind": "fact", "id": fid, "review": "ACCEPTED", "reviewer": "ana"}).status_code == 200
        assert fid in {f["id"] for f in es_client.get("/ui/facts", params={"review": "ACCEPTED", "limit": 500}).json()["items"]}

        # 3. transaction-time history came out of the stream: every name the entity ever had, each with the period it was believed
        hist = sorted(v.as_of("entities", When(tx_from="2000-01-01"), filters={"logical_id": ent["id"]}, limit=100)["items"], key=lambda h: h["tx_from"])
        names = [h["name"] for h in hist]
        assert names[0] == ent["name"] and names[-1] == "Renamed Co 4" and [n for n in names if n.startswith("Renamed")] == sorted(set(names) - {ent["name"]})
        assert all(a["tx_to"] == b["tx_from"] for a, b in zip(hist, hist[1:])) and hist[-1]["tx_to"] is None and hist[-1]["current"]
        before_rename = v.as_of("entities", When(tx_at=hist[0]["tx_from"]), filters={"logical_id": ent["id"]})["items"]
        assert [h["name"] for h in before_rename] == [ent["name"]]

        # 4. deleting a source removes its passages and source document from the index, and what was derived from it alone
        doc = st.rows(S.documents, limit=1)[0]
        if native:  # the write model's own cascade: evidence and mentions go, facts with no other source are retracted
            r = es_client.delete(f"/documents/{doc['id']}", params={"reviewer": "ana"})
            assert r.status_code == 200 and r.json()["facts_retracted"] > 0, r.text
        else:
            with st.engine.begin() as c:
                c.execute(S.chunks.delete().where(S.chunks.c.doc_id == doc["id"]))
                c.execute(S.documents.delete().where(S.documents.c.id == doc["id"]))
        mark = cdc.bump_marker(st)
        wait_for(lambda: caught_up(mark) or errors, 30, "the delete to arrive")
        assert not errors, errors
        assert es.count("documents", {"ids": {"values": [doc["id"]]}}) == 0 and es.count("chunks", {"term": {"doc_id": doc["id"]}}) == 0
        if native:
            assert es.count("facts", {"term": {"doc_ids": doc["id"]}}) == 0
            for path, params in (("/ui/entities", {"limit": 500}), ("/ui/facts", {"limit": 500, "state": "all"}), ("/ui/documents", {"limit": 500})):
                a, b = pg.get(path, params=params).json(), es_client.get(path, params=params).json()
                assert a["total"] == b["total"] and {i["id"] for i in a["items"]} == {i["id"] for i in b["items"]}, path
            assert pg.get("/ui/graph").json() == es_client.get("/ui/graph").json()
            # a time-travel read is answered by the write model's versions, so both services agree on the past as well
            past = {"tx_at": hist[0]["tx_from"], "limit": 500}
            assert pg.get("/ui/entities", params=past).json()["total"] == es_client.get("/ui/entities", params=past).json()["total"]
            # Reads of the past come from the versions index that this stream filled (search/history.py): the same
            # versions as the table at several moments and for one thing's whole history, with Elasticsearch
            # answering every time.
            R = st.reader
            assert R is not st.temporal and R.stats["fallback"] == 0 and R.stats["elasticsearch"] > 0
            for tx in (hist[0]["tx_from"], hist[len(hist) // 2]["tx_from"], None):
                for kind in ("entities", "assertions", "evidence", "documents"):
                    assert R.snapshot(kind, None, tx) == st.temporal.snapshot(kind, None, tx), (kind, tx)
            assert R.history("entities", ent["id"]) == st.temporal.history("entities", ent["id"])
            assert R.axes() == st.temporal.axes() and R.stats["fallback"] == 0

        # 5. a rebuild while the stream runs ends in sync
        svc.search.reindex(["entities", "facts"])
        assert all(m["in_sync"] for k, m in svc.search.status()["models"].items() if k in ("entities", "facts"))
        print(f"\\ncatch-up after bulk load: {catch_up:.2f}s; write-then-read round trips: {', '.join(f'{x * 1000:.0f} ms' for x in lags)}")
    finally:
        stop.set()
        th.join(20)
        svc.search.es.drop_all()
