"""Changes made after the first live Claude run: verifier context, shared ledger, majority-vote consolidation."""
from ontosvc.backends.claude import Ledger
from ontosvc.discovery import Discovery
from ontosvc.extraction import context_of


def test_context_of_includes_table_header_and_preceding_text():
    text = "# Plans\n| Plan | Monthly price |\n|---|---|\n| Launch | $8,000 |\n| Scale | $4,000 |\n"
    start = text.index("| Scale")
    ctx = context_of(text, start, width=20)
    assert ctx.startswith("| Plan | Monthly price |")
    talk = "Agent: Which account is this about?\nCaller: We are on the Summit plan."
    assert "Which account" in context_of(talk, talk.index("We are"))


def test_ledger_is_shared_between_instances(tmp_path):
    a, b = Ledger(tmp_path / "spend.json"), Ledger(tmp_path / "spend.json")
    a.add("m1", 1.0)
    b.add("m2", 0.5)
    a.add("m1", 0.25)
    assert Ledger(tmp_path / "spend.json").data == {"spent_usd": 1.75, "calls": 3, "by_model": {"m1": 1.25, "m2": 0.5}}


def test_samples_keep_order_and_run_each_once():
    seen = []

    def fn(i):
        seen.append(i)
        return i * 10

    assert Discovery._samples(fn, [0, 1, 2]) == [0, 10, 20]
    assert sorted(seen) == [0, 1, 2]
    assert Discovery._samples(fn, [2]) == [20]
