"""The /ui routes behind the workbench: joined reads, filters, and the writes the core API does not have."""
from fastapi.testclient import TestClient

from ontosvc.api import create_app
from ontosvc.backends.heuristic import HeuristicBackend
from ontosvc.config import Settings
from ontosvc.service import Service
from ontosvc.store import Store

from test_api import CALLS


def loaded():
    svc = Service(Store(), HeuristicBackend(), Settings(database_url="sqlite://"))
    c = TestClient(create_app(svc))
    for ref, text in CALLS:
        text = text.replace(". ", ".\n").replace("Agent:", "\nAgent:")
        assert c.post("/documents", json={"format": "transcript_text", "content": text, "ref": ref, "meta": {"date": "2026-05-01"}}).status_code == 201
    assert c.post("/runs/discovery", json={"wait": True}).json()["status"] == "done"
    assert c.post("/runs/population", json={"wait": True}).json()["status"] == "done"
    return c


def test_ui_is_served_with_its_assets():
    c = loaded()
    assert "Ontology workbench" in c.get("/").text
    for path in ("/app/app.css", "/app/js/main.js", "/app/vendor/htm-preact.js", "/app/fonts/newsreader-latin-opsz-normal.woff2", "/classic"):
        assert c.get(path).status_code == 200, path


def test_reads_join_labels_counts_and_evidence():
    c = loaded()
    g = c.get("/ui/graph").json()
    account = next(x for x in g["classes"] if x["label"] == "account")
    assert account["instances"] == 4 and account["review"] == "UNREVIEWED"
    sub = next(p for p in g["properties"] if p["kind"] == "object" and p["domain"] == account["id"] and p["facts"] >= 4)
    assert sub["domain_label"] == "account" and sub["range_label"]

    el = c.get(f"/ui/elements/{account['id']}").json()
    assert el["kind"] == "class" and el["instance_count"] == 4 and el["properties"] and el["history"] and el["evidence"]
    assert c.get(f"/ui/elements/{sub['id']}").json()["fact_count"] == sub["facts"]
    assert c.get("/ui/elements/nope").status_code == 404

    ents = c.get("/ui/entities", params={"class_id": account["id"], "sort": "facts"}).json()
    assert ents["total"] == 4 and ents["facets"]["review"] == {"UNREVIEWED": 4} and ents["items"][0]["facts"] >= 2
    acme = c.get("/ui/entities", params={"q": "acme"}).json()["items"][0]
    view = c.get(f"/ui/entities/{acme['id']}").json()
    assert view["class_path"][-1]["label"] == "account" and view["documents"] and view["facts"]
    assert all(f["evidence"] and f["evidence"][0]["doc_title"] is not None for f in view["facts"] if f["origin"] == "agent")

    facts = c.get("/ui/facts", params={"property_id": sub["id"]}).json()
    assert facts["total"] == sub["facts"] and facts["items"][0]["subject"]["class"] == "account"
    assert c.get("/ui/facts", params={"q": "summit"}).json()["total"] >= 2
    assert c.get("/ui/facts", params={"review": "ACCEPTED"}).json()["total"] == 0
    assert c.get("/ui/facts", params={"min_conf": 0.0, "max_conf": 0.01}).json()["total"] == 0

    doc = c.get("/ui/documents", params={"q": "Borealis"}).json()["items"][0]
    assert "Borealis" in doc["snippet"] and doc["facts"] >= 1
    d = c.get(f"/ui/documents/{doc['id']}").json()
    for span in d["evidence"]:  # every highlight points at real text and at facts the page was given
        assert d["body"][span["start"]:span["end"]].strip() and all(f in d["facts"] for f in span["facts"])
    assert all(d["body"][m["start"]:m["end"]] for m in d["mentions"])

    s = c.get("/ui/search", params={"q": "acme"}).json()
    assert s["entities"][0]["label"] == "Acme Corp" and s["facts"] and s["documents"]
    assert c.get("/ui/search", params={"q": "account"}).json()["classes"][0]["label"] == "account"
    assert c.get("/ui/summary").json()["counts"]["documents"] == 4


def test_fix_merge_rename_and_history():
    c = loaded()
    g = c.get("/ui/graph").json()
    acme = c.get("/ui/entities", params={"q": "acme"}).json()["items"][0]
    seats = next(f for f in c.get(f"/ui/entities/{acme['id']}").json()["facts"] if not f["object"] and str(f["value"]) == "120")

    # correct a value: the old fact is kept as rejected, the new one is a person's and keeps the evidence
    r = c.post(f"/ui/facts/{seats['id']}/edit", json={"edit": {"value": "150"}, "reason": "wrong_value", "reviewer": "george"})
    assert r.status_code == 200, r.text
    new = c.get(f"/ui/facts/{r.json()['assertion_id']}").json()
    assert new["review"] == "REVIEWED" and new["origin"] == "human" and str(new["value"]) == "150" and new["evidence"]
    assert c.get(f"/ui/facts/{seats['id']}").json()["review"] == "REJECTED"
    assert c.post(f"/ui/facts/{seats['id']}/edit", json={"edit": {"value": "1"}}).status_code == 400  # already rejected

    # rename: the old name stays as an alias and keeps resolving here
    assert c.patch(f"/ui/entities/{acme['id']}", json={"name": "Acme Corporation", "reviewer": "george"}).json()["changed"]
    view = c.get(f"/ui/entities/{acme['id']}").json()
    assert view["name"] == "Acme Corporation" and "Acme Corp" in view["aliases"] and view["review"] == "REVIEWED" and view["locked"]
    assert c.get("/ui/entities", params={"q": "acme corp"}).json()["total"] == 1

    # merge: facts move, the merged id redirects
    others = [e for e in c.get("/ui/entities", params={"class_id": view["class_id"]}).json()["items"] if e["id"] != acme["id"]]
    r = c.post("/ui/entities/merge", json={"target": acme["id"], "sources": [others[0]["id"]], "reviewer": "george"})
    assert r.json()["merged"] == [others[0]["id"]]
    assert c.get(f"/ui/entities/{others[0]['id']}").json()["id"] == acme["id"]
    assert others[0]["name"] in c.get(f"/ui/entities/{acme['id']}").json()["aliases"]

    # keep two apart, change a class in bulk, add an entity and a fact by hand
    assert c.post("/ui/entities/not-duplicate", json={"a": others[1]["id"], "b": others[2]["id"]}).status_code == 200
    plan = next(x for x in g["classes"] if x["label"] == "plan")
    assert c.post("/ui/entities/retype", json={"ids": [others[2]["id"]], "class_id": plan["id"]}).json()["retyped"] == 1
    assert c.get(f"/ui/entities/{others[2]['id']}").json()["class"] == "plan"
    new_ent = c.post("/ui/entities", json={"name": "Zenith", "class_id": plan["id"], "reviewer": "george"})
    assert new_ent.status_code == 201
    assert c.post("/ui/entities", json={"name": "zenith", "class_id": plan["id"]}).status_code == 400
    sub = next(p for p in g["properties"] if p["kind"] == "object" and p["range"] == plan["id"])
    added = c.post("/ui/facts", json={"subject_id": acme["id"], "property_id": sub["id"], "object_id": new_ent.json()["id"], "reviewer": "george"})
    assert added.status_code == 201 and c.get(f"/ui/facts/{added.json()['assertion_id']}").json()["object"]["name"] == "Zenith"
    assert c.post("/ui/facts", json={"subject_id": acme["id"], "property_id": sub["id"]}).status_code == 400

    # everything a person did is in the log, in plain words, and has become guidance for the agents
    log = c.get("/ui/history", params={"humans_only": True}).json()["items"]
    text = " ".join(e["text"] for grp in log for e in grp["entries"])
    assert all(grp["author"] == "george" or grp["author"] == "reviewer" for grp in log)
    assert "Renamed entity “Acme Corp” to “Acme Corporation”" in text and "Merged entity" in text and "Corrected a fact" in text
    rules = c.get("/ui/rules").json()
    assert any("always means" in r["text"] for r in rules) and all(r["text"] for r in rules)

    cs = c.get("/ui/changesets").json()[-1]
    ops = c.get(f"/ui/changesets/{cs['id']}").json()["ops"]
    assert any(o["text"] == "Added class “account”" and o["evidence"] for o in ops)
    v = c.get("/ui/versions").json()
    assert v[-1]["version"] == "0.1.0" and v[-1]["previous"] == "0.0.0" and v[-1]["kind"] == "discovery"
    q = c.get("/ui/queue").json()
    assert q["total"] == sum(q["facets"]["kind"].values()) and all("fact" in i or i["kind"] in ("retype", "lock_conflict") for i in q["items"])


def test_instance_graph_is_a_bounded_slice_with_evidence_behind_every_link():
    c = loaded()
    g = c.get("/ui/instances/graph").json()
    ids = {n["id"] for n in g["nodes"]}
    assert g["nodes"] and g["edges"] and not g["truncated"] and g["total"]["nodes"] == len(ids)
    assert all(e["source"] in ids and e["target"] in ids and e["count"] >= 1 and e["label"] for e in g["edges"])
    assert all(n["more"] == 0 and n["class"] for n in g["nodes"])
    deg = {n["id"]: n["degree"] for n in g["nodes"]}
    hub = max(deg, key=deg.get)
    assert g["nodes"][0]["degree"] == deg[hub]  # most connected first

    # a cap keeps the best connected and says what was left out
    small = c.get("/ui/instances/graph", params={"limit": 4}).json()
    assert len(small["nodes"]) == 4 and small["truncated"] and any(n["more"] for n in small["nodes"])
    kept = {n["id"] for n in small["nodes"]}
    assert all(e["source"] in kept and e["target"] in kept for e in small["edges"])

    # a focus gives the neighbourhood: one step, then two
    one = c.get("/ui/instances/graph", params={"focus": hub}).json()
    near = {n["id"] for n in one["nodes"]}
    assert one["focus"][0]["id"] == hub and len(near) == deg[hub] + 1 and next(n for n in one["nodes"] if n["id"] == hub)["focus"]
    two = c.get("/ui/instances/graph", params={"focus": hub, "depth": 2}).json()
    assert near <= {n["id"] for n in two["nodes"]} and len(two["nodes"]) >= len(near)

    # filters: by relation, by class, hiding a node
    prop = g["facets"]["property"][0]
    only = c.get("/ui/instances/graph", params={"property_id": prop["id"]}).json()
    assert only["edges"] and {e["property_id"] for e in only["edges"]} == {prop["id"]} and only["total"]["edges"] <= g["total"]["edges"]
    cls = g["facets"]["class"][0]["id"]
    assert {n["class_id"] for n in c.get("/ui/instances/graph", params={"class_id": cls}).json()["nodes"]} <= {cls}
    other = next(i for i in near if i != hub)
    assert other not in {n["id"] for n in c.get("/ui/instances/graph", params={"focus": hub, "hide": other}).json()["nodes"]}
    assert c.get("/ui/instances/graph", params={"min_conf": 1.01}).json()["nodes"] == []

    # the facts behind a link come with the words they were read from
    e = g["edges"][0]
    facts = c.get("/ui/instances/facts", params={"ids": ",".join(e["facts"])}).json()
    assert len(facts) == len(e["facts"]) and all(f["subject"]["id"] == e["source"] and f["object"]["id"] == e["target"] for f in facts)
    assert any(f["evidence"] and f["evidence"][0]["quote"] for f in facts)
