"""Valid time read by the model, measured against valid time read by rules.

Two sets of dated snippets, each with the facts it states and when each of them holds:

  * `plain`: the sentences the rule-based reader (temporal.py) is specified by (`temporal.EXPRESSIONS`), which it
    reads at 100%. The question for the model is whether it keeps to the same conventions.
  * `natural`: calls written the way people talk. The time is in another sentence or said by the other speaker, a
    change dates two facts at once, the sentence holds a date that belongs to something else. Written before the
    first model run and not tuned against it. This is where rules are expected to fall short.

Every snippet is extracted once by the backend under the gold schema. Each fact the backend returns is then timed
by each reader: the rules from its quote (what the pipeline did before), the backend itself, the backend with the
rules filling in wherever it gave no time, and the pipeline's default (the backend, with the rules only where the
backend does not read time or its reading failed the checks). So the readers are compared on the same facts, and a fact the
extractor missed counts against none of them (it is reported as `missing`).

Scoring is on the meaning, not the field: "stopped on D" is right whether it comes back as an asserted fact with
valid_to D or as a denial from D, which is also how population stores it.
"""
from __future__ import annotations

from typing import Any

from .. import temporal as T
from ..backends.base import RawFact
from ..extraction import ground, schema_view
from .. import ingest as I
from ..ingest import load_chunks
from ..store import Store
from ..text import norm_text
from . import gold as G
from . import harness as H
from .temporal import EXPRESSIONS

REF = "2026-06-09"  # a Tuesday

# (id, date, [(speaker, text)], [(term in the fact's object or value, expectation)])
# expectation: ("none",) | ("start", day) | ("end", day) | ("span", from, to)
NATURAL: list[tuple[str, str, list[tuple[str, str]], list[tuple[str, tuple[str, ...]]]]] = [
    ("n01", REF, [("Rafael Fischer", "When did Brightwater Energy move to Scale?"), ("Farah Rahimi", "On the 14th of April.")],
     [("scale", ("start", "2026-04-14"))]),
    ("n02", REF, [("Rafael Fischer", "Juniper Labs has been on Summit for about three months now.")], [("summit", ("start", "2026-03-09"))]),
    ("n03", REF, [("Rafael Fischer", "Saffron Labs switched from Launch to Scale on 2 May.")],
     [("launch", ("end", "2026-05-02")), ("scale", ("start", "2026-05-02"))]),
    ("n04", REF, [("Rafael Fischer", "We switched on Audit Log for Pinecrest Media a fortnight ago, so Pinecrest Media uses Audit Log now.")],
     [("audit log", ("start", "2026-05-26"))]),
    ("n05", REF, [("Rafael Fischer", "Lumen Freight stopped using Smart Routing on 1 April.")], [("smart routing", ("end", "2026-04-01"))]),
    ("n06", REF, [("Rafael Fischer", "Vantage Foods' contract was signed in 2024 and they have 120 seats.")], [("120", ("none",))]),
    ("n07", REF, [("Rafael Fischer", "Oakhaven Analytics is on Apex. Their renewal date is 3 March 2027.")], [("apex", ("none",))]),
    ("n08", REF, [("Rafael Fischer", "Brightwater Energy went up to 250 seats at the start of the year.")], [("250", ("start", "2026-01-01"))]),
    ("n09", REF, [("Rafael Fischer", "As of last Friday Juniper Labs has 80 seats.")], [("80", ("start", "2026-06-05"))]),
    ("n10", REF, [("Rafael Fischer", "Saffron Labs moved to Summit. That was back in February.")], [("summit", ("start", "2026-02-01"))]),
    ("n11", "2026-01-20", [("Rafael Fischer", "Pinecrest Media has been based in EMEA since they relocated in November.")],
     [("emea", ("start", "2025-11-01"))]),
    ("n12", REF, [("Rafael Fischer", "TCK-7649 has been assigned to Luca Whitfield since yesterday.")], [("luca whitfield", ("start", "2026-06-08"))]),
    ("n13", REF, [("Rafael Fischer", "TCK-4638 was assigned to Bruno Petrov until Monday, now it is assigned to Anika Ishikawa.")],
     [("bruno petrov", ("end", "2026-06-08"))]),
    ("n14", REF, [("Rafael Fischer", "Lumen Freight will be on Apex from the first of July.")], [("apex", ("start", "2026-07-01"))]),
    ("n15", REF, [("Rafael Fischer", "Vantage Foods is on Launch through the end of September.")], [("launch", ("end", "2026-10-01"))]),
    ("n16", REF, [("Rafael Fischer", "Oakhaven Analytics used Bulk Export from 10 January to 20 March this year.")],
     [("bulk export", ("span", "2026-01-10", "2026-03-20"))]),
    ("n17", REF, [("Rafael Fischer", "The outage INC-1831 on 2 June affected Live Dashboards, and Brightwater Energy uses Live Dashboards.")],
     [("live dashboards", ("none",))]),
    ("n18", REF, [("Rafael Fischer", "Juniper Labs has been with us since 2021 and is on Scale.")], [("scale", ("none",))]),
    ("n19", REF, [("Rafael Fischer", "Saffron Labs no longer uses Sandbox Mode.")], [("sandbox mode", ("end", "2026-06-09"))]),
    ("n20", REF, [("Rafael Fischer", "Pinecrest Media stopped using Auto Triage three weeks ago.")], [("auto triage", ("end", "2026-05-19"))]),
    ("n21", REF, [("Rafael Fischer", "Is Lumen Freight still on Launch?"), ("Farah Rahimi", "No, Lumen Freight came off Launch on 31 March.")],
     [("launch", ("end", "2026-03-31"))]),
    ("n22", REF, [("Rafael Fischer", "Vantage Foods' seat count has been 300 since the true-up on 15 April.")], [("300", ("start", "2026-04-15"))]),
    ("n23", REF, [("Rafael Fischer", "Oakhaven Analytics is located in APAC.")], [("apac", ("none",))]),
    ("n24", REF, [("Rafael Fischer", "Brightwater Energy started evaluating Zendo last month.")], [("zendo", ("start", "2026-05-01"))]),
    ("n25", REF, [("Rafael Fischer", "Juniper Labs was evaluating HelpHive until we matched the price in May.")], [("helphive", ("end", "2026-05-01"))]),
    ("n26", REF, [("Farah Rahimi", "Rafael Fischer has been a member of the Billing team since 3 February 2025.")], [("billing", ("start", "2025-02-03"))]),
    ("n27", REF, [("Farah Rahimi", "Tomas Ishikawa became a member of the Platform team at the beginning of last quarter.")],
     [("platform", ("start", "2026-01-01"))]),
    ("n28", REF, [("Rafael Fischer", "Farah Rahimi works for Saffron Labs; she joined them in autumn 2024.")], [("saffron labs", ("start", "2024-09-01"))]),
    ("n29", REF, [("Rafael Fischer", "Dana Mensah stopped working for Pinecrest Media in March and now works for Lumen Freight.")],
     [("pinecrest media", ("end", "2026-03-01"))]),
    ("n30", REF, [("Rafael Fischer", "Ticket TCK-7060 was opened on 12 May and its priority is high.")], [("high", ("none",))]),
    ("n31", REF, [("Rafael Fischer", "Vantage Foods moved up to 450 seats two days ago.")], [("450", ("start", "2026-06-07"))]),
    ("n32", REF, [("Rafael Fischer", "Since the migration on 2026-03-18 Oakhaven Analytics uses Smart Routing.")], [("smart routing", ("start", "2026-03-18"))]),
    ("n33", REF, [("Rafael Fischer", "Juniper Labs is on Scale until their renewal on 1 September 2026.")], [("scale", ("end", "2026-09-01"))]),
    ("n34", REF, [("Rafael Fischer", "The Reliability team has owned Live Dashboards since the reorg in January.")], [("live dashboards", ("start", "2026-01-01"))]),
    ("n35", REF, [("Rafael Fischer", "Pinecrest Media signed up for Summit the week before last.")], [("summit", ("start", "2026-05-25"))]),
    ("n36", REF, [("Rafael Fischer", "And Audit Log, is Lumen Freight using that?"), ("Farah Rahimi", "Yes, Lumen Freight uses it since 4 May.")],
     [("audit log", ("start", "2026-05-04"))]),
    ("n37", REF, [("Rafael Fischer", "Vantage Foods has been based in LATAM for two years.")], [("latam", ("start", "2024-06-09"))]),
    ("n38", REF, [("Rafael Fischer", "Oakhaven Analytics is on Summit effective next Monday.")], [("summit", ("start", "2026-06-15"))]),
    ("n39", REF, [("Rafael Fischer", "Brightwater Energy uses Bulk Export, which we shipped in 2023.")], [("bulk export", ("none",))]),
    ("n40", REF, [("Rafael Fischer", "Before March Juniper Labs was on Launch.")], [("launch", ("end", "2026-03-01"))]),
    ("n41", REF, [("Rafael Fischer", "Saffron Labs has had 60 seats ever since they signed in Q4 2025.")], [("60", ("start", "2025-10-01"))]),
    ("n42", REF, [("Rafael Fischer", "Lumen Freight's plan changed to Scale the day before yesterday.")], [("scale", ("start", "2026-06-07"))]),
]


def _expect(vf: str | None, vt: str | None) -> tuple[str, ...]:
    return ("span", vf, vt) if vf and vt else ("start", vf) if vf else ("end", vt) if vt else ("none",)


def cases(which: str) -> list[dict[str, Any]]:
    if which == "plain":
        # one sentence, one statement: every fact read from it is expected to carry the sentence's interval
        return [{"id": f"p{i + 1:02d}", "date": ref, "turns": [("Dana Agent", text)], "expect": [("", _expect(vf, vt))]}
                for i, (text, ref, vf, vt) in enumerate(EXPRESSIONS)]
    return [{"id": i, "date": d, "turns": t, "expect": e} for i, d, t, e in NATURAL]


def reading(status: str, vf: str | None, vt: str | None) -> tuple[str, ...]:
    """What an interval says, in the terms of the expectations. A denial with a day says the fact ended that day."""
    if status == "negated":
        return ("end", vf or vt) if (vf or vt) else ("none",)
    return _expect(vf, vt)


def readers(f: RawFact, day: str) -> dict[str, tuple[str, ...]]:
    h = T.resolve(f.quote, day, exclude=tuple(x for x in (f.value, f.object) if x))
    rules = (h.valid_from, h.valid_to) if h else (None, None)
    model = (f.valid_from, f.valid_to)
    both = model if (f.valid_from or f.valid_to) else rules
    # what population does by default: the backend's reading, the rules only where the backend does not read time
    # or its reading failed the checks
    default = rules if f.time_read in (None, "dropped") and not (f.valid_from or f.valid_to) else model
    return {"rules": reading(f.status, *rules), "model": reading(f.status, *model), "model_then_rules": reading(f.status, *both),
            "pipeline_default": reading(f.status, *default)}


READERS = ("rules", "model", "model_then_rules", "pipeline_default")


def run(backend: Any, which: str = "natural", log: Any = print) -> dict[str, Any]:
    store = Store("sqlite://")
    H.seed_gold_ontology(store, H.Gold(G.generate("saas_support")))
    schema = schema_view(store.ontology(), store, closed=True)
    names = READERS
    tally = {n: {"right": 0, "wrong": 0, "timed_right": 0, "timed": 0, "untimed_right": 0, "untimed": 0} for n in names}
    rows, missing, scored = [], 0, 0
    for c in cases(which):
        did = I.ingest(store, I.parse_transcript_json({"id": c["id"], "date": c["date"], "title": c["id"],
                                                       "turns": [{"speaker": s, "role": "agent", "text": t} for s, t in c["turns"]]}, c["id"]))
        chunks = load_chunks(store, did)
        context = backend.prepare(chunks)
        facts: list[RawFact] = []
        for ch in chunks:
            facts += ground(ch.text, backend.extract(ch, schema, context))[0].facts
        for term, want in c["expect"]:
            # a date-valued fact never carries a valid time of its own (its date is its value), so it is not scored
            mine = [f for f in facts if term in norm_text(f.object or f.value or "") and f.datatype != "date"]
            if which == "natural" and want[0] == "end":
                # "switched from Launch to Scale": a fact about the plan before must not be scored against the plan after
                mine = [f for f in mine if f.status in ("asserted", "negated")]
            if not mine:
                missing += 1
                rows.append({"id": c["id"], "term": term, "want": list(want), "missing": True})
                continue
            scored += 1
            got = {n: [] for n in names}
            for f in mine:
                for n, r in readers(f, c["date"]).items():
                    got[n].append(r)
            row = {"id": c["id"], "text": " / ".join(t for _, t in c["turns"]), "term": term, "want": list(want)}
            for n in names:
                ok = all(r == want for r in got[n])  # every fact about this statement must carry the right time
                t = tally[n]
                t["right" if ok else "wrong"] += 1
                kind = "untimed" if want[0] == "none" else "timed"
                t[kind] += 1
                t[kind + "_right"] += ok
                row[n] = {"ok": ok, "got": sorted({"|".join(str(x) for x in r) for r in got[n]})}
            row["phrases"] = sorted({f.time_phrase for f in mine if f.time_phrase})
            rows.append(row)
        log(f"valid-time[{which}] {c['id']}: {len(facts)} facts")
    out: dict[str, Any] = {"set": which, "cases": len(cases(which)), "statements": scored + missing, "scored": scored, "missing": missing, "readers": {}}
    for n in names:
        t = tally[n]
        out["readers"][n] = {"accuracy": round(t["right"] / max(1, scored), 4), "right": t["right"], "wrong": t["wrong"],
                             # of the statements that have a time, how many got exactly that time
                             "timed_accuracy": round(t["timed_right"] / max(1, t["timed"]), 4), "timed": t["timed"],
                             # of the statements that have none, how many were left without one (no invented time)
                             "untimed_accuracy": round(t["untimed_right"] / max(1, t["untimed"]), 4), "untimed": t["untimed"]}
    out["rows"] = rows
    out["time_stats"] = dict(getattr(backend, "time_stats", {}) or {})
    out["usage"] = backend.usage.model_dump()
    return out


def markdown(results: list[dict[str, Any]]) -> str:
    lines = ["| Set | Statements scored | Reader | Exact | Timed statements | Statements with no time |", "| --- | --- | --- | --- | --- | --- |"]
    for r in results:
        for n, v in r["readers"].items():
            lines.append(f"| {r['set']} | {r['scored']} of {r['statements']} | {n.replace('_', ' ')} | {v['accuracy']:.1%} ({v['right']}) | "
                         f"{v['timed_accuracy']:.1%} of {v['timed']} | {v['untimed_accuracy']:.1%} of {v['untimed']} |")
    return "\n".join(lines) + "\n"
