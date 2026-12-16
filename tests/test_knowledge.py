"""Entity resolution beyond the name, contradiction handling and quote-backed summaries (no model call)."""
import pytest
from fastapi.testclient import TestClient

from ontosvc import contradiction as C
from ontosvc import resolution as R
from ontosvc import store as S
from ontosvc import summaries as M
from ontosvc.api import create_app
from ontosvc.backends.heuristic import HeuristicBackend
from ontosvc.config import Settings
from ontosvc.evals import knowledge as K
from ontosvc.service import Service
from ontosvc.store import Store


@pytest.fixture(scope="module")
def scenario():
    return K.run()


def test_every_gate_of_the_planted_scenario_passes(scenario):
    failed = [g for g in scenario["gates"] if not g["passed"]]
    assert not failed, failed
    m = scenario["metrics"]
    assert m["merges"] == 3 and m["suggestions"] == 2 and m["retired"] == 5 and m["asked"] == 2, m
    assert m["unsupported_dropped"] == 2


@pytest.mark.parametrize("a,b,low,high", [
    ("Acme Corp", "Acme Corporation", 0.95, 1.0), ("Acme, Inc.", "ACME", 0.95, 1.0),
    ("International Business Machines", "IBM", 0.85, 0.85), ("J. Smith", "John Smith", 0.85, 0.85),
    ("Juniper", "Juniper Labs", 0.8, 0.8), ("Juniper Labs", "Juniper Retail", 0.0, 0.0),
    ("John Smith", "Jane Smith", 0.0, 0.84), ("Summit", "Apex", 0.0, 0.0)])
def test_name_evidence(a, b, low, high):
    assert low <= R.name_evidence(a, b)[0] <= high
    assert R.name_evidence(a, b)[0] == R.name_evidence(b, a)[0]


def test_a_strong_name_with_no_shared_context_is_only_suggested_and_locked_pairs_are_never_merged():
    st, ids, _ = K.build()
    a, b = st.add_entity("c_acc", "Zephyr Corp", "agent"), st.add_entity("c_acc", "Zephyr Corporation", "agent")
    st.update(S.entities, S.entities.c.id.in_([ids["Acme Corp"], ids["Acme Corporation"]]), locked=True)
    R.Resolver(st).run()
    merged = {frozenset((m["source_id"], m["target_id"])) for m in st.rows(R.entity_merges)}
    asked = {frozenset(i["payload"]["pair"]) for i in st.rows(S.review_items, S.review_items.c.kind == "duplicate")}
    assert frozenset((a, b)) not in merged and frozenset((a, b)) in asked
    acme = frozenset((ids["Acme Corp"], ids["Acme Corporation"]))
    assert acme not in merged and acme in asked


def test_suggest_mode_never_merges():
    st, _, _ = K.build()
    out = R.Resolver(st, R.ResParams(auto_merge=False)).run()
    assert not out.get("merged") and out["suggested"] >= 5 and not st.rows(R.entity_merges)


def test_rule_wording():
    old = {"names": ["Slack"]}
    yes = ["We moved from Slack to Teams.", "They are on Teams now instead of Slack.", "Slack was replaced by Teams.",
           "They used to use Slack.", "We dropped Slack last quarter."]
    no = ["We also added Teams alongside Slack.", "We moved from Berlin to Paris and use Teams.", "Teams works well with Slackline."]
    for q in yes:
        assert C.rule_contradicts({"quotes": [q]}, old)[0] == "contradicts", q
    for q in no:
        assert C.rule_contradicts({"quotes": [q]}, old)[0] == "compatible", q


def test_model_mode_asks_only_when_the_wording_signals_a_change():
    class B:
        calls = 0

        def contradicts(self, new, old):
            B.calls += 1
            return ("contradicts", 0.9) if (new["value"], old["value"]) == ("Zendesk", "Jira") else ("compatible", 0.9)

    st, ids, _ = K.build()
    doc = st.insert(S.documents, source_ref="x", source_type="transcript", title="x", revision=1, body="", meta={}, status="extracted")
    for tool, date, quote in (("Jira", "2026-01-01", "Initech integrates with Jira."),
                              ("Zendesk", "2026-09-01", "Initech changed its ticketing tool and now integrates with Zendesk.")):
        aid = st.insert(S.assertions, subject_id=ids["Initech"], property_id="p_int", object_id=ids[tool], assertion_status="asserted",
                        confidence=0.9, status="committed", valid_from=date, origin="agent", locked=False, features={})
        st.add_evidence("assertion", aid, {"doc_id": doc, "start": 0, "end": len(quote), "quote": quote})
    assert not [l for l in C.links(st) if l["reason"] == "replacement" and l["detail"] == "model"]
    C.Contradictions(st, B(), "rules").run()
    assert B.calls == 0
    out = C.Contradictions(st, B(), "model").run()
    assert 0 < B.calls == out["model_calls"] <= 6  # only pairs whose newer fact carries change wording
    jira = next(a for a in st.rows(S.assertions, S.assertions.c.subject_id == ids["Initech"]) if a["object_id"] == ids["Jira"])
    assert jira["status"] == "superseded" and jira["valid_to"] == "2026-09-01"


def test_a_fact_is_current_again_when_the_fact_that_ended_it_is_removed():
    st, _, _ = K.build()
    C.Contradictions(st).run()
    l = C.links(st)[0]
    assert st.get(S.assertions, l["b_id"])["status"] == "superseded"
    assert C.on_facts_removed(st, [l["a_id"]]) == 1
    a = st.get(S.assertions, l["b_id"])
    assert a["status"] == "committed" and a["valid_to"] is None and not C.links(st, l["b_id"])


def test_summary_follows_the_facts_keeps_history_and_respects_a_persons_wording():
    st, ids, _ = K.build()
    sm = M.Summaries(st)
    assert sm.refresh()["written"] > 20 and not sm.refresh().get("written")
    g = ids["Globex"]
    v1 = sm.get(g)
    assert v1["version"] == 1 and not v1["stale"] and all(s["quotes"] and s["fact_ids"] for s in v1["sentences"])
    assert "Globex uses SSO and Sandbox." in v1["text"] and "Denied: Globex uses Sandbox and SSO." in v1["text"]
    C.Contradictions(st).run()
    assert sm.get(g)["stale"]  # the facts moved on and the read says so before any refresh
    sm.refresh()
    v2 = sm.get(g)
    assert v2["version"] == 2 and not v2["stale"] and "Earlier: Globex uses SSO (until 2026-05-01)." in v2["text"]
    assert "Earlier: Globex integrates with Slack (until 2026-06-01)." in v2["text"] and "Globex integrates with Teams" in v2["text"]
    assert "Denied earlier: Globex uses Sandbox (until 2026-03-10)." in v2["text"] and "Earlier: Globex uses Sandbox" not in v2["text"]
    assert [h["version"] for h in sm.history(g)] == [2, 1]
    mine = sm.write(g, "Globex is our reference customer in the Nordics.", "george")
    assert mine["locked"] and mine["origin"] == "human" and mine["version"] == 3
    sm.refresh(force=True)
    assert sm.get(g)["text"].startswith("Globex is our reference")  # never overwritten
    st.update(S.assertions, S.assertions.c.subject_id == g, confidence=0.5)  # not part of what a summary says
    assert not sm.get(g)["stale"]
    one = next(a for a in st.rows(S.assertions, S.assertions.c.subject_id == g, S.assertions.c.status == "committed"))
    st.set_tag("assertion", one["id"], "REJECTED", "george")
    sm.refresh()
    assert sm.get(g)["stale"] and sm.get(g)["version"] == 3
    back = sm.release(g, "george")
    assert back["version"] == 4 and not back["locked"] and not back["stale"] and back["origin"] == "agent"


CALLS = [
    ("call-1", "2026-02-01", "Agent: Hi. Dana: The account Acme Corp subscribes to the Summit plan. Agent: Acme Corp relies on the feature Audit Log. Dana: Acme Corp uses the integration Slack. Dana: Acme Corp has 40 seats."),
    ("call-2", "2026-02-10", "Agent: Hi. Omar: The account Borealis Ltd subscribes to the Apex plan. Agent: Borealis Ltd relies on the feature Audit Log. Omar: Borealis Ltd uses the integration Slack. Omar: Borealis Ltd has 12 seats."),
    ("call-3", "2026-03-01", "Agent: Hi. Lena: The account Cobalt Inc subscribes to the Summit plan. Agent: Cobalt Inc relies on the feature Bulk Export. Lena: Cobalt Inc uses the integration Teams. Lena: Cobalt Inc has 300 seats."),
    ("call-4", "2026-06-01", "Agent: Hi. Dana: The account Acme Corporation subscribes to the Summit plan. Agent: Acme Corporation relies on the feature Audit Log. Dana: Acme Corporation does not use the integration Slack. Dana: Acme Corporation uses the integration Teams."),
]


def test_the_whole_loop_over_http():
    svc = Service(Store(), HeuristicBackend(), Settings(database_url="sqlite://"))
    c = TestClient(create_app(svc))
    for ref, date, text in CALLS:
        text = text.replace(". ", ".\n").replace("Agent:", "\nAgent:")
        assert c.post("/documents", json={"format": "transcript_text", "content": text, "ref": ref, "meta": {"date": date}}).status_code == 201
    assert c.post("/runs/discovery", json={"wait": True}).json()["status"] == "done"
    pop = c.post("/runs/population", json={"wait": True}).json()
    assert pop["status"] == "done", pop
    k = pop["stats"]["knowledge"]
    assert k["resolution"] == {"suggested": 1} and k["summaries"]["written"] >= 8, k  # the passes ran as part of the run

    # the two spellings share a plan and a feature but differ on a single-valued property: suggested, not merged
    cand = c.get("/resolution/candidates").json()
    assert len(cand) == 1 and set(cand[0]["names"]) == {"Acme Corp", "Acme Corporation"} and cand[0]["decision"] == "suggest"
    assert cand[0]["shared_facts"] and cand[0]["vetoes"]
    q = c.get("/ui/queue", params={"kind": "duplicate"}).json()
    item = q["items"][0]
    assert q["facets"]["kind"]["duplicate"] == 1 and {p["name"] for p in item["detail"]["pair"]} == {"Acme Corp", "Acme Corporation"}
    assert any(i["kind"] == "duplicate" and i["detail"]["pair"] for i in c.get("/review/items").json())
    r = c.post(f"/review/items/{item['id']}/decision", json={"action": "accept", "reviewer": "george"}).json()
    assert r["status"] == "accepted" and r["merged"] and r["into"], r
    acme = c.get(f"/entities/{r['into']}").json()
    assert {acme["name"], *acme["aliases"]} == {"Acme Corp", "Acme Corporation"} and acme["review"] == "REVIEWED"

    # with the two joined, the later denial ends "uses Slack"; nothing is deleted
    out = c.post("/knowledge/run").json()
    assert out["contradiction"]["retired"] >= 1 and out["resolution"] == {}, out
    links = c.get("/contradictions", params={"entity_id": r["into"]}).json()
    slack = next(l for l in links if l["older"]["object"] == "Slack")
    assert slack["reason"] == "denial" and slack["ended_at"] == "2026-06-01" and slack["newer"]["assertion_status"] == "negated"
    facts = c.get(f"/entities/{r['into']}").json()["assertions"]
    old = next(a for a in facts if a["id"] == slack["b_id"])
    assert old["status"] == "superseded" and old["valid_to"] == "2026-06-01" and old["evidence"]
    assert c.get("/validate").json()["total"] == 0

    s = c.get(f"/entities/{r['into']}/summary").json()
    assert "(until 2026-06-01)" in s["text"] and "Teams" in s["text"] and not s["stale"] and s["proof_count"] >= 6
    assert all(x["quotes"] and x["proof_count"] >= 1 for x in s["sentences"])
    assert c.get(f"/entities/{r['into']}").json()["summary"]["text"] == s["text"]
    assert len(c.get(f"/entities/{r['into']}/summary/history").json()) >= 2

    # a person takes the retirement back: current again, locked, and not retired on the next run
    assert c.post(f"/contradictions/{slack['id']}/undo", json={"reviewer": "george"}).json() == {"reopened": slack["b_id"]}
    c.post("/knowledge/run")
    again = next(a for a in c.get(f"/entities/{r['into']}").json()["assertions"] if a["id"] == slack["b_id"])
    assert again["status"] == "committed" and again["valid_to"] is None and again["locked"]
    assert not [l for l in c.get("/contradictions").json() if l["b_id"] == slack["b_id"]]

    # and takes the merge back: both entities return with their own facts, and stay apart
    mg = c.get("/resolution/merges", params={"status": "applied"}).json()
    assert len(mg) == 1 and mg[0]["author_kind"] == "human"
    undone = c.post(f"/resolution/merges/{mg[0]['id']}/undo", json={"reviewer": "george"}).json()
    names = {e["name"] for e in c.get("/entities").json()}
    assert {"Acme Corp", "Acme Corporation"} <= names and undone["restored"]
    assert c.post("/knowledge/run").json()["resolution"] == {} and not c.get("/resolution/candidates").json()
    assert c.post(f"/resolution/merges/{mg[0]['id']}/undo", json={"reviewer": "george"}).status_code == 400

    # a person's own summary
    w = c.put(f"/entities/{r['into']}/summary", json={"text": "Our first customer.", "reviewer": "george"}).json()
    assert w["locked"] and w["text"] == "Our first customer."
    assert c.put(f"/entities/{r['into']}/summary", json={"text": " ", "reviewer": "george"}).status_code == 400
    assert c.post(f"/entities/{r['into']}/summary/release", json={"reviewer": "george"}).json()["origin"] == "agent"
    assert c.get("/entities/nope/summary").status_code == 404


def test_a_contradiction_item_can_be_accepted_with_a_date_or_rejected():
    st, ids, planted = K.build()
    svc = Service(st, HeuristicBackend(), Settings(database_url="sqlite://"))
    c = TestClient(create_app(svc))
    c.post("/knowledge/run", params={"only": "contradiction"})
    items = {i["detail"]["reason"]: i for i in c.get("/ui/queue", params={"kind": "contradiction"}).json()["items"]}
    assert set(items) == {"denial", "replacement"}
    rep = items["replacement"]  # the older fact was confirmed by a person, so the agent only proposed
    assert rep["detail"]["older"]["locked"] and rep["detail"]["valid_to"] == "2026-08-01" and "switched from Jira" in rep["detail"]["detail"]
    r = c.post(f"/review/items/{rep['id']}/decision", json={"action": "edit", "reviewer": "george", "edit": {"valid_to": "2026-07-15"}}).json()
    assert r["retired"] == rep["detail"]["older"]["id"] and r["valid_to"] == "2026-07-15"
    a = st.get(S.assertions, r["retired"])
    assert a["status"] == "superseded" and a["valid_to"] == "2026-07-15"
    den = items["denial"]
    assert c.post(f"/review/items/{den['id']}/decision", json={"action": "reject", "reviewer": "george"}).json()["kept"]
    assert c.post("/knowledge/run", params={"only": "contradiction"}).json()["contradiction"] == {}


def test_mcp_entity_carries_the_summary():
    pytest.importorskip("mcp")
    import asyncio
    import json

    from ontosvc.mcp_server import build_server

    st, ids, _ = K.build()
    svc = Service(st, HeuristicBackend(), Settings(database_url="sqlite://"))
    M.Summaries(st).refresh()
    server = build_server(svc)
    res = asyncio.run(server.call_tool("get_entity", {"entity_id": ids["Globex"]}))
    blocks = res[0] if isinstance(res, tuple) else getattr(res, "content", res)
    data = json.loads(blocks[0].text)
    assert data["summary"]["proof_count"] > 0 and data["summary"]["sentences"][0]["quotes"]


def test_the_passes_leave_the_gold_corpus_alone_and_cover_it_with_summaries():
    """The synthetic corpus has look-alike names of different things (Juniper Labs and Juniper Retail) and no real
    duplicates or retractions: nothing may be merged or retired there, and every sentence must cite a quote."""
    from ontosvc.evals import gold as G
    from ontosvc.evals import harness as H
    from ontosvc.knowledge import after_population

    res = H.run_end_to_end(H.Gold(G.generate("saas_support", n_calls=24, n_briefs=8)), HeuristicBackend, H.EvalConfig(split="test", bootstrap=5))
    st = res["_store"]
    before = [(a["id"], a["status"], a["valid_to"]) for a in st.rows(S.assertions)]
    out = after_population(st, HeuristicBackend())
    assert not out["resolution"].get("merged") and not out["contradiction"].get("retired"), out
    assert before == [(a["id"], a["status"], a["valid_to"]) for a in st.rows(S.assertions)]
    cur = st.rows(M.entity_summaries, M.entity_summaries.c.current == True)  # noqa: E712
    assert len(cur) > 30 and all(s["quotes"] and s["fact_ids"] for r in cur for s in r["sentences"])
    for r in cur[:10]:  # the quotes are the exact text of the sources
        for s in r["sentences"]:
            for q in s["quotes"]:
                assert st.get(S.documents, q["doc_id"])["body"][q["start"]:q["end"]] == q["quote"]
    assert st.count(S.assertions, S.assertions.c.status == "committed") > 0


def test_claude_backend_steps_against_a_fake_client(tmp_path):
    from test_claude_backend import FakeClient

    from ontosvc.backends.claude import ClaudeBackend, ClaudeConfig

    answers = {"Two facts about the same subject": {"verdict": "contradicts", "confidence": 0.9},
               "Write a short summary": {"sentences": [{"text": "Globex integrates with Teams.", "fact_ids": ["KEEP"]},
                                                       {"text": "Globex is about to churn.", "fact_ids": []}]}}
    client = FakeClient(answers)
    be = ClaudeBackend(ClaudeConfig(budget_usd=1.0, state_dir=str(tmp_path)), client=client)
    assert be.contradicts({"subject": "Globex", "property": "integrates with", "value": "Teams", "quotes": ["We moved to Teams."]},
                          {"subject": "Globex", "property": "integrates with", "value": "Slack", "quotes": []}) == ("contradicts", 0.9)
    assert client.messages.calls[0]["model"] == "claude-haiku-5-5"
    st, ids, _ = K.build()
    sm = M.Summaries(st, be, "model")
    facts = sm._facts(ids["Globex"], sm._context())
    answers["Write a short summary"]["sentences"][0]["fact_ids"] = [facts[0]["id"]]
    built = sm.build({"name": "Globex", "class": "account"}, facts)
    assert [s["text"] for s in built["sentences"]] == ["Globex integrates with Teams."] and built["dropped"] == 1
    assert built["sentences"][0]["quotes"] and be.usage.calls == 2
