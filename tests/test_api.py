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
    assert c.get("/ontology").json()["classes"] == []  # a proposal changes nothing by itself

    ops = c.get(f"/changesets/{cs_id}").json()["ops"]
    labels = {o["op"].get("label") for o in ops}
    assert {"account", "plan", "feature"} <= labels
    plan = next(o for o in ops if o["op"].get("label") == "plan")
    r = c.post(f"/changesets/{cs_id}/decisions", json={"decisions": [{"op_id": plan["id"], "action": "edit", "op": {"label": "subscription plan"}}],
                                                       "accept_rest": True, "reviewer": "george"}).json()
    assert r["status"] == "accepted" and r["version"] != "0.0.0", r
    onto = c.get("/ontology").json()
    renamed = next(x for x in onto["classes"] if x["label"] == "subscription plan")
    assert renamed["locked"] and "plan" in renamed["aliases"]

    pop = c.post("/runs/population", json={"wait": True}).json()
    assert pop["status"] == "done" and pop["stats"]["entities_created"] >= 8, pop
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
