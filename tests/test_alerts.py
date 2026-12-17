"""Change alerts: who is told what when a fact is contradicted, ends, or changes on something they watch
(routes under /ui/team/alerts). Dated calls are read one at a time through the normal pipeline; no model call."""
import datetime as dt

import pytest
from fastapi.testclient import TestClient

from ontosvc import alerts as A
from ontosvc import store as S
from ontosvc.api import create_app
from ontosvc.backends.heuristic import HeuristicBackend
from ontosvc.evals import temporal as TE

BASE = "/ui/team/alerts"


def as_(name):
    return {"x-ontosvc-actor": name}


def day(n):
    return (dt.date.today() + dt.timedelta(days=n)).isoformat()


class World:
    def __init__(self):
        self.run = TE.Run(HeuristicBackend())
        self.svc, self.st = self.run.svc, self.run.st
        self.app = create_app(self.svc)
        self.c = TestClient(self.app)
        self.al: A.Alerts = self.app.state.alerts
        self.n = 0
        self.c.post("/ui/team/members", json={"name": "George", "role": "admin"}, headers=as_("George"))
        for name, role in (("Maria", "steward"), ("Tom", "curator"), ("Lena", "viewer")):
            assert self.c.post("/ui/team/members", json={"name": name, "role": role}, headers=as_("George")).status_code == 201

    def say(self, text, when):
        self.n += 1
        self.run.read({"ref": f"t-{self.n}", "date": when, "text": text})

    def ent(self, name):
        return next(e for e in self.st.rows(S.entities) if e["name"] == name and e["status"] == "active")

    def fact(self, subject, prop, value=None, live=True):
        ents = {e["id"]: e["name"] for e in self.st.rows(S.entities)}
        rows = [a for a in self.st.rows(S.assertions, S.assertions.c.subject_id == self.ent(subject)["id"], S.assertions.c.property_id == prop)
                if (value is None or value in (ents.get(a["object_id"]), a["value_norm"])) and (not live or a["status"] == "committed")]
        return rows[-1]

    def watch(self, who, name, **kw):
        r = self.c.post(f"{BASE}/watches", json={"kind": "entity", "id": self.ent(name)["id"], **kw}, headers=as_(who))
        assert r.status_code == 201, r.text
        return r.json()

    def mine(self, who, **params):
        return self.c.get(BASE, params=params, headers=as_(who)).json()

    def events(self, who, **params):
        return [(a["event"], a["title"]) for a in self.mine(who, **params)["items"]]


@pytest.fixture()
def w():
    w = World()
    w.say("Acme Corp is on Launch. Acme Corp has 40 seats. Acme Corp uses Audit Log.", day(-60))
    w.say("Globex is on Scale. Globex uses Smart Routing.", day(-50))
    return w


def test_history_is_a_baseline_and_a_watcher_hears_about_a_changed_key_detail(w):
    w.watch("George", "Acme Corp")
    assert w.al.scan()["alerts"] == 0 and w.events("George") == []  # what was already there is not news
    w.say("Acme Corp is on Scale.", day(-2))
    got = w.mine("George")
    assert [a["event"] for a in got["items"]] == ["replaced"]
    a = got["items"][0]
    assert a["kind"] == "change" and a["title"] == "Changed: Acme Corp subscribes to Scale (was Launch)"
    assert a["payload"]["before"]["value"] == "Launch" and a["payload"]["after"]["value"] == "Scale"
    assert "Scale" in a["payload"]["after"]["quote"]["text"] and a["why"][0]["text"] == "You watch Acme Corp"
    assert got["counts"]["open"] == {"all": 1, "contradiction": 0, "expiry": 0, "change": 1} and got["counts"]["unread"] == 1
    assert w.al.scan()["alerts"] == 0 and len(w.mine("George")["items"]) == 1  # a second look raises nothing twice
    assert w.events("Maria") == []  # not watching, did not review it, owns nothing
    # the same alert is in the team inbox and on the bell
    note = w.c.get("/ui/team/inbox", headers=as_("George")).json()["notifications"][0]
    assert note["kind"] == "alert" and note["link"] == f"#/alerts/{a['id']}" and not note["read"]


def test_scope_narrows_a_watch_and_a_later_watch_does_not_replay_the_past(w):
    w.watch("George", "Acme Corp", scope="key")
    w.watch("Maria", "Acme Corp")
    seats = next(p["id"] for p in w.c.get(f"{BASE}/watching", params={"kind": "entity", "id": w.ent("Acme Corp")["id"]}, headers=as_("Tom")).json()["properties"]
                 if p["label"] == "seat count")
    w.watch("Tom", "Acme Corp", scope="custom", properties=[seats])
    w.al.scan()
    w.say("Acme Corp uses Bulk Export.", day(-3))  # many-valued: not a key detail
    w.say("Acme Corp has 55 seats.", day(-2))
    assert [e for e, _ in w.events("George")] == ["replaced"]
    assert sorted(e for e, _ in w.events("Maria")) == ["added", "replaced"]
    assert w.events("Tom") == [("replaced", "Changed: Acme Corp: seat count 55 (was 40)")]
    w.watch("Lena", "Acme Corp")  # starts watching after the fact
    w.al.scan()
    assert w.events("Lena") == []
    info = w.c.get(f"{BASE}/watching", params={"kind": "entity", "id": w.ent("Acme Corp")["id"]}, headers=as_("Lena")).json()
    assert info["watch"]["scope"] == "all" and info["others"] == ["George", "Maria", "Tom"]


def test_a_denied_fact_is_retired_unless_a_person_confirmed_it_then_they_are_asked(w):
    w.say("Globex uses Bulk Export.", day(-20))
    f = w.fact("Acme Corp", "uses", "Audit Log")
    g = w.fact("Globex", "uses", "Smart Routing")
    for fid in (f["id"], g["id"]):
        assert w.c.post("/review/tags", json={"kind": "fact", "id": fid, "review": "ACCEPTED"}, headers=as_("Tom")).status_code == 200
    w.c.post("/ui/team/owners", json={"target_id": "Account", "owner": "Maria"}, headers=as_("George"))
    w.watch("George", "Globex")
    w.al.scan()
    # nobody stands behind this one: the later call ends it, and the watcher and the class owner are told
    w.say("Globex does not use Bulk Export.", day(-2))
    got = w.mine("George")["items"]
    assert [(a["kind"], a["event"], a["title"]) for a in got] == [("contradiction", "retired", "No longer true: Globex uses Bulk Export")]
    assert got[0]["payload"]["reason"] == "denial" and got[0]["payload"]["after"]["negated"]
    assert "does not use" in got[0]["payload"]["after"]["quote"]["text"]
    assert [a["why"][0]["text"] for a in w.mine("Maria")["items"]] == ["You own account"]
    # Tom confirmed this one: the agents do not end it, they ask, and Tom is the one who hears
    w.say("Acme Corp does not use Audit Log.", day(-1))
    tom = w.mine("Tom")["items"]
    assert [(a["kind"], a["event"], a["title"]) for a in tom] == [("contradiction", "conflict", "Sources disagree: Acme Corp uses Audit Log")]
    assert tom[0]["why"] == [{"type": "reviewed", "text": "You confirmed this fact"}] and tom[0]["payload"]["item_id"]
    assert w.st.get(S.assertions, f["id"])["status"] == "committed"
    assert w.c.put(f"{BASE}/prefs", json={"reviewed": False}, headers=as_("Tom")).json()["reviewed"] is False
    w.say("Globex does not use Smart Routing.", day(-1))
    assert len(w.mine("Tom")["items"]) == 1 and len(w.mine("Maria")["items"]) == 3 and len(w.mine("George")["items"]) == 2


def test_nobody_is_told_about_their_own_change(w):
    w.watch("George", "Acme Corp")
    w.watch("Maria", "Acme Corp")
    w.al.scan()
    f = w.fact("Acme Corp", "seatCount")
    r = w.c.post(f"/ui/facts/{f['id']}/edit", json={"edit": {"value": "48"}}, headers=as_("George"))
    assert r.status_code == 200, r.text
    assert w.events("George") == []
    assert [e for e, _ in w.events("Maria")] == ["corrected"] and w.mine("Maria")["items"][0]["payload"]["by"] == "George"
    e = w.ent("Acme Corp")
    assert w.c.patch(f"/ui/entities/{e['id']}", json={"name": "Acme Corporation"}, headers=as_("Maria")).status_code == 200
    assert w.events("George") == [("renamed", "Acme Corp is now called Acme Corporation")] and len(w.mine("Maria")["items"]) == 1


def test_end_dates_warn_ahead_then_close_the_fact_and_it_can_be_kept(w):
    w.watch("George", "Globex")
    w.watch("Maria", "Globex")
    assert w.c.put(f"{BASE}/prefs", json={"soon_days": 3}, headers=as_("Maria")).json()["soon_days"] == 3
    w.al.scan()
    w.say(f"Globex is on Scale until {day(10)}.", day(-1))
    f = w.fact("Globex", "subscribesTo")
    assert f["valid_to"] == day(10) and f["status"] == "committed"
    assert w.events("George") == [("expiring", "Ends in 10 days: Globex subscribes to Scale")]
    assert w.events("Maria") == []  # outside her notice period
    assert w.c.post(f"{BASE}/scan", params={"today": day(8)}).json()["alerts"] == 1  # two days before: now inside it
    assert w.events("Maria") == [("expiring", "Ends in 2 days: Globex subscribes to Scale")]
    w.c.post(f"{BASE}/scan", params={"today": day(11)})
    assert w.st.get(S.assertions, f["id"])["status"] == "superseded"  # no longer shown as current
    got = w.mine("George", kind="expiry")["items"]
    assert [a["event"] for a in got] == ["expired", "expiring"]
    # a viewer may not move the end; a curator may
    w.watch("Lena", "Globex")
    assert w.c.post(f"{BASE}/{got[0]['id']}/extend", json={"valid_to": None}, headers=as_("Lena")).status_code == 404  # not her alert
    assert w.c.post(f"{BASE}/{got[0]['id']}/extend", json={"valid_to": day(-5)}, headers=as_("George")).status_code == 400
    assert w.c.post(f"{BASE}/{got[0]['id']}/extend", json={"valid_to": day(90)}, headers=as_("George")).status_code == 200
    now = w.st.get(S.assertions, f["id"])
    assert now["status"] == "committed" and now["valid_to"] == day(90) and now["locked"]
    assert [a["state"] for a in w.mine("George", state="done")["items"]] == ["done"]
    hist = [v["reason"] for v in w.st.temporal.versions_of("assertions", f["id"])]
    assert A.EXPIRED_REASON in hist and any((r or "").startswith("still holds") for r in hist)  # both steps stay on record


def test_an_open_contradiction_is_an_alert_until_someone_decides(w):
    w.watch("George", "Acme Corp")
    new, old = w.fact("Acme Corp", "uses", "Audit Log"), w.fact("Acme Corp", "subscribesTo")
    w.st.insert(S.review_items, kind="contradiction", target_id=old["id"], status="open", confidence=0.5, priority=0.7,
                payload={"pair": [new["id"], old["id"]], "reason": "denial", "detail": "asserted and denied with no dates to order them", "note": ""})
    assert w.events("George") == [("conflict", "Sources disagree: Acme Corp subscribes to Launch")]
    assert w.al.scan()["alerts"] == 0


def test_read_done_snooze_and_counts(w):
    w.watch("George", "Acme Corp")
    w.al.scan()
    w.say("Acme Corp is on Scale.", day(-3))
    w.say("Acme Corp has 61 seats.", day(-2))
    c = w.c.get(f"{BASE}/count", headers=as_("George")).json()
    assert (c["open"], c["unread"], len(c["latest"])) == (2, 2, 2)
    a, b = w.mine("George")["items"]
    # reading it in the team inbox reads it here: one read state
    assert w.c.post("/ui/team/notifications/read", json={"ids": [a["notification_id"]]}, headers=as_("George")).json()["read"] == 1
    assert [x["read"] for x in w.mine("George")["items"]] == [True, False]
    assert w.c.post(f"{BASE}/{b['id']}/snooze", json={"days": 2}, headers=as_("George")).status_code == 200
    assert [x["id"] for x in w.mine("George")["items"]] == [a["id"]] and [x["id"] for x in w.mine("George", state="snoozed")["items"]] == [b["id"]]
    assert w.c.post(f"{BASE}/{a['id']}/state", json={"state": "done"}, headers=as_("George")).json()["state"] == "done"
    got = w.mine("George")
    assert got["items"] == [] and got["counts"]["done"] == 1 and got["counts"]["snoozed"] == 1 and got["counts"]["unread"] == 0
    assert w.c.post(f"{BASE}/{a['id']}/state", json={"state": "done"}, headers=as_("Maria")).status_code == 404  # someone else's alert
    assert w.c.get("/ui/team/pulse", headers=as_("George")).status_code in (200, 405)


def test_watches_on_a_class_a_property_and_a_fact_and_unwatch(w):
    seat = w.fact("Globex", "subscribesTo")
    assert w.c.post(f"{BASE}/watches", json={"kind": "class", "id": "Organization", "scope": "key"}, headers=as_("George")).status_code == 201  # a parent class
    assert w.c.post(f"{BASE}/watches", json={"kind": "property", "id": "uses"}, headers=as_("Maria")).status_code == 201
    assert w.c.post(f"{BASE}/watches", json={"kind": "fact", "id": seat["id"]}, headers=as_("Tom")).status_code == 201
    assert w.c.post(f"{BASE}/watches", json={"kind": "entity", "id": "ent_nope"}, headers=as_("Tom")).status_code == 404
    assert w.c.post(f"{BASE}/watches", json={"kind": "entity", "id": w.ent("Globex")["id"]}, headers=as_("Somebody Else")).status_code == 403
    w.al.scan()
    w.say("Globex is on Summit. Globex uses Bulk Export.", day(-1))
    assert [e for e, _ in w.events("George")] == ["replaced"] and w.mine("George")["items"][0]["why"][0]["text"] == "You watch every organization"
    assert w.events("Maria") == [("added", "New: Globex uses Bulk Export")]
    assert [e for e, _ in w.events("Tom")] == ["replaced"]
    mine = w.c.get(f"{BASE}/watches", headers=as_("George")).json()
    assert [(x["label"], x["scope"], x["alerts"]) for x in mine] == [("organization", "key", 1)]
    assert w.c.delete(f"{BASE}/watches/{mine[0]['id']}", headers=as_("Maria")).status_code == 404
    assert w.c.delete(f"{BASE}/watches/{mine[0]['id']}", headers=as_("George")).status_code == 200
    w.say("Globex is on Apex.", day(0))
    assert len(w.mine("George")["items"]) == 1


def test_demo_seed_raises_one_of_each_kind():
    from ontosvc.team import seed_demo

    run = TE.Run(HeuristicBackend())
    for d in sorted(TE.build_world()["docs"], key=lambda d: (d["date"], d["ref"])):
        run.read(d)
    seed_demo(run.svc)
    out = A.seed_demo(run.svc)
    assert out["watches"] == 6 and out["calls"] == 6
    kinds = {a["kind"] for a in A.Alerts(run.svc).list("George")["items"]}
    assert kinds == {"contradiction", "expiry", "change"}
    assert {"conflict", "retired", "replaced", "expiring", "ended"} <= {a["event"] for a in A.Alerts(run.svc).list("George")["items"]}
    assert A.seed_demo(run.svc) == {}  # only once
