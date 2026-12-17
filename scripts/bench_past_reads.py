"""Latency of reads at a past point: from the versions table in Postgres, and from Elasticsearch.

    docker compose up -d db es
    python scripts/bench_past_reads.py --facts 20000 --pg postgresql+psycopg://onto:onto@localhost:5432/onto --es http://localhost:9200

Fills the database `ontobench` like bench_reads.py, notes the time, then changes 2% of the facts and renames some
entities so that the past differs from the present. The same requests are then timed at that earlier transaction
time on both paths: the first request at the point, the build of the point's read models in Elasticsearch (in the
background), the same requests while that build has not finished, and after it.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import sys
import time

import sqlalchemy as sa
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bench_reads import fill  # noqa: E402

from ontosvc import store as S  # noqa: E402
from ontosvc.api import create_app  # noqa: E402
from ontosvc.backends.heuristic import HeuristicBackend  # noqa: E402
from ontosvc.config import Settings  # noqa: E402
from ontosvc.service import Service  # noqa: E402
from ontosvc.store import Store  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--facts", type=int, default=20_000)
    ap.add_argument("--pg", required=True)
    ap.add_argument("--es", required=True)
    ap.add_argument("--repeat", type=int, default=5)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    admin = sa.create_engine(a.pg, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(sa.text("DROP DATABASE IF EXISTS ontobench"))
        c.execute(sa.text("CREATE DATABASE ontobench"))
    url = str(sa.engine.make_url(a.pg).set(database="ontobench").render_as_string(hide_password=False))
    os.environ["ONTOSVC_ES_PREFIX"] = "benchpast"
    st, rng = Store(url), random.Random(7)
    fill(st, a.facts, rng)
    time.sleep(0.01)
    then = S.bt.today()
    time.sleep(0.01)
    ids = [f"ass_{i:08d}" for i in rng.sample(range(a.facts), max(1, a.facts // 50))]
    for i in range(0, len(ids), 500):
        st.update(S.assertions, S.assertions.c.id.in_(ids[i:i + 500]), confidence=0.11)
    for e in st.rows(S.entities, limit=50):
        st.update(S.entities, S.entities.c.id == e["id"], name=e["name"] + " (renamed)")
    pg = TestClient(create_app(Service(st, HeuristicBackend(), Settings(database_url=url))))
    es_svc = Service(st, HeuristicBackend(), Settings(database_url=url, es_url=a.es))
    es_svc.search.es.drop_all()
    t = time.time()
    counts = es_svc.search.ensure()
    index_s = time.time() - t
    es = TestClient(create_app(es_svc))
    pt = {"tx_at": then}
    es_svc.search.asof.enabled = False  # first: what a read costs while the point's read models are not built yet
    first = {}
    for label, client in (("postgres", pg), ("elasticsearch", es)):
        t = time.time()
        r = client.get("/ui/entities", params={**pt, "sort": "facts", "limit": 1})
        assert r.status_code == 200, r.text[:300]
        first[label] = round((time.time() - t) * 1000)
        hub = r.json()["items"][0]
    print(f"first read of the point: postgres {first['postgres']} ms, elasticsearch {first['elasticsearch']} ms")
    cases = [("entities, first page", "/ui/entities", {}), ("entities, by fact count", "/ui/entities", {"sort": "facts"}),
             ("entities, name contains", "/ui/entities", {"q": "juniper"}), ("facts, newest", "/ui/facts", {}),
             ("facts, text and status filter", "/ui/facts", {"q": "summit", "review": "UNREVIEWED"}), ("facts of one entity", "/ui/facts", {"entity_id": hub["id"]}),
             ("facts, low confidence", "/ui/facts", {"max_conf": 0.5, "sort": "confidence"}), ("entity page", f"/ui/entities/{hub['id']}", {}),
             ("graph, top 150", "/ui/instances/graph", {}), ("graph around one entity", "/ui/instances/graph", {"focus": hub["id"], "depth": 2}),
             ("ontology map with counts", "/ui/graph", {}), ("quality page", "/ui/team/quality", {})]

    def run(client: TestClient, n: int) -> dict[str, tuple[float, object]]:
        out = {}
        for name, path, params in cases:
            ts = []
            for _ in range(n):
                t = time.time()
                r = client.get(path, params={**params, **pt})
                assert r.status_code == 200, (name, r.text[:300])
                ts.append((time.time() - t) * 1000)
            out[name] = (round(statistics.median(ts), 1), r.json().get("total") if isinstance(r.json(), dict) else None)
        return out

    from_pg, during = run(pg, max(1, a.repeat // 2)), run(es, max(1, a.repeat // 2))
    es_svc.search.asof.enabled = True
    es.get("/ui/entities", params=pt)  # starts the build
    es_svc.search.asof.wait(3600)
    after = run(es, a.repeat)
    rows = []
    for name, _, _ in cases:
        if isinstance(from_pg[name][1], int):  # list totals are exact on every path (graph totals are estimates above 3,000 nodes)
            assert from_pg[name][1] == during[name][1] == after[name][1], (name, from_pg[name], during[name], after[name])
        rows.append({"request": name, "postgres": from_pg[name][0], "elasticsearch_while_building": during[name][0], "elasticsearch": after[name][0],
                     "speedup": round(from_pg[name][0] / max(after[name][0], 0.1), 1)})
        print(f"{name:<34} postgres {from_pg[name][0]:>8.1f} ms   es while building {during[name][0]:>8.1f} ms   es {after[name][0]:>7.1f} ms   x{rows[-1]['speedup']}")
    build = es_svc.search.asof.builds[-1]
    out = {"facts": a.facts, "point": pt, "versions_indexed": counts.get("versions"), "index_seconds": round(index_s, 1), "first_read_ms": first,
           "point_build": {"documents": build["documents"], "took_ms": build["took_ms"]}, "requests": rows}
    print(json.dumps({k: v for k, v in out.items() if k != "requests"}, indent=1))
    if a.out:
        with open(a.out, "w") as f:
            json.dump(out, f, indent=1)
    es_svc.search.es.drop_all()


if __name__ == "__main__":
    main()
