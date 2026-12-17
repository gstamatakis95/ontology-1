"""Team curation: roles, the gate in front of the API, discussion, assignment, the work queue, conflicts,
proposals, quality, saved views and exports (routes under /ui/team)."""
import pytest
from fastapi.testclient import TestClient

from ontosvc.api import create_app
from ontosvc.backends.heuristic import HeuristicBackend
from ontosvc.config import Settings
from ontosvc.service import Service
from ontosvc.store import Store

from test_api import CALLS


@pytest.fixture()
def c():
    svc = Service(Store(), HeuristicBackend(), Settings(database_url="sqlite://"))
    c = TestClient(create_app(svc))
    for ref, text in CALLS:
        text = text.replace(". ", ".\n").replace("Agent:", "\nAgent:")
        assert c.post("/documents", json={"format": "transcript_text", "content": text, "ref": ref, "meta": {"date": "2026-05-01"}}).status_code == 201
    assert c.post("/runs/discovery", json={"wait": True}).json()["status"] == "done"
    assert c.post("/runs/population", json={"wait": True}).json()["status"] == "done"
    return c


def as_(name):
    return {"x-ontosvc-actor": name}


def team(c):
    """George (admin, added first), Maria (steward), Tom (curator), Lena (viewer)."""
    assert c.get("/ui/team/me").json()["setup"]
    first = c.post("/ui/team/members", json={"name": "George", "role": "viewer"}, headers=as_("George")).json()
    assert first["role"] == "admin" and first["token"].startswith("ont_")  # whoever sets the team up administers it
    for name, role in (("Maria", "steward"), ("Tom", "curator"), ("Lena", "viewer")):
        assert c.post("/ui/team/members", json={"name": name, "role": role}, headers=as_("George")).status_code == 201
    return first


def test_roles_are_enforced_and_names_cannot_be_borrowed(c):
    team(c)
    g = c.get("/ui/graph").json()
    account = next(x for x in g["classes"] if x["label"] == "account")
    acme = c.get("/ui/entities", params={"q": "acme"}).json()["items"][0]

    me = c.get("/ui/team/me", headers=as_("Lena")).json()
    assert me["role"] == "viewer" and me["can"] == {"curate": False, "steward": False, "admin": False} and len(me["members"]) == 4
    # a viewer reads and comments but cannot correct; a curator corrects data but not the schema
    r = c.post("/review/tags", json={"kind": "entity", "id": acme["id"], "review": "ACCEPTED", "reviewer": "Lena"}, headers=as_("Lena"))
    assert r.status_code == 403 and "curator" in r.json()["detail"]
    assert c.post("/review/tags", json={"kind": "entity", "id": acme["id"], "review": "ACCEPTED"}, headers=as_("Tom")).status_code == 200
    rename = {"ops": [{"op": "rename", "target": account["id"], "label": "customer account"}]}
    assert c.post("/ontology/ops", json=rename, headers=as_("Tom")).status_code == 403
    assert c.post("/review/tags", json={"kind": "class", "id": account["id"], "review": "ACCEPTED"}, headers=as_("Tom")).status_code == 403
    assert c.post("/ui/team/members", json={"name": "Eve"}, headers=as_("Maria")).status_code == 403
    # the gate signs the write with the acting member, whatever name the body claims
    assert c.post("/ontology/ops", json={**rename, "reviewer": "George"}, headers=as_("Maria")).status_code == 200
    log = c.get("/ui/history", params={"humans_only": True, "layer": "tbox"}).json()["items"]
    assert log[0]["author"] == "Maria"
    # callers that do not say who they are (scripts, the agents) are not held to a role in open mode
    assert c.post("/review/tags", json={"kind": "entity", "id": acme["id"], "review": "UNREVIEWED", "reviewer": "script"}).status_code == 200
    # the last admin cannot be demoted
    george = next(m for m in c.get("/ui/team/members").json() if m["name"] == "George")
    assert c.patch(f"/ui/team/members/{george['id']}", json={"role": "viewer"}, headers=as_("George")).status_code == 400


def test_members_mode_needs_a_personal_token(c, monkeypatch):
    first = team(c)
    monkeypatch.setenv("ONTOSVC_ACCESS", "members")
    assert c.get("/ui/graph").status_code == 401
    assert c.get("/").status_code == 200  # the page itself loads, so it can ask for the token
    auth = {"authorization": f"Bearer {first['token']}"}
    assert c.get("/ui/team/me", headers=auth).json()["name"] == "George"
    lena = next(m for m in c.get("/ui/team/members", headers=auth).json() if m["name"] == "Lena")
    token = c.post(f"/ui/team/members/{lena['id']}/token", headers=auth).json()["token"]
    acme = c.get("/ui/entities", params={"q": "acme"}, headers=auth).json()["items"][0]
    lena_auth = {"authorization": f"Bearer {token}", "x-ontosvc-actor": "George"}  # claiming to be George does not help
    assert c.get("/ui/team/me", headers=lena_auth).json()["name"] == "Lena"
    assert c.post("/review/tags", json={"kind": "entity", "id": acme["id"], "review": "ACCEPTED"}, headers=lena_auth).status_code == 403


def test_a_stale_edit_is_refused_until_forced(c):
    team(c)
    acme = c.get("/ui/entities", params={"q": "acme"}).json()["items"][0]
    seen = c.get(f"/ui/entities/{acme['id']}", headers=as_("Tom")).headers["x-ontosvc-now"]
    assert c.patch(f"/ui/entities/{acme['id']}", json={"name": "Acme Corporation"}, headers=as_("Maria")).status_code == 200
    stale = {**as_("Tom"), "x-ontosvc-seen": seen}
    r = c.patch(f"/ui/entities/{acme['id']}", json={"name": "ACME"}, headers=stale)
    assert r.status_code == 409 and r.json()["conflict"]["by"] == "Maria" and "Acme Corporation" in r.json()["conflict"]["text"]
    assert c.get(f"/ui/entities/{acme['id']}").json()["name"] == "Acme Corporation"
    assert c.patch(f"/ui/entities/{acme['id']}", json={"name": "ACME"}, headers={**stale, "x-ontosvc-force": "1"}).status_code == 200
    # your own earlier change is not a conflict, and neither is a write after a fresh load
    assert c.patch(f"/ui/entities/{acme['id']}", json={"aliases": ["Acme"]}, headers=stale).status_code == 200
    # the status someone else set since you looked counts too
    assert c.post("/review/tags", json={"kind": "entity", "id": acme["id"], "review": "ACCEPTED"}, headers=as_("Maria")).status_code == 200
    assert c.post("/review/tags", json={"kind": "entity", "id": acme["id"], "review": "REJECTED"}, headers=stale).status_code == 409


def test_discussion_assignment_ownership_and_the_inbox(c):
    team(c)
    g = c.get("/ui/graph").json()
    account = next(x for x in g["classes"] if x["label"] == "account")
    acme = c.get("/ui/entities", params={"q": "acme"}).json()["items"][0]

    assert c.post("/ui/team/owners", json={"target_id": account["id"], "owner": "Maria"}, headers=as_("Tom")).status_code == 403
    assert c.post("/ui/team/owners", json={"target_id": account["id"], "owner": "Maria"}, headers=as_("George")).status_code == 200
    r = c.post("/ui/team/assign", json={"items": [{"kind": "entity", "id": acme["id"]}], "assignee": "Tom", "note": "check the plan"}, headers=as_("Maria"))
    assert r.json() == {"assigned": 1, "assignee": "Tom"}
    assert c.post("/ui/team/assign", json={"items": [{"kind": "entity", "id": acme["id"]}], "assignee": "Nobody Known"}, headers=as_("Maria")).status_code == 400

    t = c.post("/ui/team/comments", json={"target_kind": "entity", "target_id": acme["id"], "body": "Is this the parent company? @[Tom] @Lena"}, headers=as_("Maria")).json()
    assert t["mentions"] == ["Tom", "Lena"]
    c.post("/ui/team/comments", json={"target_kind": "entity", "target_id": acme["id"], "body": "Yes, same one.", "thread_id": t["id"]}, headers=as_("Tom"))
    threads = c.get("/ui/team/comments", params={"target_id": acme["id"]}).json()
    assert len(threads) == 1 and [x["author"] for x in threads[0]["comments"]] == ["Maria", "Tom"] and not threads[0]["resolved"]
    marks = c.get("/ui/team/marks").json()
    assert marks[acme["id"]] == {"n": 2, "open": 1, "assignee": "Tom"} and marks[account["id"]]["owner"] == "Maria"

    tom = c.get("/ui/team/inbox", headers=as_("Tom")).json()
    assert [a["label"] for a in tom["assigned"]] == ["Acme Corp"] and tom["assigned"][0]["note"] == "check the plan"
    assert {n["kind"] for n in tom["notifications"]} == {"assign", "mention"} and tom["unread"] == 2
    assert c.post("/ui/team/pulse", json={"route": "#/inbox"}, headers=as_("Tom")).json()["unread"] == 2
    assert c.post("/ui/team/notifications/read", json={}, headers=as_("Tom")).json()["read"] == 2
    maria = c.get("/ui/team/inbox", headers=as_("Maria")).json()
    assert maria["owned"][0]["label"] == "account" and maria["owned"][0]["entities"] == 4 and maria["owned"][0]["facts"] > 0
    assert any(n["kind"] == "reply" and "Yes, same one." in n["text"] for n in maria["notifications"])
    assert maria["discussions"][0]["label"] == "Acme Corp" and maria["discussions"][0]["replies"] == 1

    # the owner hears about a change to their class by someone else; the assignee about a change to their item
    assert c.post("/ontology/ops", json={"ops": [{"op": "set_definition", "target": account["id"], "definition": "A paying organisation."}]}, headers=as_("George")).status_code == 200
    assert any(n["kind"] == "change" and "account" in n["text"] for n in c.get("/ui/team/inbox", headers=as_("Maria")).json()["notifications"])
    # reviewing the entity closes the assignment; resolving closes the thread
    c.post("/review/tags", json={"kind": "entity", "id": acme["id"], "review": "ACCEPTED"}, headers=as_("Tom"))
    assert c.get("/ui/team/inbox", headers=as_("Tom")).json()["assigned"] == []
    assert c.post(f"/ui/team/comments/{t['id']}/resolve", json={"resolved": True}, headers=as_("Lena")).status_code == 200
    d = c.get("/ui/team/discussions", params={"state": "open"}).json()
    assert d["items"] == [] and d["counts"] == {"resolved": 1}
    feed = c.get("/ui/team/activity").json()
    kinds = {e["kind"] for e in feed["items"]}
    assert {"edit", "comment", "assign", "owner", "resolve", "member"} <= kinds and "Maria" in feed["people"]
    assert all(e["actor"] == "Tom" for e in c.get("/ui/team/activity", params={"member": "Tom"}).json()["items"])
    people = {m["name"]: m for m in c.get("/ui/team/members").json()}
    assert people["Maria"]["owns"][0]["label"] == "account" and people["Tom"]["online"] and people["Tom"]["changes_7d"] >= 1


def test_the_queue_orders_by_doubt_impact_and_trouble(c):
    team(c)
    g = c.get("/ui/graph").json()
    account = next(x for x in g["classes"] if x["label"] == "account")
    # the fixed formula; the default order re-scores facts from verdicts and is covered in test_active.py
    q = c.get("/ui/team/queue", params={"limit": 200, "order": "classic"}, headers=as_("Tom")).json()
    scores = [i["score"] for i in q["items"]]
    assert scores == sorted(scores, reverse=True) and q["total"] == sum(q["facets"]["kind"].values()) and set(q["facets"]["kind"]) == {"fact", "entity", "class", "property"}
    for i in q["items"]:
        p = i["parts"]
        assert i["score"] == round(100 * (0.45 * p["uncertainty"] + 0.25 * p["impact"] + 0.30 * p["risk"])) and i["reasons"]
        assert ("fact" in i) == (i["kind"] == "fact")
    facts = [i for i in q["items"] if i["kind"] == "fact"]
    assert facts[0]["fact"]["evidence"] and facts[0]["fact"]["confidence"] <= facts[-1]["fact"]["confidence"]
    # mine: what I own or am assigned; reviewing an item takes it off the queue
    assert c.get("/ui/team/queue", params={"scope": "mine"}, headers=as_("Maria")).json()["total"] == 0
    c.post("/ui/team/owners", json={"target_id": account["id"], "owner": "Maria"}, headers=as_("George"))
    mine = c.get("/ui/team/queue", params={"scope": "mine", "limit": 200}, headers=as_("Maria")).json()
    assert mine["total"] > 0 and all(i["owner"] == "Maria" for i in mine["items"])
    first = mine["items"][0]
    c.post("/review/tags", json={"kind": first["kind"], "id": first["id"], "review": "ACCEPTED"}, headers=as_("Maria"))
    assert c.get("/ui/team/queue", params={"scope": "mine"}, headers=as_("Maria")).json()["total"] == mine["total"] - 1


def test_conflicts_in_the_data_are_found_and_settled(c):
    team(c)
    g = c.get("/ui/graph").json()
    acme = c.get("/ui/entities", params={"q": "acme"}).json()["items"][0]
    view = c.get(f"/ui/entities/{acme['id']}").json()
    seats = next(f for f in view["facts"] if not f["object"] and str(f["value"]) == "120")
    assert seats["property"]["cardinality"] == "one"
    assert c.get("/ui/team/conflicts").json()["values"] == []
    # a second current value for a property that holds one: written straight to the store, as a later agent run could
    st = c.app.state.team.st
    from ontosvc import store as S
    row = st.get(S.assertions, seats["id"])
    st.insert(S.assertions, **{**{k: v for k, v in row.items() if k not in ("id", "created_at")}, "value": "95", "value_norm": "95", "confidence": 0.6})
    plan = next(x for x in g["classes"] if x["label"] == "plan")
    dup = c.post("/ui/entities", json={"name": "Acme Corp.", "class_id": plan["id"]}, headers=as_("Tom")).json()
    con = c.get("/ui/team/conflicts").json()
    assert con["counts"]["values"] == 1 and [str(f["value"]) for f in con["values"][0]["facts"]] == ["120", "95"]
    assert con["values"][0]["facts"][0]["evidence"]
    assert any({p["a"]["id"], p["b"]["id"]} == {acme["id"], dup["id"]} for p in con["duplicates"])
    top = c.get("/ui/team/queue", params={"kind": "fact", "limit": 1}).json()["items"][0]
    assert "conflicts with another fact" in top["reasons"] and top["fact"]["subject"]["id"] == acme["id"]
    # keep one, reject the other; keep the two names apart
    keep, drop = con["values"][0]["facts"]
    c.post("/review/tags/bulk", json={"items": [{"kind": "fact", "id": keep["id"], "review": "ACCEPTED"}, {"kind": "fact", "id": drop["id"], "review": "REJECTED"}]}, headers=as_("Tom"))
    c.post("/ui/entities/not-duplicate", json={"a": acme["id"], "b": dup["id"]}, headers=as_("Tom"))
    con = c.get("/ui/team/conflicts").json()
    assert con["values"] == [] and not any({p["a"]["id"], p["b"]["id"]} == {acme["id"], dup["id"]} for p in con["duplicates"])


def test_a_proposal_is_discussed_voted_on_and_applied(c):
    team(c)
    g = c.get("/ui/graph").json()
    account = next(x for x in g["classes"] if x["label"] == "account")
    plan = next(x for x in g["classes"] if x["label"] == "plan")
    d = c.post("/ui/team/proposals/draft", json={"message": "rename plan to subscription plan"}, headers=as_("Lena")).json()
    assert d["ops"] == [{"op": "rename", "target": plan["id"], "label": "subscription plan"}] and d["lines"][0]["text"] == "Renamed “plan” to “subscription plan”"
    assert d["diff"]["changed"][0]["fields"]["label"] == {"from": "plan", "to": "subscription plan"} and d["impact"]["entities"] >= 1
    assert c.post("/ui/team/proposals/draft", json={"message": "rename nothing-like-this to x"}).json()["problems"]
    ops = d["ops"] + [{"op": "add_class", "label": "partner", "definition": "A company that resells our product.", "parent": "account"}]
    p = c.post("/ui/team/proposals", json={"title": "Clearer plan name, and partners", "rationale": "Sales asked.", "ops": ops}, headers=as_("Lena"))
    assert p.status_code == 201  # a viewer may propose
    pid = p.json()["id"]
    assert c.post("/ui/team/proposals", json={"title": "", "ops": ops}, headers=as_("Lena")).status_code == 400
    assert c.get("/ui/graph").json()["version"] == g["version"]  # nothing changed yet
    view = c.get(f"/ui/team/proposals/{pid}").json()
    assert view["status"] == "open" and [l["applies"] for l in view["preview"]["lines"]] == [True, True] and len(view["preview"]["diff"]["added"]) == 1
    assert view["ops"][1]["parent"] == account["id"] and view["ops"][1]["id"].startswith("cls_")  # label resolved, id fixed at proposal time
    assert any(n["kind"] == "proposal" for n in c.get("/ui/team/inbox", headers=as_("Maria")).json()["notifications"])
    assert c.get("/ui/team/inbox", headers=as_("Maria")).json()["proposals"][0]["id"] == pid

    assert c.post(f"/ui/team/proposals/{pid}/vote", json={"vote": "approve"}, headers=as_("Tom")).status_code == 200
    c.post(f"/ui/team/proposals/{pid}/vote", json={"vote": "changes"}, headers=as_("George"))
    c.post("/ui/team/comments", json={"target_kind": "proposal", "target_id": pid, "body": "Keep the old name as an alias."}, headers=as_("George"))
    row = c.get("/ui/team/proposals", params={"status": "open"}).json()[0]
    assert (row["approvals"], row["objections"], row["comments"], row["changes"]) == (1, 1, 1, 2)
    assert c.post(f"/ui/team/proposals/{pid}/apply", json={}, headers=as_("Tom")).status_code == 403  # a curator cannot apply
    assert c.post(f"/ui/team/proposals/{pid}/withdraw", json={}, headers=as_("Tom")).status_code == 403  # only its author can withdraw
    r = c.post(f"/ui/team/proposals/{pid}/apply", json={"note": "agreed in standup"}, headers=as_("Maria")).json()
    assert r["status"] == "applied" and r["applied"] == 2
    g2 = c.get("/ui/graph").json()
    renamed = next(x for x in g2["classes"] if x["id"] == plan["id"])
    assert g2["version"] == r["version"] != g["version"] and renamed["label"] == "subscription plan" and "plan" in renamed["aliases"] and renamed["locked"]
    assert any(x["label"] == "partner" and x["parent"] == account["id"] for x in g2["classes"])
    done = c.get(f"/ui/team/proposals/{pid}").json()
    assert done["status"] == "applied" and done["decided_by"] == "Maria" and done["version_after"] == r["version"]
    assert c.post(f"/ui/team/proposals/{pid}/apply", json={}, headers=as_("Maria")).status_code == 400
    assert any("applied your proposal" in n["text"] for n in c.get("/ui/team/inbox", headers=as_("Lena")).json()["notifications"])
    # it is an ordinary version: it shows in the comparison and can be undone like any other
    cmp_ = c.get("/ui/team/compare", params={"frm": g["version"], "to": r["version"]}).json()
    assert cmp_["summary"]["added"] == 1 and cmp_["summary"]["changed"] == 1 and cmp_["people"] == {"Maria": 2} and cmp_["changed"][0]["impact"]["entities"] >= 1
    whole = c.get("/ui/team/compare", params={"frm": "0.0.0"}).json()
    assert whole["summary"]["classes"][0] == 0 and whole["people"]["Agents"] > 0
    bad = c.post("/ui/team/proposals", json={"title": "Drop plans", "ops": [{"op": "deprecate", "target": plan["id"]}]}, headers=as_("Lena"))
    assert bad.status_code == 400 and "in_use" in bad.json()["detail"]  # a change that cannot apply is refused with the reason
    declined = c.post("/ui/team/proposals", json={"title": "Call accounts clients", "ops": [{"op": "rename", "target": account["id"], "label": "client org"}]}, headers=as_("Lena")).json()["id"]
    assert c.post(f"/ui/team/proposals/{declined}/decline", json={"note": "still needed"}, headers=as_("Maria")).json()["status"] == "declined"


def test_quality_views_glossary_and_exports(c):
    team(c)
    g = c.get("/ui/graph").json()
    account = next(x for x in g["classes"] if x["label"] == "account")
    facts = c.get("/ui/facts", params={"limit": 6, "sort": "confidence"}).json()["items"]
    c.post("/review/tags/bulk", json={"items": [{"kind": "fact", "id": f["id"], "review": "ACCEPTED"} for f in facts[:4]] +
                                      [{"kind": "fact", "id": f["id"], "review": "REJECTED"} for f in facts[4:]]}, headers=as_("Tom"))
    q = c.get("/ui/team/quality").json()
    h = q["headline"]
    assert h["checked"] == 6 and h["precision"] == round(4 / 6, 3) and h["facts_looked_at"] == 4 and h["owned"][0] == 0
    assert sum(b["kept"] for b in q["bands"]) == 4 and sum(b["wrong"] for b in q["bands"]) == 2
    assert sum(b["total"] for b in q["bands"]) == sum(b["kept"] + b["wrong"] + b["unreviewed"] for b in q["bands"])
    assert q["classes"][0]["label"] == "account" and sum(q["classes"][0]["entities"].values()) == 4
    assert len(q["throughput"]["days"]) == 14 and q["throughput"]["counts"][q["throughput"]["days"][-1]]["Tom"] >= 6
    assert any(p["precision"] is not None for p in q["properties"])
    gaps = {x["key"]: x["n"] for x in q["gaps"]}
    assert gaps["class_no_owner"] == len([x for x in g["classes"] if x["status"] == "accepted"]) and gaps["fact_no_source"] == 0

    v = c.post("/ui/team/views", json={"name": "Shaky facts", "view": "facts", "query": {"review": "UNREVIEWED", "conf": "low", "offset": 40, "q": ""}, "shared": True}, headers=as_("Tom")).json()
    mine = c.post("/ui/team/views", json={"name": "Private", "view": "entities", "query": {"q": "acme"}}, headers=as_("Tom")).json()
    seen = c.get("/ui/team/views", headers=as_("Lena")).json()
    assert [x["name"] for x in seen] == ["Shaky facts"] and seen[0]["query"] == {"review": "UNREVIEWED", "conf": "low"}
    assert c.delete(f"/ui/team/views/{v['id']}", headers=as_("Lena")).status_code == 403
    assert c.delete(f"/ui/team/views/{mine['id']}", headers=as_("Tom")).status_code == 200

    terms = c.get("/ui/team/glossary").json()
    assert [t["label"].lower() for t in terms] == sorted(t["label"].lower() for t in terms)
    acc = next(t for t in terms if t["id"] == account["id"])
    assert acc["kind"] == "class" and acc["uses"] == 4 and acc["context"] == "top-level class"
    md = c.get("/ui/team/export/glossary", params={"format": "md"})
    assert md.headers["content-disposition"] == 'attachment; filename="glossary.md"' and "## account" in md.text
    csv_ = c.get("/ui/team/export/facts", params={"format": "csv", "review": "REJECTED"}).text.strip().splitlines()
    assert csv_[0].startswith("subject,subject_class,property") and len(csv_) == 3  # header and the two rejected facts
    import json
    rows = [json.loads(x) for x in c.get("/ui/team/export/entities", params={"format": "jsonl", "class_id": account["id"]}).text.splitlines()]
    assert len(rows) == 4 and {"name", "class", "review", "facts", "assignee"} <= set(rows[0])
    assert c.get("/ui/team/export/nothing").status_code == 404 and c.get("/ui/team/export/facts", params={"format": "xml"}).status_code == 400
