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
    svc.search.asof.wait_ms = 60_000  # reads of a past point wait for its read models, so step 4b is answered from them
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
            # 4b. the past is served from Elasticsearch too: the same answers as from the versions table, with no query
            # on Postgres at all. Before the renames the entity has its first name; before the delete the source is there.
            assert es_client.get("/search/status").json()["time_travel"]["from_elasticsearch"] is True
            first_name, before_delete = {"tx_at": hist[1]["tx_from"][:23] + "000+00:00"}, {"tx_at": hist[-1]["tx_from"]}
            sql: list[str] = []
            listen = lambda conn, cur, stmt, *a: sql.append(stmt)  # noqa: E731
            for pt in (first_name, before_delete, {"valid_at": "2026-01-01"}, {"valid_at": "2026-01-01", "tx_at": hist[-1]["tx_from"]}):
                for path, params in (("/ui/entities", {"limit": 500}), ("/ui/facts", {"limit": 500, "state": "all"}), ("/ui/documents", {"limit": 500})):
                    a = pg.get(path, params={**params, **pt}).json()
                    sa.event.listen(st.raw_engine, "before_cursor_execute", listen)
                    try:
                        b = es_client.get(path, params={**params, **pt}).json()
                    finally:
                        sa.event.remove(st.raw_engine, "before_cursor_execute", listen)
                    assert a["total"] == b["total"] and {i["id"]: i.get("name") for i in a["items"]} == {i["id"]: i.get("name") for i in b["items"]}, (path, pt)
                assert pg.get("/ui/graph", params=pt).json() == es_client.get("/ui/graph", params=pt).json()
            assert sql == [], sql[:3]
            assert svc.search.asof.built == 4
            then = {e["id"]: e["name"] for e in es_client.get("/ui/entities", params={**first_name, "limit": 500}).json()["items"]}
            assert then[ent["id"]] == ent["name"]
            assert doc["id"] in {d["id"] for d in es_client.get("/ui/documents", params={**before_delete, "limit": 500}).json()["items"]}
            assert doc["body"].split("\n")[0] in str(es_client.get(f"/ui/documents/{doc['id']}", params=before_delete).json())  # its text: the blobs index
            T, E = st.temporal, svc.search.history
            assert sorted(T.snapshot("assertions", None, hist[-1]["tx_from"]), key=lambda v: v["vid"]) == sorted(E.snapshot("assertions", None, hist[-1]["tx_from"]), key=lambda v: v["vid"])
            assert T.history("entities", ent["id"]) == E.history("entities", ent["id"])

            # 4c. a version whose content Postgres keeps out of line (large) is closed: the stream's record of that update
            # carries no content, and the index must keep what it had
            big = [f"alias {uuid.uuid4().hex}{uuid.uuid4().hex}" for _ in range(120)]
            assert es_client.patch(f"/ui/entities/{ent['id']}", json={"aliases": big, "reviewer": "ana"}).status_code == 200
            assert es_client.patch(f"/ui/entities/{ent['id']}", json={"name": "Renamed Co 5", "reviewer": "ana"}).status_code == 200
            mark = cdc.bump_marker(st)
            wait_for(lambda: caught_up(mark) or errors, 30, "the large version to be closed")
            assert not errors, errors
            wide = [v for v in E.history("entities", ent["id"]) if len(v["data"].get("aliases") or []) == 120]
            assert wide and any(v["tx_to"] for v in wide) and T.history("entities", ent["id"]) == E.history("entities", ent["id"])

            # 4d. a purge erases the source text: it leaves the blobs index, and no read model of a past point survives it
            doc2 = st.rows(S.documents, limit=1)[0]
            sha = st.temporal.get("documents", doc2["id"])["data"]["body_sha"]
            assert es.count("blobs", {"ids": {"values": [sha]}}) == 1 and svc.search.asof.status()["sets"] > 0
            assert es_client.delete(f"/documents/{doc2['id']}", params={"reviewer": "ana", "purge": "true"}).status_code == 200
            mark = cdc.bump_marker(st)
            wait_for(lambda: caught_up(mark) or errors, 30, "the purge to arrive")
            assert not errors, errors
            assert es.count("blobs", {"ids": {"values": [sha]}}) == 0 and svc.search.asof.status()["sets"] == 0

        # 4e. a file dropped on the workbench: stored and extracted in Postgres by the upload worker, which knows nothing
        # about Elasticsearch either; the source, its facts and the upload's own record arrive with the stream
        from test_uploads import note_pdf

        r = es_client.post("/ui/uploads", params={"name": "northwind-review.pdf"}, content=note_pdf(), headers={"x-ontosvc-actor": "ana"})
        assert r.status_code == 202, r.text
        assert es_client.app.state.uploads.wait(120)
        up = es_client.get(f"/ui/uploads/{r.json()['id']}").json()
        assert up["status"] == "done" and up["facts"] >= 5, up
        mark = cdc.bump_marker(st)
        wait_for(lambda: caught_up(mark) or errors, 30, "the dropped file to arrive")
        assert not errors, errors
        hit = es_client.get("/ui/documents", params={"q": "Northwind Robotics"}).json()["items"]
        assert [d["id"] for d in hit] == [up["doc_id"]] and hit[0]["facts"] == up["facts"] and hit[0]["source_ref"] == "upload:northwind-review.pdf"
        assert es.count("facts", {"term": {"doc_ids": up["doc_id"]}}) == up["facts"]
        if native:  # the upload's own steps are on the transaction axis, and Elasticsearch has them too
            steps = svc.search.history.history("runs", r.json()["id"])
            assert len(steps) >= 3 and steps == st.temporal.history("runs", r.json()["id"]) and steps[0]["author"] == "ana"
        for path, params in (("/ui/entities", {"limit": 500}), ("/ui/facts", {"limit": 500, "state": "all"}), ("/ui/documents", {"limit": 500})):
            a, b = pg.get(path, params=params).json(), es_client.get(path, params=params).json()
            assert a["total"] == b["total"] and {i["id"] for i in a["items"]} == {i["id"] for i in b["items"]}, path

        # 5. a rebuild while the stream runs ends in sync
        svc.search.reindex(["entities", "facts"])
        assert all(m["in_sync"] for k, m in svc.search.status()["models"].items() if k in ("entities", "facts"))
        print(f"\\ncatch-up after bulk load: {catch_up:.2f}s; write-then-read round trips: {', '.join(f'{x * 1000:.0f} ms' for x in lags)}")
    finally:
        stop.set()
        th.join(20)
        svc.search.es.drop_all()
