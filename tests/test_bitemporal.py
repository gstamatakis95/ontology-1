"""Both time axes: the version log, time-travel reads, timelines, cascade, dedupe and the HTTP surface."""
import time

import pytest
from fastapi.testclient import TestClient

from ontosvc import bitemporal as bt
from ontosvc import store as S
from ontosvc import temporal as T
from ontosvc.api import create_app
from ontosvc.backends.heuristic import HeuristicBackend
from ontosvc.cascade import delete_document
from ontosvc.dedupe import find_duplicates, merge_duplicates
from ontosvc.evals import gold as G
from ontosvc.evals import harness as H
from ontosvc.evals import temporal as E
from ontosvc.service import Service

A, B = "Brightwater Energy", "Juniper Labs"


@pytest.fixture()
def svc():
    s = Service(S.Store("sqlite://"), HeuristicBackend())
    H.seed_gold_ontology(s.store, H.Gold(G.generate("saas_support")))
    return s


def read(svc, ref, day, *lines):
    did = svc.ingest_content({"id": ref, "date": day, "title": ref, "turns": [{"speaker": "Dana Agent", "role": "agent", "text": t} for t in lines]},
                             "transcript_json", ref)
    assert svc.run("population", doc_ids=[did])["status"] == "done"
    return did


def facts(svc, **view):
    with S.view(**view):
        nm = {e["id"]: e["name"] for e in svc.store.rows(S.entities)}
        return sorted((nm[a["subject_id"]], a["property_id"], nm.get(a["object_id"]) or a["value_norm"], a["valid_from"], a["valid_to"])
                      for a in svc.store.rows(S.assertions) if a["status"] in ("committed", "superseded") and a["assertion_status"] == "asserted")


def tx_now(svc):
    time.sleep(0.002)
    return bt.today()


def test_intervals_and_time_helpers():
    assert bt.contains("2026-03-03", "2026-06-09", "2026-06-08") and not bt.contains("2026-03-03", "2026-06-09", "2026-06-09")
    assert bt.contains(None, None, "2026-01-01") and bt.overlaps(None, "2026-02-01", "2026-01-15", None)
    assert not bt.overlaps("2026-01-01", "2026-02-01", "2026-02-01", None)
    assert bt.allen("2026-01-01", "2026-02-01", "2026-02-01", "2026-03-01") == "meets"
    assert bt.allen("2026-01-10", "2026-01-20", "2026-01-01", "2026-02-01") == "during"
    assert bt.norm_time("2026-03-03") == "2026-03-03" and bt.norm_time("2026-03-03T10:00:00Z") == "2026-03-03T10:00:00.000000+00:00"
    assert bt.coalesce([("2026-01-01", "2026-02-01"), ("2026-02-01", None)]) == [("2026-01-01", None)]
    with pytest.raises(ValueError):
        bt.norm_time("next tuesday")


def test_every_write_becomes_a_version_and_nothing_is_destroyed():
    st = S.Store("sqlite://")
    rid = st.add_rule("forbid_type", {"label": "thing"}, "dana")
    st.update(S.rules, S.rules.c.id == rid, active=False)
    st.delete(S.rules, S.rules.c.id == rid)
    h = st.temporal.history("rules", rid)
    assert [v["data"]["active"] for v in h] == [True, False] and all(v["tx_to"] for v in h)
    assert h[0]["tx_to"] == h[1]["tx_from"] and h[1]["changed"] == {"active": {"from": True, "to": False}}
    assert st.get(S.rules, rid) is None and st.temporal.get("rules", rid, h[0]["tx_from"])["data"]["active"] is True
    st.kv_set("k", 1)
    st.kv_set("k", 2)
    assert [v["data"]["value"] for v in st.temporal.history("kv", "k")] == [1, 2]
    assert not any(st.temporal.check([t for t in S.md.sorted_tables if st.versioned(t)]).values())


def test_valid_time_from_wording_and_timeline(svc):
    read(svc, "c1", "2026-03-03", f"{A} is on Launch.", f"{A} has 40 seats.", f"{A} uses Smart Routing.")
    t1 = tx_now(svc)
    read(svc, "c2", "2026-06-09", f"{A} has been on Scale since 12 April 2026.", f"{A} has 80 seats.",
         f"{A} does not use Smart Routing as of 1 May 2026.")
    assert facts(svc) == [(A, "seatCount", "40", "2026-03-03", "2026-06-09"), (A, "seatCount", "80", "2026-06-09", None),
                          (A, "subscribesTo", "Launch", "2026-03-03", "2026-04-12"), (A, "subscribesTo", "Scale", "2026-04-12", None),
                          (A, "uses", "Smart Routing", "2026-03-03", "2026-05-01")]
    # valid axis: what held on a day (as we know it now)
    assert [f[2] for f in facts(svc, valid_at="2026-04-01") if f[1] == "subscribesTo"] == ["Launch"]
    assert [f[2] for f in facts(svc, valid_at="2026-04-20") if f[1] == "subscribesTo"] == ["Scale"]
    assert [f[2] for f in facts(svc, valid_at="2026-05-02") if f[1] == "uses"] == []
    # transaction axis: before the second call was read we still believed Launch was current
    assert [(f[2], f[4]) for f in facts(svc, tx_at=t1) if f[1] == "subscribesTo"] == [("Launch", None)]
    assert [f[2] for f in facts(svc, valid_at="2026-04-20", tx_at=t1) if f[1] == "subscribesTo"] == ["Launch"]
    # a late source about an older value takes its place on the timeline without disturbing the present
    read(svc, "c0", "2026-01-15", f"{A} is on Summit.")
    plan = [f[2:] for f in facts(svc) if f[1] == "subscribesTo"]
    assert plan == [("Launch", "2026-03-03", "2026-04-12"), ("Scale", "2026-04-12", None), ("Summit", "2026-01-15", "2026-03-03")]


def test_writes_are_refused_in_the_past_and_snapshots_are_stable(svc):
    read(svc, "c1", "2026-03-03", f"{A} is on Launch.")
    t1 = tx_now(svc)
    with S.view(tx_at=t1):
        n = svc.store.count(S.assertions)
        with pytest.raises(S.ReadOnlyView):
            svc.store.add_rule("forbid_type", {"label": "x"}, "dana")
    read(svc, "c2", "2026-06-09", f"{A} has 80 seats.")
    with S.view(tx_at=t1):
        assert svc.store.count(S.assertions) == n and svc.store.count(S.documents) == 1
    assert svc.store.count(S.assertions) == n + 1


def test_correction_versus_change_in_the_world(svc):
    st = svc.store
    eid = st.add_entity("Account", "Acme", "human")
    with st.acting("human", "dana", "typo"):
        st.update(S.entities, S.entities.c.id == eid, name="Acme Ltd")  # a correction: it was always Acme Ltd
    with st.acting("human", "dana", "rebrand"):
        st.update(S.entities, S.entities.c.id == eid, _effective="2026-05-01", name="Acme Group")  # the world changed
    open_ = [v for v in st.temporal.history("entities", eid) if v["tx_to"] is None]
    assert sorted((v["data"]["name"], v["valid_from"], v["valid_to"]) for v in open_) == [("Acme Group", "2026-05-01", None), ("Acme Ltd", None, "2026-05-01")]
    with S.view(valid_at="2026-04-01"):
        assert st.get(S.entities, eid)["name"] == "Acme Ltd"
    with S.view(valid_at="2026-06-01"):
        assert st.get(S.entities, eid)["name"] == "Acme Group"
    assert st.get(S.entities, eid)["name"] == "Acme Group"
    assert not any(st.temporal.check([S.entities]).values())
    with pytest.raises(ValueError):
        st.update(S.entities, S.entities.c.id == eid, _effective="2999-01-01", name="Future")


def test_schema_has_both_axes(svc):
    st = svc.store
    t0 = tx_now(svc)
    svc.review.human_ops([{"op": "rename", "target": "Plan", "label": "tier", "effective": "2026-05-01"},
                          {"op": "add_class", "id": "Partner", "label": "partner", "valid_from": "2026-02-01"},
                          {"op": "deprecate", "target": "evaluates", "effective": "2026-09-01"}], "dana", "restructure")
    label = lambda **v: (lambda o: (o.classes["Plan"].label, "Partner" in {c.id for c in o.active_classes()},  # noqa: E731
                                   o.properties["evaluates"].status))(_onto(st, **v))
    assert label() == ("tier", True, "deprecated")
    assert label(valid_at="2026-04-01") == ("plan", True, "accepted")  # before the rename and the retirement took effect
    assert label(valid_at="2026-01-15") == ("plan", False, "accepted")  # before partners existed
    assert label(tx_at=t0) == ("plan", False, "accepted")  # before we recorded any of it
    slices = [(v["data"]["label"], v["valid_from"], v["valid_to"]) for v in st.temporal.history("class", "Plan") if v["tx_to"] is None]
    assert sorted(slices, key=str) == [("plan", None, "2026-05-01"), ("tier", "2026-05-01", None)]
    svc.review.human_ops([{"op": "set_validity", "target": "Region", "valid_to": "2026-03-01"}], "dana", "regions dropped")
    assert _onto(st, valid_at="2026-02-01").classes["Region"].status == "accepted"
    assert _onto(st, valid_at="2026-04-01").classes["Region"].status == "deprecated"


def _onto(st, **v):
    with S.view(**v):
        return st.ontology()


def test_human_interval_is_locked_against_agents(svc):
    from ontosvc.temporal_api import ValidityIn, set_fact_validity

    read(svc, "c1", "2026-03-03", f"{A} is on Launch.")
    fid = svc.store.rows(S.assertions)[0]["id"]
    set_fact_validity(svc, fid, ValidityIn(valid_from="2026-01-01", reviewer="dana"))
    read(svc, "c2", "2026-06-09", f"{A} is on Scale.", f"{A} is on Launch.")
    a = svc.store.get(S.assertions, fid)
    assert (a["valid_from"], a["valid_to"], a["status"], a["locked"]) == ("2026-01-01", None, "committed", True)
    other = [x for x in svc.store.rows(S.assertions) if x["id"] != fid][0]
    assert other["status"] == "pending"  # the agent's newer value waits as a conflict instead of ending a person's fact
    hist = svc.store.temporal.history("assertions", fid)
    assert hist[-1]["author_kind"] in ("human", "agent") and [v["author"] for v in hist if "valid" in v["changed"]] == ["dana"]


def test_source_deletion_cascades_and_history_stays(svc):
    d1 = read(svc, "c1", "2026-03-03", f"{A} is on Launch.", f"{A} has 40 seats.")
    read(svc, "c2", "2026-06-09", f"{A} is on Scale.", f"{A} has 40 seats.", f"{B} is on Summit.")
    d3 = read(svc, "c3", "2026-07-01", f"{B} uses Audit Log.")
    t = tx_now(svc)
    before = facts(svc)
    out = delete_document(svc.store, d1, "dana")
    assert out["facts_retracted"] == 1 and out["facts_kept"] == 1 and out["timelines_rejoined"] == 0
    assert facts(svc) == [(A, "seatCount", "40", "2026-06-09", None), (A, "subscribesTo", "Scale", "2026-06-09", None),
                          (B, "subscribesTo", "Summit", "2026-06-09", None), (B, "uses", "Audit Log", "2026-07-01", None)]
    assert svc.store.count(S.evidence, S.evidence.c.doc_id == d1) == 0 and svc.store.get(S.documents, d1) is None
    assert facts(svc, tx_at=t) == before
    with S.view(tx_at=t):
        assert svc.store.get(S.documents, d1)["body"]  # the text is still readable as of before the deletion
    # deleting the source of the value that ended another one rejoins the timeline
    d2 = [d for d in svc.store.rows(S.documents) if d["source_ref"] == "c2"][0]["id"]
    read(svc, "c4", "2026-02-01", f"{A} is on Launch.")
    assert [f[2:] for f in facts(svc) if f[0] == A and f[1] == "subscribesTo"] == [("Launch", "2026-02-01", "2026-06-09"), ("Scale", "2026-06-09", None)]
    out = delete_document(svc.store, d2, "dana")
    assert out["timelines_rejoined"] == 1
    assert [f[2:] for f in facts(svc) if f[0] == A and f[1] == "subscribesTo"] == [("Launch", "2026-02-01", None)]
    # purge erases the words from the log as well
    out = delete_document(svc.store, d3, "dana", purge=True)
    assert out["purged_versions"] > 0
    assert all("Audit Log" not in str(v["data"]) for k in ("evidence", "mentions") for v in svc.store.temporal.range(k))
    assert not any(svc.store.temporal.check([t_ for t_ in S.md.sorted_tables if svc.store.versioned(t_)]).values())


def test_near_duplicate_facts_merge_with_all_sources(svc):
    read(svc, "c1", "2026-03-03", f"{A} uses Audit Log.", f"{B} uses Audit Log.", f"{A} has 40 seats.")
    read(svc, "c2", "2026-04-03", f"{B} uses Audit Log.", f"{B} has 40 seats.")
    ents = {e["name"]: e["id"] for e in svc.store.active_entities()}
    ev = svc.store.count(S.evidence)
    svc.review.merge_entities(ents[A], ents[B], "dana")
    live = [a for a in svc.store.rows(S.assertions) if a["status"] in ("committed", "superseded")]
    merged = [a for a in svc.store.rows(S.assertions) if a["status"] == "merged"]
    assert len(merged) == 2 and all(m["merged_into"] in {a["id"] for a in live} for m in merged) and not find_duplicates(svc.store)
    uses = [a for a in live if a["property_id"] == "uses"][0]
    assert len(svc.store.evidence_for(uses["id"])) == 3 and uses["features"]["support"] == 3 and uses["valid_from"] == "2026-03-03"
    assert svc.store.count(S.evidence) == ev
    assert merge_duplicates(svc.store)["merged"] == 0  # a second pass changes nothing


def test_time_expressions():
    r = E.resolver_accuracy()
    assert r["accuracy"] >= 0.9, r["errors"]
    assert not T.resolve("The renewal date is 3 March 2027.", "2026-06-09")
    assert T.resolve("renewal on 3 March 2027, on Scale since 2026-04-12", "2026-06-09", exclude=("3 March 2027",)).valid_from == "2026-04-12"


def test_http_time_travel_history_diff_and_export(svc):
    c = TestClient(create_app(svc))
    read(svc, "c1", "2026-03-03", f"{A} is on Launch.", f"{A} has 40 seats.")
    t1 = tx_now(svc)
    read(svc, "c2", "2026-06-09", f"{A} has been on Scale since 12 April 2026.")
    eid = svc.store.active_entities()[0]["id"]
    now = [f for f in c.get("/ui/facts").json()["items"]]
    then = c.get("/ui/facts", params={"tx_at": t1}).json()["items"]
    assert len(then) == 2 and len(now) >= 2 and all(f["valid_to"] is None for f in then)
    april = c.get(f"/entities/{eid}", params={"valid_at": "2026-04-01"}).json()
    assert {a["object"] for a in april["assertions"] if a["object"]} == {"Launch"}
    assert c.post("/rules", params={"tx_at": t1}, json={"kind": "forbid_type", "payload": {"label": "x"}}).status_code == 409
    assert c.get("/ui/facts", params={"valid_at": "not a date"}).status_code == 400
    tl = c.get(f"/temporal/timeline/{eid}").json()
    plan = next(l for l in tl["lanes"] if l["property_id"] == "subscribesTo")
    assert [(b["value"], b["valid_from"], b["valid_to"]) for b in plan["bars"]] == [("Launch", "2026-03-03", "2026-04-12"), ("Scale", "2026-04-12", None)]
    fid = plan["bars"][0]["id"]
    h = c.get(f"/temporal/history/fact/{fid}").json()["versions"]
    assert len(h) == 2 and h[1]["changed"]["valid"]["to"] == ["2026-03-03", "2026-04-12"] and h[1]["reason"]
    d = c.get("/temporal/diff", params={"from_tx": t1}).json()
    assert [v["fact"]["value"] for v in d["added"]] == ["Scale"] and d["changed"][0]["fields"]["valid_to"]["to"] == "2026-04-12"
    d = c.get("/temporal/diff", params={"from_valid": "2026-04-01", "to_valid": "2026-05-01"}).json()
    assert [v["fact"]["value"] for v in d["added"]] == ["Scale"] and [v["fact"]["value"] for v in d["removed"]] == ["Launch"]
    rect = c.get(f"/temporal/plane/{eid}/subscribesTo").json()["rects"]
    assert len(rect) == 3 and sum(1 for r in rect if r["tx_to"] is None) == 2
    assert c.get("/temporal/range", params={"kind": "assertions", "valid_from": "2026-04-01", "valid_to": "2026-04-10", "tx_from": t1}).json()["total"] >= 1
    assert c.get("/temporal/learned", params={"tx_from": t1, "kind": "assertions"}).json()["total"] == 2
    assert c.get("/temporal/check").json()["ok"] and c.get("/temporal/axes").json()["valid"]["min"] == "2026-03-03"
    q = """PREFIX bt: <https://ontosvc.example/bitemporal#> PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
           PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
           SELECT ?o WHERE { ?s a bt:FactVersion ; rdf:object ?o ; rdf:predicate <https://ontosvc.example/ont/subscribesTo> ; bt:validFrom ?f .
             OPTIONAL { ?s bt:validTo ?t } FILTER NOT EXISTS { ?s bt:txTo ?x }
             FILTER(?f <= "2026-04-01"^^xsd:date && (!bound(?t) || ?t > "2026-04-01"^^xsd:date)) }"""
    rows = c.post("/temporal/sparql", json={"query": q, "history": True}).json()["rows"]
    assert len(rows) == 1
    plain = "SELECT ?o WHERE { ?s <https://ontosvc.example/ont/subscribesTo> ?o }"
    assert len(c.post("/temporal/sparql", json={"query": plain}).json()["rows"]) == 1
    assert len(c.post("/temporal/sparql", params={"valid_at": "2026-01-01"}, json={"query": plain}).json()["rows"]) == 0
    ttl = c.get("/temporal/export").text
    assert "bt:txFrom" in ttl and "bt:ElementVersion" in ttl and "bt:validTo" in ttl
    assert c.get("/ontology/export", params={"format": "owl", "tx_at": t1}).status_code == 200
    r = c.post(f"/temporal/facts/{fid}/validity", json={"valid_from": "2026-02-01", "valid_to": "2026-04-12", "reviewer": "dana"})
    assert r.status_code == 200 and svc.store.get(S.assertions, fid)["locked"]
    did = svc.store.rows(S.documents)[0]["id"]
    assert c.delete(f"/documents/{did}").json()["documents"] == [did]
    es = c.get("/temporal/es").json()
    assert es["mapping"]["properties"]["valid"]["type"] == "date_range" and es["example_document"]["tx"]["gte"]


def test_backfill_gives_an_old_database_its_first_versions(tmp_path):
    url = f"sqlite:///{tmp_path}/old.db"
    st = S.Store(url)
    st.apply_ops([{"op": "add_class", "id": "Account", "label": "account"}], "seed", "t", None)
    eid = st.add_entity("Account", "Acme")
    with st.raw_engine.begin() as cx:
        cx.execute(S.versions.delete())
    st2 = S.Store(url)
    assert st2.temporal.get("entities", eid)["data"]["name"] == "Acme" and st2.temporal.get("class", "Account")
    assert not any(st2.temporal.check([S.entities]).values())


def test_temporal_gates_pass_on_the_offline_backend():
    r = E.run_temporal(HeuristicBackend, orders=1, log=lambda s: None)
    assert r["summary"]["hard_gates_passed"], r["summary"]["failed"]
    assert not r["summary"]["failed"], r["summary"]["failed"]


# ---- who reads valid time: the backend or the rules ---------------------------------------------------

def _vt(fact, time_source="backend", status="asserted", date="2026-06-09"):
    from collections import Counter
    from types import SimpleNamespace

    from ontosvc.backends.base import RawFact
    from ontosvc.population import PopParams, Population

    pop = Population.__new__(Population)
    pop.p, pop.stats = PopParams(time_source=time_source), Counter()
    f = RawFact(subject="Juniper Labs", predicate="subscribes to", object="Scale", status=status, **fact)
    vf, vt, info = pop._valid_time(SimpleNamespace(date=date), f, SimpleNamespace(range="Plan"), None)
    return vf, vt, info.get("rule")


def test_a_backend_that_reads_time_is_believed_when_it_gives_one_and_when_it_gives_none():
    quote = "Juniper Labs has been with us since 2021 and is on Scale."
    # the rules date the plan by the date of something else in the sentence
    assert _vt({"quote": quote}) == ("2021-01-01", None, "since")
    # a backend that looked and found no time for this fact: it holds from the day of the source, the rules are not asked
    assert _vt({"quote": quote, "time_read": "none"}) == ("2026-06-09", None, None)
    assert _vt({"quote": quote, "time_read": "none"}, time_source="both") == ("2021-01-01", None, "since")
    # the backend's own reading, from words the rules cannot read
    said = {"quote": "When did Juniper Labs move to Scale?", "valid_from": "2026-04-14", "time_phrase": "On the 14th of April", "time_read": "read"}
    assert _vt(said) == ("2026-04-14", None, "backend")
    assert _vt(said, time_source="rules") == ("2026-06-09", None, None)
    # an end read by the backend is an explicit end (cascade.retime leaves it alone); a denial starts on the stated day
    ended = {"quote": "Juniper Labs came off Scale.", "valid_to": "2026-03-31", "time_phrase": "on 31 March", "time_read": "read"}
    assert _vt(ended) == (None, "2026-03-31", "backend+until")
    assert _vt(ended, status="negated") == ("2026-03-31", None, "backend")
    # a reading that failed the backend's checks: the rules get their turn
    assert _vt({"quote": "Juniper Labs has been on Scale since March.", "time_read": "dropped"}) == ("2026-03-01", None, "since")
