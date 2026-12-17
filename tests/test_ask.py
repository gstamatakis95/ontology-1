"""Ask the graph: reading the time of a question, answering at a point on both axes, citations, and the model writer's guard."""
import datetime as dt
import re

import pytest
from fastapi.testclient import TestClient

from ontosvc import asktime
from ontosvc import store as S
from ontosvc.api import create_app
from ontosvc.ask import ask, suggestions, writer
from ontosvc.evals.replay import read_dated
from ontosvc.service import Service

TODAY = dt.date(2026, 12, 17)


@pytest.fixture(scope="module")
def svc():
    s = Service(S.Store("sqlite://"))
    read_dated(s)  # 80 dated calls, each learned the day after it took place
    return s


def A(svc, q, **kw):
    return ask(svc, q, today=TODAY, **kw)


# ---- the time of a question ---------------------------------------------------------------------------------
@pytest.mark.parametrize("q, valid, known", [
    ("Which plan was Acme on in March?", {"from": "2026-03-01", "to": "2026-04-01"}, None),
    ("Which plan was Acme on last March?", {"from": "2026-03-01", "to": "2026-04-01"}, None),
    ("Which plan was Acme on in January 2025?", {"from": "2025-01-01", "to": "2025-02-01"}, None),
    ("How many seats did Acme have on 1 March 2026?", {"at": "2026-03-01"}, None),
    ("How many seats did Acme have on March 3rd, 2026?", {"at": "2026-03-03"}, None),
    ("seats on 2026-03-01", {"at": "2026-03-01"}, None),
    ("What was Acme's plan at the end of Q2?", {"at": "2026-06-30"}, None),
    ("What was Acme's plan before June 2026?", {"at": "2026-05-31"}, None),
    ("What was Acme's plan two weeks ago?", {"at": "2026-12-03"}, None),
    ("What was Acme's plan yesterday?", {"at": "2026-12-16"}, None),
    ("What did we believe last March about Acme's plan?", None, "2026-03-31T23:59:59.999999+00:00"),
    ("What did we know on 1 April 2026?", None, "2026-04-01T23:59:59.999999+00:00"),
    ("What did the system say in Q1 about Acme?", None, "2026-03-31T23:59:59.999999+00:00"),
    ("In April, what did we believe Acme's plan was in February?", {"from": "2026-02-01", "to": "2026-03-01"}, "2026-04-30T23:59:59.999999+00:00"),
    ("Acme may upgrade, which plan is it on?", None, None),
])
def test_time_expressions_land_on_the_right_axis(q, valid, known):
    t = asktime.read(q, TODAY)
    got_v = {k: t["valid"][k] for k in ("at", "from", "to") if t["valid"] and t["valid"].get(k)} or None
    assert got_v == valid
    assert (t["known"] or {}).get("at") == known


def test_intents_and_explicit_now():
    assert asktime.read("What did we learn since June 2026?", TODAY)["intent"] == "changes"
    assert asktime.read("What did we learn since June 2026?", TODAY)["known"]["from"].startswith("2026-06-01")
    assert asktime.read("How did Acme's seat count change over time?", TODAY)["intent"] == "history"
    assert asktime.read("Which plan is Acme on today?", TODAY)["valid"]["now"] is True


# ---- answers ------------------------------------------------------------------------------------------------
def cited(a):
    return {int(n) for n in re.findall(r"\[(\d+)\]", a["answer"] + " " + ((a["compare"] or {}).get("text") or ""))}


def test_now_then_and_the_comparison_with_today(svc):
    now = A(svc, "which plan is juniper retail on")
    assert now["status"] == "answered" and "**Summit**" in now["answer"] and now["compare"] is None
    assert [e["name"] for e in now["interpretation"]["entities"]] == ["Juniper Retail"]
    assert [p["id"] for p in now["interpretation"]["properties"]] == ["subscribesTo"]  # "plan" names the property through its range class
    then = A(svc, "Which plan was Juniper Retail on in March?")
    assert "**Apex**" in then["answer"] and "Summit" not in then["answer"]
    day = A(svc, "How many seats did Juniper Retail have on 1 March 2026?")
    assert "**96**" in day["answer"] and "**112**" in day["compare"]["text"] and not day["compare"]["same"]
    assert [c["role"] for c in day["citations"]] == ["answer", "today"]
    assert day["timeline"]["at"] == "2026-03-01" and [b["cited"] for b in day["timeline"]["lanes"][0]["bars"]] == [True, False]


def test_every_statement_is_cited_and_every_citation_has_its_quotes(svc):
    for q in ("Which plan was Juniper Retail on in March?", "What do we know about Juniper Retail?", "Who subscribes to Summit?",
              "What is the history of what Juniper Retail subscribes to?", "What did we learn in March?"):
        a = A(svc, q)
        assert a["status"] == "answered", q
        assert cited(a) == {c["n"] for c in a["citations"]}, q   # no number without a fact, no fact without a number
        for line in a["answer"].split("\n"):
            if line.startswith("- "):
                assert re.search(r"\[\d+\]", line), line
        for c in a["citations"]:
            assert c["evidence"] and all(e["quote"] and e["doc_id"] and e["end"] > e["start"] for e in c["evidence"])
            assert c["learned_at"] < "2026-10"  # when it was learned, on the transaction axis, not when the row was written
        assert a["cost_usd"] == 0 and a["writer"] == "rules"


def test_what_we_believed_differs_from_what_we_know(svc):
    a = A(svc, "What did we believe on 1 April 2026 about Juniper Retail's plan?")
    i = a["interpretation"]
    assert i["known"]["at"].startswith("2026-04-01T23:59:59") and i["valid"]["at"] == "2026-04-01"
    assert "As known on 1 Apr 2026" in a["answer"] and "**Apex**" in a["answer"] and "**Summit**" in a["compare"]["text"]
    # the call about Custom Roles was an old recording found in September: in March nothing was known of it
    b = A(svc, "What did we believe last March about what Juniper Retail uses?")
    assert b["status"] == "partial" and "Custom Roles" not in b["answer"] and "Custom Roles" in b["compare"]["text"]
    c = A(svc, "What did we believe in 2025 about Juniper Retail?")
    assert c["status"] == "none" and "Nothing was on record yet" in c["answer"] and not c["citations"]


def test_history_changes_counts_filters_denials(svc):
    h = A(svc, "What is the history of what Juniper Retail subscribes to?")
    assert [c["value"] for c in h["citations"]] == ["Apex", "Launch", "Summit"] and len(h["timeline"]["lanes"][0]["bars"]) == 3
    ch = A(svc, "What changed about Juniper Retail since June 2026?")
    assert ch["interpretation"]["intent"] == "changes" and "seat count" in ch["answer"] and "Custom Roles" in ch["answer"]
    n = A(svc, "How many accounts are on Summit?")
    assert n["answer"].startswith("**2** accounts") and {c["subject"]["name"] for c in n["citations"]} == {"Juniper Retail", "Juniper Labs"}
    f = A(svc, "Which accounts have more than 500 seats?")
    assert sorted(c["value"] for c in f["citations"]) == ["690", "849"]
    d = A(svc, "Does Juniper Retail use Custom Roles?")
    assert d["answer"].startswith("No. ") and d["citations"][0]["stance"] == "negated"
    ls = A(svc, "list the plans")
    assert "**4** plans" in ls["answer"] and len(ls["interpretation"]["entity_list"]) == 4


def test_unknown_ambiguous_misspelt_and_follow_ups(svc):
    none = A(svc, "who is the ceo of acme")
    assert none["status"] == "none" and not none["citations"] and none["answer"].startswith("No fact on record answers this")
    amb = A(svc, "What do we know about Juniper?")
    assert amb["status"] == "ambiguous" and [o["name"] for o in amb["ambiguous"][0]["options"]] == ["Juniper Labs", "Juniper Retail"]
    typo = A(svc, "What do we know about Junipr Retail?")
    assert typo["status"] == "answered" and typo["notes"][0] == "Read “Junipr Retail” as Juniper Retail."
    first = A(svc, "Which plan is Juniper Retail on?")
    ctx = first["context"]
    nxt = A(svc, "and in March?", ctx_entities=ctx["entity_ids"], ctx_properties=ctx["property_ids"])
    assert nxt["interpretation"]["carried"] and "**Apex**" in nxt["answer"]
    other = A(svc, "who is the ceo of acme", ctx_entities=ctx["entity_ids"], ctx_properties=ctx["property_ids"])
    assert other["status"] == "none"  # a new subject is not answered with the old one
    for q in first["followups"]:  # every suggested next question has an answer
        assert A(svc, q)["status"] in ("answered", "partial"), q
    with pytest.raises(ValueError):
        A(svc, "  ")


def test_scope_set_by_hand_beats_the_question_and_the_time_bar_is_only_a_default(svc):
    q = "Which plan was Juniper Retail on in March?"
    assert "**Summit**" in A(svc, q, world="now")["answer"]
    assert "**Launch**" in A(svc, q, world="2026-04-30")["answer"]
    bar = A(svc, "Which plan is Juniper Retail on?", valid_at="2026-03-10")
    assert bar["interpretation"]["valid"]["source"] == "time bar" and "**Apex**" in bar["answer"]
    assert "**Apex**" in A(svc, q, valid_at="2026-08-01")["answer"]  # the question's own time wins over the bar
    k = A(svc, "Which plan is Juniper Retail on?", known_at="2026-04-01")
    assert k["interpretation"]["known"]["source"] == "you" and "**Apex**" in k["answer"]


def test_starter_questions_all_have_answers(svc):
    s = suggestions(svc)
    groups = [x["group"] for x in s["questions"]]
    assert "What we believed then" in groups and "A day in the world" in groups and len(groups) >= 6
    for x in s["questions"]:
        a = ask(svc, x["q"])
        assert a["status"] == "answered" and a["citations"], x["q"]


# ---- the model only words what the rules retrieved --------------------------------------------------------------
class FakeBackend:
    """Stands in for the Claude backend: same surface as far as ask.py uses it."""
    name = "fake"

    def __init__(self, reply):
        from types import SimpleNamespace

        self.reply, self.seen = reply, []
        self.cfg = SimpleNamespace(models={}, effort={}, budget_usd=1.0)
        self.ledger = SimpleNamespace(spent=0.0)

    def _call(self, step, system, user, sample=0):
        self.seen.append((step, system, user))
        self.ledger.spent += 0.0004
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def test_model_wording_is_kept_only_when_it_cites_the_given_facts(svc, monkeypatch):
    pytest.importorskip("anthropic")
    q = "How many seats did Juniper Retail have on 1 March 2026?"
    good = FakeBackend({"answer": "On 1 March 2026 Juniper Retail had **96** seats [1]. Today it has 112 [2].", "enough": True})
    monkeypatch.setattr(svc, "backend", good)
    a = A(svc, q, mode="claude")
    assert a["writer"] == "claude" and a["answer"].startswith("On 1 March 2026") and a["cost_usd"] == pytest.approx(0.0004)
    step, system, user = good.seen[0]
    assert step == "answer" and "[1] Juniper Retail | seat count | 96 | held from 8 Feb 2026 until 5 Jun 2026" in user and "today" in user and "Use only the numbers given" in system
    assert writer(svc).cfg.models["answer"] == "claude-haiku-5-5"
    for bad in ({"answer": "It had 96 seats [7].", "enough": True}, {"answer": "It had 96 seats.", "enough": True}, None, RuntimeError("budget $1.00 reached")):
        monkeypatch.setattr(svc, "backend", FakeBackend(bad))
        b = A(svc, q, mode="claude")
        assert b["writer"] == "rules" and "**96**" in b["answer"] and b["writer_note"]
    monkeypatch.setattr(svc, "backend", FakeBackend({"answer": "x [1]", "enough": True}))
    assert A(svc, "who is the ceo of acme", mode="claude")["writer"] == "rules"  # nothing retrieved: the model is not asked
    part = FakeBackend({"answer": "x [1]", "enough": True})
    monkeypatch.setattr(svc, "backend", part)
    p = A(svc, "What did we believe on 1 April 2026 about what Juniper Retail uses?", mode="claude")
    assert p["status"] == "partial" and p["writer"] == "rules" and not part.seen  # nothing fits: rules keep the answer


# ---- over HTTP -----------------------------------------------------------------------------------------------------
def test_routes(svc):
    c = TestClient(create_app(svc))
    r = c.get("/ask", params={"q": "Which plan was Juniper Retail on in March?"})
    assert r.status_code == 200 and "**Apex**" in r.json()["answer"] and r.json()["stats"]["engine"] == "in-process"
    # with the time bar set, every GET carries valid_at / tx_at: the chat reads them as the default point
    r = c.get("/ask", params={"q": "Which plan is Juniper Retail on?", "valid_at": "2026-03-10", "tx_at": "2026-04-01T00:00:00Z"})
    j = r.json()
    assert "**Apex**" in j["answer"] and j["interpretation"]["known"]["source"] == "time bar"
    r = c.get("/ask", params={"q": "Which plan is Juniper Retail on?", "valid_at": "2026-03-10", "world": "now", "known": "now"})
    assert "**Summit**" in r.json()["answer"]
    assert c.get("/ask", params={"q": ""}).status_code == 400 and c.get("/ask", params={"q": "x", "mode": "gpt"}).status_code == 400
    s = c.get("/ask/suggest").json()
    assert s["questions"] and s["writer"]["available"] is False
    a = c.get("/ask", params={"q": "Which plan is Juniper Retail on?", "mode": "claude"}).json()
    assert a["writer"] == "rules" and "No model is configured" in a["writer_note"]


# ---- on Elasticsearch: the same answers as from the database ----------------------------------------------------------
@pytest.mark.skipif(not __import__("os").environ.get("ONTOSVC_TEST_ES_URL"), reason="set ONTOSVC_TEST_ES_URL to run")
def test_answers_from_elasticsearch_equal_answers_from_the_database(svc):
    import os
    import uuid

    from ontosvc.config import Settings

    os.environ["ONTOSVC_ES_PREFIX"] = f"t{uuid.uuid4().hex[:8]}"
    os.environ["ONTOSVC_ASOF_WAIT_MS"] = "60000"  # answer past points from their read models, not from the fallback
    es = Service(svc.store, svc.backend, Settings(database_url="sqlite://", es_url=os.environ["ONTOSVC_TEST_ES_URL"]))
    es.search.ensure()
    try:
        for q in ("Which plan is Juniper Retail on?", "Which plan was Juniper Retail on in March?", "How many seats did Juniper Retail have on 1 March 2026?",
                  "What did we believe on 1 April 2026 about Juniper Retail's plan?", "What is the history of what Juniper Retail subscribes to?",
                  "Who subscribes to Summit?", "Which accounts have more than 500 seats?", "What did we learn in March?", "who is the ceo of acme"):
            a, b = A(svc, q), A(es, q)
            assert b["stats"]["engine"] == "elasticsearch"
            assert (a["status"], a["answer"], (a["compare"] or {}).get("text")) == (b["status"], b["answer"], (b["compare"] or {}).get("text")), q
            assert [(c["id"], len(c["evidence"]), c.get("learned_at")) for c in a["citations"]] == [(c["id"], len(c["evidence"]), c.get("learned_at")) for c in b["citations"]], q
    finally:
        es.search.es.drop_all()


def test_a_question_with_two_conditions_says_which_one_it_left_out(svc):
    a = A(svc, "Which accounts on Scale use Audit Log?")
    assert all(c["value"] == "Audit Log" for c in a["citations"]) and any(n.startswith("Scale was recognised") for n in a["notes"])
