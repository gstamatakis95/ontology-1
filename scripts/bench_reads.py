"""Read latency of the workbench lists from the database and from Elasticsearch, on a synthetic knowledge base.

    docker compose up -d db es
    python scripts/bench_reads.py --facts 200000 --pg postgresql+psycopg://onto:onto@localhost:5432/onto --es http://localhost:9200

Creates the database `ontobench` next to the one named (dropping it first) and its own index prefix, fills them
with entities, facts and evidence that have the shape of real output, and times the same requests on both paths.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import time

import sqlalchemy as sa
from fastapi.testclient import TestClient

from ontosvc import store as S
from ontosvc.api import create_app
from ontosvc.backends.heuristic import HeuristicBackend
from ontosvc.config import Settings
from ontosvc.service import Service
from ontosvc.store import Store, now
from ontosvc.text import norm_name

WORDS = ("north south apex summit river stone harbor cedar falcon atlas nova orbit delta echo lumen quartz ember vertex "
         "pioneer meridian cobalt juniper saffron ironclad brightwater vantage oakhaven lattice").split()


def fill(st: Store, n_facts: int, rng: random.Random) -> None:
    ops = [{"op": "add_class", "id": f"cls_{i}", "label": lab} for i, lab in enumerate(("account", "contact", "plan", "ticket", "feature", "region"))]
    props = [("subscribes to", 0, 2), ("works at", 1, 0), ("raised", 0, 3), ("requested", 0, 4), ("operates in", 0, 5), ("reports to", 1, 1)]
    ops += [{"op": "add_property", "id": f"prp_{i}", "label": lab, "kind": "object", "domain": f"cls_{d}", "range": f"cls_{r}"} for i, (lab, d, r) in enumerate(props)]
    ops += [{"op": "add_property", "id": "prp_seats", "label": "seat count", "kind": "data", "domain": "cls_0", "range": "integer"}]
    applied, failed, _ = st.apply_ops(ops, "human", "bench", None)
    assert not failed, failed
    n_ent = max(60, n_facts // 10)
    ents: dict[int, list[str]] = {i: [] for i in range(6)}
    rows = []
    for i in range(n_ent):
        c = rng.choices(range(6), weights=(30, 40, 1, 25, 3, 1))[0]
        name = f"{rng.choice(WORDS).title()} {rng.choice(WORDS).title()} {i}"
        rows.append({"id": f"ent_{i:07d}", "class_id": f"cls_{c}", "name": name, "norm": norm_name(name), "aliases": [], "status": "active", "origin": "agent",
                     "locked": False, "ontology_version": "0.1.0"})
        ents[c].append(rows[-1]["id"])
    for i in range(0, len(rows), 5000):
        st.insert_many(S.entities, rows[i:i + 5000])
    docs = [{"id": f"doc_{i:05d}", "source_type": "transcript", "source_ref": f"bench/{i}", "title": f"Call {i}", "revision": 1,
             "body": " ".join(rng.choice(WORDS) for _ in range(300)), "meta": {"date": f"2026-{1 + i % 12:02d}-{1 + i % 28:02d}"}, "status": "extracted"}
            for i in range(max(20, n_facts // 200))]
    st.insert_many(S.documents, docs)
    facts, evid, tags = [], [], []
    for i in range(n_facts):
        if rng.random() < 0.15:
            pid, s, o, val = "prp_seats", rng.choice(ents[0]), None, str(rng.randint(5, 900))
        else:
            k = rng.randrange(6)
            _, d, r = props[k]
            pid, s, o, val = f"prp_{k}", rng.choice(ents[d]), rng.choice(ents[r]), None
        fid = f"ass_{i:08d}"
        facts.append({"id": fid, "subject_id": s, "property_id": pid, "object_id": o, "value": val, "value_norm": val, "assertion_status": "asserted",
                      "confidence": round(rng.uniform(0.4, 0.99), 3), "status": "committed" if rng.random() < 0.95 else "pending", "origin": "agent",
                      "locked": False, "features": {"flagged": rng.random() < 0.05}, "ontology_version": "0.1.0", "valid_from": f"2026-{1 + i % 12:02d}-01"})
        evid.append({"id": f"evi_{i:08d}", "target_kind": "assertion", "target_id": fid, "doc_id": rng.choice(docs)["id"], "revision": 1, "start": i % 900,
                     "end": i % 900 + 60, "quote": " ".join(rng.choice(WORDS) for _ in range(9))})
        if rng.random() < 0.1:
            tags.append({"target_id": fid, "target_kind": "fact", "tag": rng.choice(("ACCEPTED", "ACCEPTED", "REJECTED", "REVIEWED")), "by": "bench", "at": now()})
    with st.engine.begin() as c:
        for i in range(0, len(facts), 5000):
            st.insert_many(S.assertions, facts[i:i + 5000])
            st.insert_many(S.evidence, evid[i:i + 5000])
        for i in range(0, len(tags), 5000):
            c.execute(S.review_tags.insert(), tags[i:i + 5000])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--facts", type=int, default=100_000)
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
    os.environ["ONTOSVC_ES_PREFIX"] = "bench"
    st = Store(url)
    pg_svc = Service(st, HeuristicBackend(), Settings(database_url=url))
    pg = TestClient(create_app(pg_svc))
    t = time.time()
    fill(st, a.facts, random.Random(7))
    load_s = time.time() - t
    es_svc = Service(st, HeuristicBackend(), Settings(database_url=url, es_url=a.es))
    es_svc.search.es.drop_all()
    t = time.time()
    counts = es_svc.search.ensure()
    index_s = time.time() - t
    es = TestClient(create_app(es_svc))
    hub = es.get("/ui/entities", params={"sort": "facts", "limit": 1}).json()["items"][0]
    cases = [("entities, first page", "/ui/entities", {}), ("entities, by fact count", "/ui/entities", {"sort": "facts"}),
             ("entities, name contains", "/ui/entities", {"q": "juniper"}), ("facts, newest", "/ui/facts", {}),
             ("facts, text and status filter", "/ui/facts", {"q": "summit", "review": "UNREVIEWED"}), ("facts of one entity", "/ui/facts", {"entity_id": hub["id"]}),
             ("facts, low confidence", "/ui/facts", {"max_conf": 0.5, "sort": "confidence"}), ("entity page", f"/ui/entities/{hub['id']}", {}),
             ("graph, top 150", "/ui/instances/graph", {}), ("graph around one entity", "/ui/instances/graph", {"focus": hub["id"], "depth": 2}),
             ("ontology map with counts", "/ui/graph", {}), ("quality page", "/ui/team/quality", {}), ("search box", "/ui/search", {"q": "atlas"})]
    rows = []
    for name, path, params in cases:
        res = {}
        for label, client in (("postgres", pg), ("elasticsearch", es)):
            ts = []
            for _ in range(a.repeat if label == "elasticsearch" else max(1, a.repeat // 2)):
                t = time.time()
                r = client.get(path, params=params)
                assert r.status_code == 200, (label, path, r.text[:300])
                ts.append((time.time() - t) * 1000)
            res[label] = round(statistics.median(ts), 1)
        rows.append({"request": name, **res, "speedup": round(res["postgres"] / max(res["elasticsearch"], 0.1), 1)})
        print(f"{name:<34} postgres {res['postgres']:>9.1f} ms   elasticsearch {res['elasticsearch']:>7.1f} ms   x{rows[-1]['speedup']}")
    hy = []
    for q in ("juniper summit", "atlas harbor seat count", "falcon"):
        t = time.time()
        es.get("/search", params={"q": q})
        hy.append((time.time() - t) * 1000)
    out = {"facts": a.facts, "entities": counts.get("entities"), "load_seconds": round(load_s, 1), "index_seconds": round(index_s, 1),
           "documents_indexed": counts, "docs_per_second": round(sum(counts.values()) / index_s), "hybrid_search_ms": round(statistics.median(hy), 1), "requests": rows}
    print(json.dumps({k: v for k, v in out.items() if k != "requests"}, indent=1))
    if a.out:
        with open(a.out, "w") as f:
            json.dump(out, f, indent=1)
    es_svc.search.es.drop_all()


if __name__ == "__main__":
    main()
