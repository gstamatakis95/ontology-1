"""End-to-end through the HTTP API on a tiny corpus: ingest, discover, review, populate, correct, export."""
from fastapi.testclient import TestClient

from ontosvc.api import create_app
from ontosvc.backends.heuristic import HeuristicBackend
from ontosvc.config import Settings
from ontosvc.service import Service
from ontosvc.store import Store

CALLS = [
    ("call-1", "Agent: Thanks for calling. Dana: Hi, this is Dana Reyes from Acme Corp. Agent: The account Acme Corp subscribes to the Summit plan. Dana: We rely on the feature Bulk Export. Agent: Acme Corp has 120 seats."),
    ("call-2", "Agent: Hello. Omar: The account Borealis Ltd subscribes to the Launch plan. Agent: Borealis Ltd relies on the feature Audit Log. Omar: Borealis Ltd has 40 seats."),
    ("call-3", "Agent: Hi. Lea: The account Cobalt Inc subscribes to the Summit plan. Agent: Cobalt Inc relies on the feature Bulk Export. Lea: Cobalt Inc has 300 seats."),
    ("call-4", "Agent: Hi. Ravi: The account Dune GmbH subscribes to the Apex plan. Agent: Dune GmbH relies on the feature Audit Log. Ravi: Dune GmbH has 75 seats."),
]


def client():
    svc = Service(Store(), HeuristicBackend(), Settings(database_url="sqlite://"))
    return TestClient(create_app(svc)), svc


def test_full_loop_over_http():
    c, svc = client()
    for ref, text in CALLS:
        text = text.replace(". ", ".\n").replace("Agent:", "\nAgent:")
        r = c.post("/documents", json={"format": "transcript_text", "content": text, "ref": ref, "meta": {"date": "2026-05-01"}})
        assert r.status_code == 201, r.text
    assert len(c.get("/documents").json()) == 4

    run = c.post("/runs/discovery", json={"wait": True}).json()
    assert run["status"] == "done", run
    cs_id = run["stats"]["changeset_id"]
    assert cs_id, run["stats"]
    # non-blocking: the schema is live as soon as discovery finishes, and facts are available before anyone reviews
    assert {x["label"] for x in c.get("/ontology").json()["classes"]} >= {"account", "plan", "feature"}
    assert c.get(f"/changesets/{cs_id}").json()["status"] == "applied"
    pop = c.post("/runs/population", json={"wait": True}).json()
    assert pop["status"] == "done" and pop["stats"]["entities_created"] >= 8, pop
    assert pop["stats"]["committed"] >= 1 and c.get("/validate").json()["total"] == 0

    # a person corrects the live schema afterwards; the element keeps its id, so the facts stay attached
    ops = c.get(f"/changesets/{cs_id}").json()["ops"]
    plan = next(o for o in ops if o["op"].get("label") == "plan")
    r = c.post(f"/changesets/{cs_id}/decisions", json={"decisions": [{"op_id": plan["id"], "action": "edit", "op": {"label": "subscription plan"}}],
                                                       "accept_rest": True, "reviewer": "george"}).json()
    assert r["status"] == "reviewed" and r["applied"] == 1 and not r["failed"], r
    onto = c.get("/ontology").json()
    renamed = next(x for x in onto["classes"] if x["label"] == "subscription plan")
    assert renamed["locked"] and "plan" in renamed["aliases"] and renamed["id"] == plan["op"]["id"]
    assert c.get("/validate").json()["total"] == 0

    acme = c.get("/entities", params={"q": "Acme"}).json()[0]
    view = c.get(f"/entities/{acme['id']}").json()
    assert any(a["object"] == "Summit" and a["evidence"] for a in view["assertions"])

    # a second discovery run must not undo the human rename
    again = c.post("/runs/discovery", json={"wait": True}).json()
    if again["stats"]["changeset_id"]:
        c.post(f"/changesets/{again['stats']['changeset_id']}/decisions", json={"accept_rest": True})
    assert any(x["label"] == "subscription plan" for x in c.get("/ontology").json()["classes"])
    assert c.get("/validate").json()["counts"].get("locks", 0) == 0

    # curator: draft, then apply
    d = c.post("/curator", json={"message": "rename feature to capability"}).json()
    assert d["changeset_id"] and d["ops"][0]["op"] == "rename"
    assert c.post(f"/curator/{d['changeset_id']}/apply").json()["applied"] == 1
    assert "owl:Class" in c.get("/ontology/export", params={"format": "owl"}).text
    assert c.get("/ontology/export", params={"format": "linkml"}).status_code == 200
    m = c.get("/metrics").json()
    assert m["schema_review"]["decided_ops"] >= 3 and m["counts"]["entities"] >= 8
    assert c.get("/").status_code == 200 and len(c.get("/ontology/versions").json()) >= 2
    assert c.get("/log").json()[0]["seq"] >= 1


def test_review_item_reject_blocks_the_fact_from_coming_back():
    c, svc = client()
    for ref, text in CALLS:
        c.post("/documents", json={"format": "transcript_text", "content": text.replace(". ", ".\n").replace("Agent:", "\nAgent:"), "ref": ref})
    cs = c.post("/runs/discovery", json={"wait": True}).json()["stats"]["changeset_id"]
    c.post(f"/changesets/{cs}/decisions", json={"accept_rest": True})
    c.post("/runs/population", json={"wait": True, "commit_threshold": 0.99})  # everything goes to the queue
    items = c.get("/review/items").json()
    assert items and items[0]["fact"]["evidence"]
    target = items[0]
    assert c.post(f"/review/items/{target['id']}/decision", json={"action": "reject", "reason": "hallucinated"}).json()["status"] == "rejected"
    before = svc.store.count(__import__("ontosvc.store", fromlist=["x"]).assertions)
    stats = c.post("/runs/population", json={"wait": True, "commit_threshold": 0.99}).json()["stats"]
    assert stats.get("rule_blocked", 0) >= 1
    assert svc.store.count(__import__("ontosvc.store", fromlist=["x"]).assertions) == before


def test_bearer_token_is_enforced_when_configured():
    svc = Service(Store(), HeuristicBackend(), Settings(database_url="sqlite://", api_token="s3cret"))
    c = TestClient(create_app(svc))
    assert c.get("/ontology").status_code == 401
    assert c.get("/ontology", headers={"authorization": "Bearer s3cret"}).status_code == 200
    assert c.get("/health").status_code == 200


def test_low_confidence_facts_are_available_and_flagged_not_held():
    c, svc = client()
    for ref, text in CALLS:
        c.post("/documents", json={"format": "transcript_text", "content": text.replace(". ", ".\n").replace("Agent:", "\nAgent:"), "ref": ref})
    c.post("/runs/discovery", json={"wait": True})
    stats = c.post("/runs/population", json={"wait": True, "commit_threshold": 0.99}).json()["stats"]
    assert stats["flagged"] >= 1 and stats["committed"] >= stats["flagged"]
    item = c.get("/review/items").json()[0]
    S = __import__("ontosvc.store", fromlist=["x"])
    assert svc.store.get(S.assertions, item["target_id"])["status"] == "committed"


def test_rejecting_a_live_class_removes_it_and_its_properties_without_breaking_validity():
    c, svc = client()
    for ref, text in CALLS:
        c.post("/documents", json={"format": "transcript_text", "content": text.replace(". ", ".\n").replace("Agent:", "\nAgent:"), "ref": ref})
    cs = c.post("/runs/discovery", json={"wait": True}).json()["stats"]["changeset_id"]
    c.post("/runs/population", json={"wait": True})
    ops = c.get(f"/changesets/{cs}").json()["ops"]
    feat = next(o for o in ops if o["op"].get("label") == "feature")
    r = c.post(f"/changesets/{cs}/decisions", json={"decisions": [{"op_id": feat["id"], "action": "reject", "reason": "not_relevant"}]}).json()
    assert r["status"] == "partially_reviewed" and not r["failed"], r
    onto = c.get("/ontology").json()
    gone = next(x for x in onto["classes"] if x["id"] == feat["op"]["id"])
    assert gone["status"] == "deprecated"
    assert not [p for p in onto["properties"] if p["status"] != "deprecated" and feat["op"]["id"] in (p["domain"], p["range"])]
    assert c.get("/validate").json()["total"] == 0
    again = c.post("/runs/discovery", json={"wait": True}).json()["stats"]  # the rejection is remembered
    live = [x["label"] for x in c.get("/ontology").json()["classes"] if x["status"] != "deprecated"]
    assert "feature" not in live, again


def test_gated_mode_still_holds_changes_for_review():
    svc = Service(Store(), HeuristicBackend(), Settings(database_url="sqlite://", review_mode="gated"))
    c = TestClient(create_app(svc))
    for ref, text in CALLS:
        c.post("/documents", json={"format": "transcript_text", "content": text.replace(". ", ".\n").replace("Agent:", "\nAgent:"), "ref": ref})
    cs = c.post("/runs/discovery", json={"wait": True}).json()["stats"]["changeset_id"]
    assert c.get("/ontology").json()["classes"] == []
    assert c.post(f"/changesets/{cs}/decisions", json={"accept_rest": True}).json()["status"] == "accepted"


def test_review_tags_follow_what_people_do():
    c, svc = client()
    for ref, text in CALLS:
        c.post("/documents", json={"format": "transcript_text", "content": text.replace(". ", ".\n").replace("Agent:", "\nAgent:"), "ref": ref})
    cs = c.post("/runs/discovery", json={"wait": True}).json()["stats"]["changeset_id"]
    c.post("/runs/population", json={"wait": True})
    onto = c.get("/ontology").json()
    assert {x["review"] for x in onto["classes"]} == {"UNREVIEWED"}
    facts = c.get("/assertions", params={"status": "committed"}).json()
    assert facts and {f["review"] for f in facts} == {"UNREVIEWED"}

    ops = c.get(f"/changesets/{cs}").json()["ops"]
    plan = next(o for o in ops if o["op"].get("label") == "plan")
    acct = next(o for o in ops if o["op"].get("label") == "account")
    feat = next(o for o in ops if o["op"].get("label") == "feature")
    c.post(f"/changesets/{cs}/decisions", json={"decisions": [
        {"op_id": plan["id"], "action": "edit", "op": {"label": "subscription plan"}},
        {"op_id": acct["id"], "action": "accept"}, {"op_id": feat["id"], "action": "reject"}]})
    tag = {x["label"]: x["review"] for x in c.get("/ontology").json()["classes"]}
    assert tag["subscription plan"] == "REVIEWED" and tag["account"] == "ACCEPTED" and tag["feature"] == "REJECTED", tag

    live = c.get("/assertions", params={"status": "committed"}).json()
    a, b = live[0], live[1]
    assert c.post("/review/tags", json={"kind": "fact", "id": a["id"], "review": "accepted"}).json()["review"] == "ACCEPTED"
    assert c.post("/review/tags", json={"kind": "fact", "id": b["id"], "review": "REJECTED"}).status_code == 200
    assert [f["id"] for f in c.get("/assertions", params={"review": "ACCEPTED"}).json()] == [a["id"]]
    assert b["id"] in [f["id"] for f in c.get("/assertions", params={"review": "REJECTED"}).json()]
    ent = c.get("/entities", params={"q": "Acme"}).json()[0]
    assert ent["review"] == "UNREVIEWED"
    c.post("/review/tags", json={"kind": "entity", "id": ent["id"], "review": "ACCEPTED"})
    assert c.get(f"/entities/{ent['id']}").json()["review"] == "ACCEPTED"
    r = c.post("/review/tags/bulk", json={"items": [{"kind": "fact", "id": live[2]["id"], "review": "ACCEPTED"},
                                                    {"kind": "fact", "id": "nope", "review": "ACCEPTED"}]}).json()
    assert r["tagged"] == 1 and len(r["failed"]) == 1
    c.post("/review/tags", json={"kind": "fact", "id": live[2]["id"], "review": "UNREVIEWED"})
    m = c.get("/metrics").json()["review_status"]
    assert m["facts"]["ACCEPTED"] == 1 and m["classes"]["REJECTED"] == 1
    assert c.get("/validate").json()["total"] == 0
