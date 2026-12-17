"""Active learning for review (active.py): the learner, the review order, what a verdict changes in the running
service, the Learning screen's numbers, and the offline benchmark."""
import pytest
from fastapi.testclient import TestClient

from ontosvc import active as A
from ontosvc import store as S
from ontosvc.api import create_app
from ontosvc.backends.heuristic import HeuristicBackend
from ontosvc.config import Settings
from ontosvc.service import Service
from ontosvc.store import Store

from test_api import CALLS


def fact(i, prop="p1", pred="has", conf=0.85, **kw):
    return {"id": f"f{i:03d}", "features": {"backend_conf": conf, "predicate": pred, "support": 1, "verify_conf": 0.0}, "property_id": prop,
            "assertion_status": "asserted", "class_id": "c1", "clash": False, "impact": 0.5, "risk": 0.0, **kw}


def test_before_any_verdict_the_learner_repeats_the_out_of_the_box_confidence():
    rows = [fact(i, conf=c) for i, c in enumerate((0.55, 0.7, 0.85, 0.95))]
    model = A.Learner.fit([], rows)
    p, _, var = model.predict(rows)
    assert [round(float(x), 4) for x in p] == [round(A.prior_of(r["features"]), 4) for r in rows]
    assert all(v > 0 for v in var)  # and it knows that it knows nothing yet
    order = A.acquisition(model, rows, A.Weights(spot_every=0))
    assert [o["id"] for o in order][0] == "f000" and [o["score"] for o in order] == sorted((o["score"] for o in order), reverse=True)


def test_rejections_of_one_wording_lower_that_wording_and_leave_the_rest():
    bad = [fact(i, "p_excl", "exclud") for i in range(10)]
    good = [fact(100 + i, "p_carry", "carri") for i in range(10)]
    rows = bad + good
    before = A.Learner.fit([], rows).predict(rows)[0]
    model = A.Learner.fit([(r, False) for r in bad[:3]], rows)
    after = model.predict(rows)[0]
    assert all(after[i] < 0.5 < before[i] for i in range(3, 10))  # the seven unchecked ones of the same wording
    assert all(abs(after[i] - before[i]) < 0.08 for i in range(10, 20))  # another property barely moves
    top = A.acquisition(model, bad[3:] + good, A.Weights(spot_every=0))
    assert all(o["id"] < "f010" for o in top[:7]) and top[0]["parts"]["wrong"] > 0.5
    w, sd = model.weight("pred:p_excl|exclud")
    assert w < -0.5 and sd < A.Learner.fit([], rows).weight("pred:p_excl|exclud")[1]


def test_suspects_found_by_the_queue_do_not_drag_the_baseline_down():
    rows = [fact(i, f"p{i % 20}", f"w{i % 20}") for i in range(200)]
    wrong = [(r, False) for r in rows[:12]]  # twelve rejections, all of them picked because they looked suspicious
    naive = A.Learner.fit(wrong, rows, spot={r["id"] for r, _ in wrong})  # as if they were a fair sample of everything
    aware = A.Learner.fit(wrong, rows, spot=set())
    untouched = [r for r in rows if int(r["id"][1:]) % 20 >= 12]
    p_naive, p_aware = naive.predict(untouched)[0].mean(), aware.predict(untouched)[0].mean()
    assert p_aware > p_naive + 0.15 and p_aware > 0.6  # some doubt spreads, far less than if the suspects were a fair sample


def test_spot_checks_take_every_fifth_place_and_form_a_fair_sample():
    rows = [fact(i, conf=0.5 + i / 100) for i in range(30)]
    order = A.acquisition(A.Learner.fit([], rows), rows, A.Weights(spot_every=5), greedy=20)
    spots = [k for k, o in enumerate(order[:20]) if o["spot"]]
    assert spots == [4, 9, 14, 19]
    lot = A.lottery(r["id"] for r in rows)
    assert [order[k]["id"] for k in spots] == [i for i in lot if i not in {o["id"] for k, o in enumerate(order[:20]) if k not in spots}][:4] or \
        {order[k]["id"] for k in spots} <= set(lot[:24])
    assert A.spot_sample([r["id"] for r in rows], set(lot[:3]) | {lot[7]}) == set(lot[:3])  # the front of the lottery, no gaps


def test_examples_for_the_extractor_are_spread_over_properties():
    payloads = [{"property": "a", "quote": f"a{i}"} for i in range(10)] + [{"property": "b", "quote": "b0"}, {"property": "c", "quote": "c0"}]
    picked = A.pick_examples(payloads, 6)
    assert {p["property"] for p in picked} == {"a", "b", "c"} and len(picked) == 6
    assert picked[0]["quote"] == "a9"  # newest of the most-corrected property first


def test_metrics():
    assert A.brier([1.0, 0.0], [True, False]) == 0 and A.brier([0.5], [True]) == 0.25
    assert A.auroc([0.9, 0.8, 0.2], [True, True, False]) == 1.0 and A.auroc([0.5, 0.5], [True, False]) == 0.5
    assert A.ece([0.8] * 10, [True] * 8 + [False] * 2) == 0


@pytest.fixture()
def c():
    svc = Service(Store(), HeuristicBackend(), Settings(database_url="sqlite://"))
    c = TestClient(create_app(svc))
    for ref, text in CALLS:
        text = text.replace(". ", ".\n").replace("Agent:", "\nAgent:")
        assert c.post("/documents", json={"format": "transcript_text", "content": text, "ref": ref, "meta": {"date": "2026-05-01"}}).status_code == 201
    assert c.post("/runs/discovery", json={"wait": True}).json()["status"] == "done"
    assert c.post("/runs/population", json={"wait": True}).json()["status"] == "done"
    c.svc = svc
    return c


def test_a_verdict_is_taken_in_recorded_and_rescored_without_blocking_anything(c):
    st = c.svc.store
    q = c.get("/ui/team/queue", params={"kind": "fact", "limit": 200}).json()
    assert q["order"] == "active" and q["learned"]["labels"] == 0 and q["items"]
    first = q["items"][0]
    assert set(first["parts"]) >= {"fix", "learn", "risk", "wrong", "impact"} and 0 <= first["learn"]["p"] <= 1
    assert [i["score"] for i in q["items"]] == sorted((i["score"] for i in q["items"]), reverse=True)
    classic = c.get("/ui/team/queue", params={"kind": "fact", "limit": 200, "order": "classic"}).json()
    assert classic["order"] == "classic" and "learn" not in classic["items"][0] and classic["total"] == q["total"]
    empty = c.get("/ui/learn").json()
    assert empty["labels"] == 0 and empty["trend"] == [] and empty["unchecked"] == q["total"]

    versions = st.count(S.versions)
    said = first["learn"]["p"]
    assert c.post("/review/tags", json={"kind": "fact", "id": first["id"], "review": "REJECTED", "reviewer": "Tom"}).status_code == 200
    q2 = c.get("/ui/team/queue", params={"kind": "fact", "limit": 200}).json()
    assert q2["learned"]["labels"] == 1 and q2["total"] == q["total"] - 1 and first["id"] not in {i["id"] for i in q2["items"]}
    ev = st.raw_rows(A.events)
    assert len(ev) == 1 and ev[0]["fact_id"] == first["id"] and ev[0]["label"] is False and ev[0]["verdict"] == "rejected"
    assert abs(ev[0]["p"] - said) < 1e-3 and ev[0]["n_before"] == 0 and ev[0]["reviewer"] == "Tom"  # what it believed before the verdict
    d = c.get("/ui/learn").json()
    assert d["labels"] == 1 and d["wrong"] == 1 and d["skill"]["all"]["n"] == 1 and len(d["trend"]) == 1
    assert d["last"]["because"]["id"] == first["id"] and d["last"]["verdicts"] == 1
    # every fact the refit moved was rewritten through the store, so the change is in the version log under the learner's name
    moved = d["last"]["moved"]
    by_learner = [v for v in st.raw_rows(S.versions, S.versions.c.author == A.AUTHOR)]
    assert len(by_learner) == moved and st.count(S.versions) > versions
    # facts stay live throughout: the same facts are served, only their confidence and order changed
    live = st.rows(S.assertions, S.assertions.c.status.in_(A.LIVE))
    assert len(live) >= q2["total"]
    # an accepted fact keeps the reviewer's 1.0 and is never re-scored
    second = q2["items"][0]
    assert c.post("/review/tags", json={"kind": "fact", "id": second["id"], "review": "ACCEPTED", "reviewer": "Tom"}).status_code == 200
    assert c.get("/ui/learn").json()["labels"] == 2
    assert st.get(S.assertions, second["id"])["confidence"] == 1.0 and st.get(S.assertions, second["id"])["locked"]
    # nothing new: nothing is refitted or written
    n = st.count(S.versions)
    c.get("/ui/team/queue")
    c.get("/ui/learn")
    assert st.count(S.versions) == n and len(st.raw_rows(A.events)) == 2


def test_looking_at_the_past_never_writes(c):
    first = c.get("/ui/team/queue", params={"kind": "fact"}).json()["items"][0]
    c.post("/review/tags", json={"kind": "fact", "id": first["id"], "review": "REJECTED", "reviewer": "Tom"})
    r = c.get("/ui/team/queue", params={"kind": "fact", "valid_at": "2026-05-02"})
    assert r.status_code == 200 and r.json()["order"] == "classic"
    assert c.svc.store.raw_rows(A.events) == []  # the verdict is taken in by the next look at the present
    assert c.get("/ui/team/queue", params={"kind": "fact"}).json()["learned"]["labels"] == 1


def test_the_benchmark_on_one_small_world():
    from ontosvc.evals import active as EA

    world = EA.build_world("insurance_claims", 7, noisy=False)
    assert world["rows"] and any(not r["ok"] for r in world["rows"])
    res = EA.run_world(world, ("queue_v1", "active"), repeats=1)
    a, v1 = res["strategies"]["active"]["at"]["0.2"], res["strategies"]["queue_v1"]["at"]["0.2"]
    assert a["found"] >= v1["found"] and a["brier"] < v1["brier"]
    noisy = EA.build_world("insurance_claims", 7, noisy=True)
    assert sum(1 for r in noisy["rows"] if not r["ok"]) > sum(1 for r in world["rows"] if not r["ok"])
