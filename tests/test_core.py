"""Ontology ops, the op log, ingestion and metrics."""
import json

import pytest

from ontosvc import ingest as I
from ontosvc import store as S
from ontosvc.evals import metrics as M
from ontosvc.ontology import Ontology, OpError, apply_op, bump_level
from ontosvc.review import Review
from ontosvc.store import Store
from ontosvc.validate import check_locks, validate_all
from ontosvc.values import normalize, tolerant_equal

BASE = [
    {"op": "add_class", "id": "c_org", "label": "organization"},
    {"op": "add_class", "id": "c_acc", "label": "account", "parent": "c_org", "aliases": ["client"]},
    {"op": "add_class", "id": "c_plan", "label": "plan"},
    {"op": "add_property", "id": "p_sub", "kind": "object", "label": "subscribes to", "domain": "c_acc", "range": "c_plan", "cardinality": "one"},
    {"op": "add_property", "id": "p_seats", "kind": "data", "label": "seat count", "domain": "c_acc", "range": "integer", "cardinality": "one"},
]


def onto():
    o = Ontology()
    for op in BASE:
        apply_op(o, op, "agent")
    return o


def test_every_op_has_an_inverse_that_restores_the_state():
    o = onto()
    before = json.dumps(o.to_dict(), sort_keys=True)
    for op in ({"op": "rename", "target": "c_acc", "label": "customer"}, {"op": "set_parent", "target": "c_plan", "parent": "c_org"},
               {"op": "add_alias", "target": "c_plan", "alias": "tier"}, {"op": "merge", "source": "c_plan", "target": "c_org"},
               {"op": "deprecate", "target": "p_seats"}, {"op": "set_cardinality", "target": "p_sub", "cardinality": "many"}):
        inv = apply_op(o, op, "human")
        assert json.dumps(o.to_dict(), sort_keys=True) != before
        apply_op(o, inv, "seed")
        after = o.to_dict()
        ref = json.loads(before)
        strip = lambda d: json.dumps({k: [{kk: vv for kk, vv in e.items() if kk != "locked"} for e in v] if isinstance(v, list) else v
                                      for k, v in d.items() if k != "seq"}, sort_keys=True)  # noqa: E731
        assert strip(after) == strip(ref), op


def test_invalid_ops_are_refused():
    o = onto()
    with pytest.raises(OpError):
        apply_op(o, {"op": "set_parent", "target": "c_org", "parent": "c_acc"}, "agent")  # cycle
    with pytest.raises(OpError):
        apply_op(o, {"op": "add_class", "id": "x", "label": "Account"}, "agent")  # duplicate label
    with pytest.raises(OpError):
        apply_op(o, {"op": "add_property", "id": "p2", "kind": "object", "label": "x", "domain": "nope", "range": "c_plan"}, "agent")


def test_human_edits_lock_and_agents_cannot_override():
    o = onto()
    apply_op(o, {"op": "rename", "target": "c_acc", "label": "customer"}, "human")
    assert o.classes["c_acc"].locked
    with pytest.raises(OpError) as e:
        apply_op(o, {"op": "rename", "target": "c_acc", "label": "account"}, "agent")
    assert e.value.code == "locked"
    apply_op(o, {"op": "rename", "target": "c_acc", "label": "buyer"}, "human")  # a human still can


def test_version_bumps_follow_the_kind_of_change():
    assert bump_level([{"op": "add_alias"}]) == "patch"
    assert bump_level([{"op": "add_class"}, {"op": "add_alias"}]) == "minor"
    assert bump_level([{"op": "add_class"}, {"op": "merge"}]) == "major"


def test_store_folds_the_log_and_keeps_old_versions_readable():
    st = Store()
    _, failed, v1 = st.apply_ops(BASE, "seed", "test", None)
    assert not failed and v1 == "0.1.0"
    Review(st).human_ops([{"op": "rename", "target": "c_acc", "label": "customer"}], "george")
    assert st.ontology().classes["c_acc"].label == "customer"
    assert st.ontology(v1).classes["c_acc"].label == "account"
    applied, failed, _ = st.apply_ops([{"op": "rename", "target": "c_acc", "label": "acct"}], "agent", "pipeline", None)
    assert not applied and "locked" in failed[0][1]
    assert check_locks(st) == []
    assert validate_all(st)["total"] == 0


def test_revert_restores_the_previous_ontology():
    st = Store()
    st.apply_ops(BASE, "seed", "test", None)
    rv = Review(st)
    r = rv.human_ops([{"op": "merge", "source": "c_plan", "target": "c_org"}], "george")
    assert st.ontology().resolve("c_plan") == "c_org"
    rv.revert_changeset(r["changeset_id"], "george")
    assert st.ontology().resolve("c_plan") == "c_plan"


def test_transcript_and_page_parsing_keep_offsets():
    raw = I.parse_transcript_text("Agent: Hello there.\nDana: We use Bulk Export. Reach me at dana@acme.com.", "call-9")
    assert [s.speaker for s in raw.segments] == ["Agent", "Dana"]
    assert "Bulk Export" in raw.body[raw.segments[1].start:raw.segments[1].end]
    assert "Hello" in raw.body[raw.segments[0].start:raw.segments[0].end]
    page = I.parse_confluence_storage("<h1>Plans</h1><p>The Summit plan costs $900.</p><table><tr><th>Plan</th><th>Price</th></tr>"
                                      "<tr><td>Summit</td><td>$900</td></tr></table>", "p1", "Plans")
    assert "| Summit | $900 |" in page.body and any(s.kind == "table" for s in page.segments)
    vtt = I.parse_vtt_srt("WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n<v Dana>We renew in March.\n", "v1")
    assert vtt.segments[0].speaker == "Dana" and "renew" in vtt.body


def test_ingest_redacts_pii_reversibly_and_is_idempotent():
    st = Store()
    raw = I.parse_transcript_text("Dana: Reach me at dana@acme.com or +1 415 555 0100.", "call-1")
    d1 = I.ingest(st, raw, I.RegexRedactor())
    body = st.get(S.documents, d1)["body"]
    assert "dana@acme.com" not in body and "[EMAIL_" in body
    assert any(r["original"] == "dana@acme.com" for r in st.rows(S.pii_map))
    assert I.ingest(st, I.parse_transcript_text("Dana: Reach me at dana@acme.com or +1 415 555 0100.", "call-1"), I.RegexRedactor()) == d1
    d2 = I.ingest(st, I.parse_transcript_text("Dana: Reach me at dana@acme.com instead.", "call-1"), I.RegexRedactor())
    assert d2 != d1 and st.get(S.documents, d2)["revision"] == 2


def test_value_normalisation():
    assert normalize("March 5, 2027", "date")[1] == "2027-03-05"
    assert normalize("$12,500", "money")[1] == "12500.00 USD"
    assert normalize("1,200", "integer")[1] == "1200"
    assert tolerant_equal("12500.00 USD", "12500.4 USD", "money")


def test_metrics_on_known_cases():
    assert M.prf(8, 10, 16) == {"p": 0.8, "r": 0.5, "f1": 0.6154, "tp": 8, "n_pred": 10, "n_gold": 16}
    gold = {"m1": "A", "m2": "A", "m3": "B"}
    assert M.b_cubed(gold, gold)["f1"] == 1.0
    merged = M.b_cubed({"m1": "X", "m2": "X", "m3": "X"}, gold)
    assert merged["r"] == 1.0 and merged["p"] == pytest.approx(5 / 9, abs=1e-3)
    tax = M.taxonomic_f1({"a": None, "b": "a", "c": "a"}, {"A": None, "B": "A", "C": "B"}, {"a": "A", "b": "B", "c": "C"})
    assert 0 < tax["tf"] < 1
    assert M.ece([0.9] * 10, [True] * 9 + [False])["ece"] == pytest.approx(0.0, abs=1e-6)
    assert M.wilson_lower(95, 100) == pytest.approx(0.888, abs=0.005)
    assert M.holm({"a": 0.001, "b": 0.04, "c": 0.5}) == {"a": True, "b": False, "c": False}


def test_paired_bootstrap_direction():
    base = [(9, 10, 10)] * 30
    assert M.paired_bootstrap(base, base, 200) == 1.0
    assert M.paired_bootstrap([(5, 10, 10)] * 30, base, 200) == 0.0
    assert M.paired_bootstrap(base, [(5, 10, 10)] * 30, 200) == 1.0


def test_cited_context_carries_table_header_speaker_and_antecedent():
    from ontosvc.backends.base import RawFact
    from ontosvc.extraction import cite_context, evidence_text, speaker_at

    page = "Plans\n| Account | Plan | Seats |\n| Acme Corp | Summit | 55 |\n"
    f = RawFact(subject="Acme Corp", predicate="seat count", value="55", quote="| Acme Corp | Summit | 55 |", start=page.index("| Acme"), end=len(page) - 1)
    assert cite_context(page, f, transcript=False) == "table header: | Account | Plan | Seats |"
    call = "Dana: Hi, this is Dana from Juniper Logistics.\nSam: Thanks for calling.\nDana: So we pay $64,000 a year.\n"
    q = "So we pay $64,000 a year."
    g = RawFact(subject="Juniper Logistics", predicate="annual contract value", value="$64,000", quote=q, start=call.index(q), end=call.index(q) + len(q))
    assert speaker_at(call, g.start) == "Dana"
    ctx = cite_context(call, g, transcript=True)
    assert ctx.splitlines() == ["speaker: Dana", "earlier: Dana: Hi, this is Dana from Juniper Logistics."]
    assert evidence_text({"quote": q, "context": ctx}).endswith("quote: " + q)


def test_canonical_wording_does_not_depend_on_which_form_was_sampled_most():
    from collections import Counter

    from ontosvc.discovery import canonical_wording

    assert canonical_wording(Counter({"is evaluating": 5, "evaluating": 4})) == canonical_wording(Counter({"is evaluating": 4, "evaluating": 5})) == "evaluating"


def test_object_referred_to_without_its_name_is_grounded_when_the_chunk_names_it():
    from ontosvc.backends.base import Extraction, RawFact
    from ontosvc.extraction import ground

    text = "Speaker 1: Hi, Mom. This is my friend.\nSpeaker 2: Hello, dear. Ross called about it."
    participant = RawFact(subject="Speaker 1", predicate="parent is", object="Speaker 2", quote="Hi, Mom.", start=11, end=19)
    absent = RawFact(subject="Speaker 1", predicate="parent is", object="Speaker 9", quote="Hi, Mom.", start=11, end=19)
    no_reference = RawFact(subject="Speaker 1", predicate="friend of", object="Ross", quote="Hi, Mom.", start=11, end=19)
    pronoun = RawFact(subject="Speaker 1", predicate="friend of", object="Ross", quote="This is my friend.", start=20, end=38)
    kept, dropped = ground(text, Extraction(facts=[participant, absent, no_reference, pronoun]))
    assert [(f.object, f.quote) for f in kept.facts] == [("Speaker 2", "Hi, Mom."), ("Ross", "This is my friend.")] and dropped == 2
