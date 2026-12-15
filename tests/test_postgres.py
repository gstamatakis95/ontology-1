"""The same loop on PostgreSQL. Runs only when ONTOSVC_TEST_PG_URL is set, for example
postgresql+psycopg://onto:onto@localhost/ontotest (the database is wiped by the test)."""
import os

import pytest
import sqlalchemy as sa

from ontosvc import store as S
from ontosvc.backends.heuristic import HeuristicBackend
from ontosvc.evals import gold as G
from ontosvc.evals import harness as H
from ontosvc.discovery import Discovery
from ontosvc.population import Population
from ontosvc.review import Review
from ontosvc.validate import validate_all

URL = os.environ.get("ONTOSVC_TEST_PG_URL")


@pytest.mark.skipif(not URL, reason="set ONTOSVC_TEST_PG_URL to run")
def test_pipeline_on_postgres():
    eng = sa.create_engine(URL)
    S.md.drop_all(eng)
    st = S.Store(URL)
    gold = H.Gold(G.generate("saas_support", n_calls=12, n_briefs=4))
    located = H.ingest_gold(st, gold, gold.docs("train"))
    ids = [v["doc_id"] for v in located.values()]
    be = HeuristicBackend()
    r = Discovery(st, be).run(ids)
    assert r["changeset_id"]
    Review(st, be).decide_changeset(r["changeset_id"], [], "test", accept_rest=True)
    stats = Population(st, be).run(ids)
    assert stats["committed"] > 20
    assert validate_all(st)["total"] == 0
    assert st.ontology().version_str == "0.1.0"
