"""The film behind the timeline screen: every belief about a slice of the graph, and the steps of the knowledge axis."""
import time

import pytest
from fastapi.testclient import TestClient

from ontosvc import bitemporal as bt
from ontosvc import store as S
from ontosvc.api import create_app
from ontosvc.backends.heuristic import HeuristicBackend
from ontosvc.evals import gold as G
from ontosvc.evals import harness as H
from ontosvc.service import Service
from ontosvc.temporal_api import ValidityIn, set_fact_validity
from ontosvc.timeline_api import film, seed_story

A, B = "Brightwater Energy", "Juniper Labs"
IN_WORLD = ("committed", "superseded", "pending")


@pytest.fixture()
def svc():
    s = Service(S.Store("sqlite://"), HeuristicBackend())
    H.seed_gold_ontology(s.store, H.Gold(G.generate("saas_support")))
    return s


def read(svc, ref, day, *lines):
    did = svc.ingest_content({"id": ref, "date": day, "title": ref, "turns": [{"speaker": "Dana Agent", "role": "agent", "text": t} for t in lines]},
                             "transcript_json", ref)
    assert svc.run("population", doc_ids=[did])["status"] == "done"
    time.sleep(0.003)
    return did


def story(svc):
    read(svc, "c1", "2026-03-03", f"{A} is on Launch.", f"{A} has 40 seats.", f"{A} uses Smart Routing.")
    read(svc, "c2", "2026-06-09", f"{A} has been on Scale since 12 April 2026.", f"{A} has 80 seats.", f"{A} does not use Smart Routing as of 1 May 2026.")
    read(svc, "c3", "2026-05-20", f"{B} is on Scale.", f"{B} uses Audit Log.")


def frame(f, valid_at, tx_at):
    """The rule the screen applies, written again here: the asserted facts that hold at a point, as (subject, property, object or value)."""
    name = {n["id"]: n["name"] for n in f["nodes"]}
    out = []
    for x in f["facts"]:
        vs = [v for v in x["versions"] if (v["tt"] is None if tx_at is None else v["tf"] <= tx_at and (v["tt"] is None or v["tt"] > tx_at))]
        if x["stance"] == "asserted" and any(v["state"] in IN_WORLD and bt.contains(v["vf"], v["vt"], valid_at) for v in vs):
            out.append((name[x["s"]], x["p"], name[x["o"]] if x["o"] else x["value"]))
    return sorted(out)


def served(svc, valid_at, tx_at):
    with S.view(valid_at=valid_at, tx_at=tx_at):
        nm = {e["id"]: e["name"] for e in svc.store.rows(S.entities)}
        return sorted((nm[a["subject_id"]], a["property_id"], nm.get(a["object_id"]) or a["value_norm"]) for a in svc.store.rows(S.assertions)
                      if a["status"] in ("committed", "pending") and a["assertion_status"] == "asserted")


def test_the_film_reproduces_every_time_travel_read(svc):
    story(svc)
    f = film(svc)
    assert {n["name"] for n in f["nodes"]} >= {A, B, "Launch", "Scale", "Smart Routing", "Audit Log"}
    assert f["valid"] == {"min": "2026-03-03", "max": "2026-06-09"} and not f["truncated"] and not f["log_cut"]
    points = 0
    for s in f["steps"] + [{"at": None}]:
        for day in ("2026-02-01", "2026-03-10", "2026-04-20", "2026-05-02", "2026-05-25", "2026-06-10", "2026-12-01"):
            assert frame(f, day, s["at"]) == served(svc, day, s["at"]), (day, s)
            points += 1
    assert points >= 28
    # what the screen draws on 20 April changes with what we knew: Launch before the second call was read, Scale after
    assert (A, "subscribesTo", "Launch") in frame(f, "2026-04-20", f["steps"][0]["at"]) and (A, "subscribesTo", "Scale") in frame(f, "2026-04-20", None)


def test_steps_say_what_each_source_changed_and_who_stepped_in(svc):
    story(svc)
    f = film(svc)
    steps = f["steps"]
    assert [s["label"] for s in steps] == ["Read c1", "Read c2", "Read c3"] and all(s["kind"] == "source" for s in steps)
    assert [s["at"] for s in steps] == sorted(s["at"] for s in steps)
    assert steps[0]["tally"] == {"learned": 3} and steps[0]["sources"][0]["date"] == "2026-03-03"
    assert steps[1]["tally"]["learned"] == 2 and steps[1]["tally"]["denied"] == 1 and steps[1]["tally"]["ended"] == 3
    assert {p["reason"] for p in f["pairs"]} == {"denial"} and len(f["pairs"]) == 1
    # a person moves a date: one more step, under their name, with their reason
    fact = next(x for x in f["facts"] if x["p"] == "subscribesTo" and x["versions"][-1]["vf"] == "2026-04-12")
    time.sleep(0.003)
    set_fact_validity(svc, fact["id"], ValidityIn(valid_from="2026-04-01", reviewer="Maria Keller", reason="checked against the order form"))
    g = film(svc)
    last = g["steps"][-1]
    assert len(g["steps"]) == 4 and last["kind"] == "person" and last["by"] == "Maria Keller" and last["label"].startswith("Maria Keller corrected")
    assert last["tally"].get("redated", 0) >= 1 and "checked against the order form" in last["why"]
    moved = next(x for x in g["facts"] if x["id"] == fact["id"])["versions"]
    assert moved[-1]["vf"] == "2026-04-01" and moved[-1]["who"] == "human" and moved[-1]["locked"] and moved[-2]["tt"] == moved[-1]["tf"]
    assert (A, "subscribesTo", "Scale") in frame(g, "2026-04-05", None) and (A, "subscribesTo", "Scale") not in frame(g, "2026-04-05", g["steps"][2]["at"])


def test_focus_follows_one_entity_and_the_route_ignores_the_viewed_point(svc):
    story(svc)
    ent = {e["name"]: e["id"] for e in svc.store.rows(S.entities)}
    c = TestClient(create_app(svc))
    whole = c.get("/temporal/film").json()
    one = c.get("/temporal/film", params={"focus": ent[B]}).json()
    assert one["focus"] == {"id": ent[B], "name": B} and {n["name"] for n in one["nodes"]} == {B, "Scale", "Audit Log"}
    assert [s["label"] for s in one["steps"]] == ["Read c3"] and len(one["facts"]) < len(whole["facts"])
    assert next(n for n in one["nodes"] if n["focus"])["id"] == ent[B]
    past = c.get("/temporal/film", params={"valid_at": "2026-03-10", "tx_at": whole["steps"][0]["at"]}).json()
    assert len(past["facts"]) == len(whole["facts"]) and len(past["steps"]) == len(whole["steps"])  # always the whole record
    assert c.get("/temporal/film", params={"focus": "ent_nope"}).status_code == 404
    small = c.get("/temporal/film", params={"limit": 2}).json()
    assert len(small["nodes"]) == 2 and small["truncated"] and all(x["s"] in {n["id"] for n in small["nodes"]} for x in small["facts"])


def test_the_demo_corrections_are_made_by_people(svc):
    story(svc)
    done = seed_story(svc)
    assert set(done) == {"disputed", "redated", "rejected"}
    f = film(svc)
    people = [s for s in f["steps"] if s["kind"] == "person"]
    assert {s["by"] for s in people} == {"Maria Keller", "Tomás Ortiz"}
    assert sum(s["tally"].get("withdrawn", 0) for s in people) == 1 and sum(s["tally"].get("redated", 0) for s in people) >= 1
    # the late source disagrees about the seat count on one day: both statements are in the film, one of them held back
    pair = [x for x in f["facts"] if x["p"] == "seatCount" and x["s"] == next(y for y in f["facts"] if y["id"] == done["disputed"])["s"]
            and x["versions"][-1]["vf"] == next(y for y in f["facts"] if y["id"] == done["disputed"])["versions"][-1]["vf"]]
    assert len(pair) == 2 and sorted(x["versions"][-1]["state"] for x in pair) == ["committed", "pending"] and all(x["one"] for x in pair)
    gone = next(x for x in f["facts"] if x["id"] == done["rejected"])
    assert gone["versions"][-1]["state"] == "rejected" and not any(k[:2] == (A, "uses") or k[:2] == (B, "uses") for k in frame(f, "2026-12-01", None) if k[2] == next(n["name"] for n in f["nodes"] if n["id"] == gone["o"]) and k[0] == next(n["name"] for n in f["nodes"] if n["id"] == gone["s"]))
