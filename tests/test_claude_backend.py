"""The Claude backend against a fake client: request shape, caching, spend cap, refusal handling."""
import json
from types import SimpleNamespace

import pytest

from ontosvc.backends.base import BudgetExceeded, ConceptCard, RawFact, SchemaView
from ontosvc.backends.claude import ClaudeBackend, ClaudeConfig
from ontosvc.ingest import Chunk


class FakeMessages:
    def __init__(self, answers, stop_reason="end_turn"):
        self.answers, self.calls, self.stop_reason = answers, [], stop_reason

    def create(self, **kw):
        self.calls.append(kw)
        step = next(k for k, v in self.answers.items() if k in kw["system"][0]["text"])
        usage = SimpleNamespace(input_tokens=1000, output_tokens=200, cache_read_input_tokens=0, cache_creation_input_tokens=0)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(self.answers[step]))],
                               stop_reason=self.stop_reason, usage=usage)


class FakeClient:
    def __init__(self, answers, stop_reason="end_turn"):
        self.messages = FakeMessages(answers, stop_reason)
        self.beta = SimpleNamespace(messages=self.messages)


TEXT = "Dana: We are on the Summit plan. Sam: Acme Corp is not on the Apex plan."
ANSWERS = {
    "You extract knowledge": {
        "mentions": [{"text": "Acme Corp", "type": "account"}, {"text": "Summit", "type": "plan"}],
        "facts": [
            {"subject": "Acme Corp", "subject_type": "account", "predicate": "subscribes to", "object": "Summit",
             "object_type": "plan", "value": "", "datatype": "", "status": "asserted", "quote": "We are on the Summit plan.",
             "speaker": "Dana", "confidence": 0.9},
            {"subject": "Acme Corp", "subject_type": "account", "predicate": "subscribes to", "object": "Zenith",
             "object_type": "plan", "value": "", "datatype": "", "status": "asserted", "quote": "This sentence is not in the text.",
             "speaker": "", "confidence": 0.9}],
        "hints": []},
    "Two candidate ontology elements": {"verdict": "same", "confidence": 0.93},
    "Check one extracted fact": {"supported": True, "confidence": 0.88},
}


def backend(tmp_path, budget=1.0, answers=ANSWERS, stop="end_turn"):
    client = FakeClient(answers, stop)
    return ClaudeBackend(ClaudeConfig(budget_usd=budget, state_dir=str(tmp_path)), client=client), client


def chunk():
    return Chunk(id="c1", doc_id="d1", idx=0, start=0, end=len(TEXT), text=TEXT)


def test_extract_keeps_only_verbatim_quotes_and_locates_spans(tmp_path):
    be, client = backend(tmp_path)
    ex = be.extract(chunk(), SchemaView(), {})
    assert [f.object for f in ex.facts] == ["Summit"]  # the fact with an invented quote is dropped
    f = ex.facts[0]
    assert TEXT[f.start:f.end] == "We are on the Summit plan."
    assert {m.text for m in ex.mentions} == {"Acme Corp", "Summit"}
    call = client.messages.calls[0]
    assert call["model"] == "claude-haiku-5-5"
    assert call["output_config"]["format"]["type"] == "json_schema"
    assert "temperature" not in call and "thinking" not in call and "tool_choice" not in call
    assert "fallbacks" not in call  # Haiku has no server-side fallback


def test_schema_steps_use_opus_with_refusal_fallback(tmp_path):
    be, client = backend(tmp_path)
    assert be.same_concept(ConceptCard(label="client"), ConceptCard(label="customer")) == ("same", 0.93)
    call = client.messages.calls[-1]
    assert call["model"] == "claude-opus-5-5" and call["fallbacks"] == "default"
    assert call["betas"] == ["server-side-fallback-2026-07-01"]


def test_cache_and_ledger_persist_across_instances(tmp_path):
    be, client = backend(tmp_path)
    be.extract(chunk(), SchemaView(), {})
    spent = be.ledger.spent
    assert spent == pytest.approx(2 * (1000 * 0.10 + 200 * 0.50) / 1e6)  # the first pass and one gleaning pass
    be2, client2 = backend(tmp_path)
    be2.extract(chunk(), SchemaView(), {})
    assert client2.messages.calls == [] and be2.usage.cache_hits == 2
    assert be2.ledger.spent == spent


def test_budget_is_checked_before_the_call(tmp_path):
    be, client = backend(tmp_path, budget=0.0001)
    with pytest.raises(BudgetExceeded):
        be.same_concept(ConceptCard(label="a"), ConceptCard(label="b"))
    assert client.messages.calls == []


def test_refusal_degrades_to_the_conservative_answer(tmp_path):
    be, _ = backend(tmp_path, stop="refusal")
    assert be.verify(RawFact(subject="a", predicate="p", object="b"), "text") == (False, 0.0)
    assert be.failures[0]["stop_reason"] == "refusal"


def test_gleaning_pass_shows_the_first_answer_and_adds_only_new_facts(tmp_path):
    be, client = backend(tmp_path)
    ex = be.extract(chunk(), SchemaView(), {})
    assert len(client.messages.calls) == 2 and "A first pass over this text already reported" in client.messages.calls[1]["messages"][0]["content"]
    assert [f.object for f in ex.facts] == ["Summit"]  # the repeated fact is not added twice
    be.cfg.gleanings = 0
    be.cache.clear()
    be.extract(chunk(), SchemaView(), {})
    assert len(client.messages.calls) == 3


def test_targeted_extraction_lists_the_pairs_of_interest(tmp_path):
    be, client = backend(tmp_path)
    be.extract(chunk(), SchemaView(), {"focus_pairs": [["Acme Corp", "Summit"]]})
    assert '"Acme Corp" -> "Summit"' in client.messages.calls[0]["messages"][0]["content"]
