"""Scenario evaluation of the three knowledge passes: entity resolution beyond the name, contradiction handling,
entity summaries. No model call.

The synthetic gold corpora contain no duplicate entities under different names and no fact that is later denied or
replaced, so the main harness cannot score these passes. This module builds a small knowledge base with planted cases
and known answers directly in the store (so the score does not depend on extraction), runs the passes, and checks them.

    ontosvc eval-knowledge            # prints the scores and exits 1 when a gate fails
"""
from __future__ import annotations

from typing import Any

from .. import contradiction as C
from .. import resolution as R
from .. import store as S
from .. import summaries as M
from ..store import Store

ONTOLOGY = [
    {"op": "add_class", "id": "c_org", "label": "organization"},
    {"op": "add_class", "id": "c_acc", "label": "account", "parent": "c_org"},
    {"op": "add_class", "id": "c_person", "label": "person"},
    {"op": "add_class", "id": "c_contact", "label": "contact", "parent": "c_person"},
    {"op": "add_class", "id": "c_feature", "label": "feature"},
    {"op": "add_class", "id": "c_tool", "label": "tool"},
    {"op": "add_class", "id": "c_plan", "label": "plan"},
    {"op": "add_class", "id": "c_ticket", "label": "ticket"},
    {"op": "add_property", "id": "p_uses", "kind": "object", "label": "uses", "domain": "c_acc", "range": "c_feature", "cardinality": "many"},
    {"op": "add_property", "id": "p_int", "kind": "object", "label": "integrates with", "domain": "c_acc", "range": "c_tool", "cardinality": "many"},
    {"op": "add_property", "id": "p_sub", "kind": "object", "label": "subscribes to", "domain": "c_acc", "range": "c_plan", "cardinality": "one"},
    {"op": "add_property", "id": "p_works", "kind": "object", "label": "works for", "domain": "c_contact", "range": "c_acc", "cardinality": "one"},
    {"op": "add_property", "id": "p_raised", "kind": "object", "label": "raised by", "domain": "c_ticket", "range": "c_acc", "cardinality": "one"},
    {"op": "add_property", "id": "p_email", "kind": "data", "label": "email", "domain": "c_person", "range": "string", "cardinality": "one"},
    {"op": "set_key", "target": "c_person", "property": "p_email"},
]

# name, class, the group it truly belongs to (same group = same real-world thing)
ENTITIES = [
    ("Acme Corp", "c_acc", "acme"), ("Acme Corporation", "c_acc", "acme"),
    ("International Business Machines", "c_acc", "ibm"), ("IBM", "c_acc", "ibm"),
    ("Juniper Labs", "c_acc", "jl"), ("Juniper Retail", "c_acc", "jr"),
    ("Northwind Ltd", "c_acc", "nw"), ("Northwind Limited", "c_acc", "nw"),
    ("Globex", "c_acc", "globex"), ("Initech", "c_acc", "initech"),
    ("John Smith", "c_contact", "jsmith"), ("J. Smith", "c_contact", "jsmith"),
    ("Dana Rahimi", "c_contact", "dana"), ("D. Rahimi", "c_contact", "dana"),
    ("Alex Kim", "c_contact", "alex1"), ("Alex Kim.", "c_contact", "alex2"),
    ("Maria Lopez", "c_contact", "maria"), ("Mario Lopez", "c_contact", "mario"),
    ("TCK-4666", "c_ticket", "t1"), ("TCK-4664", "c_ticket", "t2"),
    ("Summit", "c_plan", "summit"), ("Apex", "c_plan", "apex"),
    ("Audit Log", "c_feature", "audit"), ("SSO", "c_feature", "sso"), ("Bulk Export", "c_feature", "bulk"),
    ("Custom Roles", "c_feature", "roles"), ("Sandbox", "c_feature", "sandbox"),
    ("Slack", "c_tool", "slack"), ("Teams", "c_tool", "teams"), ("Jira", "c_tool", "jira"), ("Zendesk", "c_tool", "zendesk"),
    ("HipChat", "c_tool", "hipchat"), ("Salesforce", "c_tool", "sf"), ("HubSpot", "c_tool", "hubspot"),
]

# what the resolver should do with each planted pair: merge (strong evidence), find (merge or suggest), apart (never merge)
PAIRS = [
    ("Acme Corp", "Acme Corporation", "merge"),  # company suffix, same features and contacts
    ("International Business Machines", "IBM", "merge"),  # acronym, same features and tools
    ("John Smith", "J. Smith", "merge"),  # same email (the class key)
    ("Dana Rahimi", "D. Rahimi", "find"),  # initial, one shared employer: worth a look, not enough to merge
    ("Northwind Ltd", "Northwind Limited", "find"),  # same name, different plans: could be a change of plan
    ("Juniper Labs", "Juniper Retail", "apart"),  # two real companies
    ("Alex Kim", "Alex Kim.", "apart"),  # same name, different email
    ("Maria Lopez", "Mario Lopez", "apart"),  # close spelling, different employer and email
    ("TCK-4666", "TCK-4664", "apart"),  # different numbers
]

# subject, property, object or value, status, date, quote, expected fate ("" = stays current), locked
FACTS = [
    # shared context for the duplicates
    ("Acme Corp", "p_uses", "Audit Log", "asserted", "2026-02-01", "Acme Corp uses Audit Log.", "", False),
    ("Acme Corp", "p_uses", "Bulk Export", "asserted", "2026-02-01", "Acme Corp uses Bulk Export.", "", False),
    ("Acme Corporation", "p_uses", "Audit Log", "asserted", "2026-03-01", "Acme Corporation relies on Audit Log.", "", False),
    ("Acme Corporation", "p_uses", "Bulk Export", "asserted", "2026-03-01", "Acme Corporation relies on Bulk Export.", "", False),
    ("Acme Corporation", "p_sub", "Summit", "asserted", "2026-03-01", "Acme Corporation is on Summit.", "", False),
    ("International Business Machines", "p_uses", "Custom Roles", "asserted", "2026-02-03", "International Business Machines uses Custom Roles.", "", False),
    ("International Business Machines", "p_int", "Salesforce", "asserted", "2026-02-03", "International Business Machines integrates with Salesforce.", "", False),
    ("IBM", "p_uses", "Custom Roles", "asserted", "2026-04-03", "IBM uses Custom Roles.", "", False),
    ("IBM", "p_int", "Salesforce", "asserted", "2026-04-03", "IBM integrates with Salesforce.", "", False),
    ("John Smith", "p_email", "john.smith@acme.example", "asserted", "2026-02-01", "John Smith, john.smith@acme.example.", "", False),
    ("J. Smith", "p_email", "john.smith@acme.example", "asserted", "2026-03-01", "J. Smith (john.smith@acme.example).", "", False),
    ("John Smith", "p_works", "Acme Corp", "asserted", "2026-02-01", "John Smith works for Acme Corp.", "", False),
    ("Dana Rahimi", "p_works", "Globex", "asserted", "2026-02-05", "Dana Rahimi works at Globex.", "", False),
    ("D. Rahimi", "p_works", "Globex", "asserted", "2026-03-05", "D. Rahimi is with Globex.", "", False),
    ("Maria Lopez", "p_works", "Globex", "asserted", "2026-02-05", "Maria Lopez works at Globex.", "", False),
    ("Maria Lopez", "p_email", "maria@globex.example", "asserted", "2026-02-05", "Maria Lopez, maria@globex.example.", "", False),
    ("Mario Lopez", "p_works", "Initech", "asserted", "2026-02-06", "Mario Lopez works at Initech.", "", False),
    ("Mario Lopez", "p_email", "mario@initech.example", "asserted", "2026-02-06", "Mario Lopez, mario@initech.example.", "", False),
    ("Alex Kim", "p_email", "alex.kim@globex.example", "asserted", "2026-02-07", "Alex Kim, alex.kim@globex.example.", "", False),
    ("Alex Kim.", "p_email", "akim@initech.example", "asserted", "2026-02-08", "Alex Kim, akim@initech.example.", "", False),
    ("Northwind Ltd", "p_sub", "Summit", "asserted", "2026-02-09", "Northwind Ltd is on Summit.", "", False),
    ("Northwind Limited", "p_sub", "Apex", "asserted", "2026-02-09", "Northwind Limited is on Apex.", "", False),
    ("Northwind Ltd", "p_uses", "Sandbox", "asserted", "2026-02-09", "Northwind Ltd uses Sandbox.", "", False),
    ("Northwind Limited", "p_uses", "Sandbox", "asserted", "2026-02-09", "Northwind Limited uses Sandbox.", "", False),
    ("Northwind Ltd", "p_int", "HubSpot", "asserted", "2026-02-09", "Northwind Ltd integrates with HubSpot.", "", False),
    ("Northwind Limited", "p_int", "HubSpot", "asserted", "2026-02-09", "Northwind Limited integrates with HubSpot.", "", False),
    ("Juniper Labs", "p_uses", "Audit Log", "asserted", "2026-02-10", "Juniper Labs uses Audit Log.", "", False),
    ("Juniper Retail", "p_uses", "Audit Log", "asserted", "2026-02-10", "Juniper Retail uses Audit Log.", "", False),
    ("Juniper Labs", "p_uses", "SSO", "asserted", "2026-02-10", "Juniper Labs uses SSO.", "", False),
    ("Juniper Retail", "p_uses", "SSO", "asserted", "2026-02-10", "Juniper Retail uses SSO.", "", False),
    ("TCK-4666", "p_raised", "Globex", "asserted", "2026-02-11", "Globex opened TCK-4666.", "", False),
    ("TCK-4664", "p_raised", "Globex", "asserted", "2026-02-11", "Globex opened TCK-4664.", "", False),
    # contradictions: a statement that is later denied
    ("Globex", "p_uses", "SSO", "asserted", "2026-02-01", "Globex uses SSO.", "2026-05-01", False),
    ("Globex", "p_uses", "SSO", "negated", "2026-05-01", "Globex no longer uses SSO.", "", False),
    # a denial that is later overturned
    ("Globex", "p_uses", "Sandbox", "negated", "2026-01-10", "Globex does not use Sandbox.", "2026-03-10", False),
    ("Globex", "p_uses", "Sandbox", "asserted", "2026-03-10", "Globex now uses Sandbox.", "", False),
    # asserted and denied with nothing to order them: ask, change nothing
    ("Initech", "p_uses", "Bulk Export", "asserted", None, "Initech uses Bulk Export.", "ask", False),
    ("Initech", "p_uses", "Bulk Export", "negated", None, "Initech does not use Bulk Export.", "", False),
    # replacement stated in the wording of the newer fact
    ("Globex", "p_int", "Slack", "asserted", "2026-02-01", "Globex integrates with Slack.", "2026-06-01", False),
    ("Globex", "p_int", "Teams", "asserted", "2026-06-01", "We moved from Slack to Teams last month.", "", False),
    ("Initech", "p_int", "HipChat", "asserted", "2026-01-15", "Initech integrates with HipChat.", "2026-04-15", False),
    ("Initech", "p_int", "Slack", "asserted", "2026-04-15", "HipChat was replaced by Slack in April.", "", False),
    ("Juniper Labs", "p_int", "Jira", "asserted", "2026-02-20", "Juniper Labs integrates with Jira.", "2026-07-20", False),
    ("Juniper Labs", "p_int", "Zendesk", "asserted", "2026-07-20", "They are on Zendesk now instead of Jira.", "", False),
    # an addition, not a replacement: both stay
    ("Juniper Retail", "p_int", "Jira", "asserted", "2026-02-20", "Juniper Retail integrates with Jira.", "", False),
    ("Juniper Retail", "p_int", "Zendesk", "asserted", "2026-07-20", "Juniper Retail also added Zendesk alongside Jira.", "", False),
    # change wording about something else: nothing to retire
    ("Acme Corp", "p_int", "Jira", "asserted", "2026-02-01", "Acme Corp integrates with Jira.", "", False),
    ("Acme Corp", "p_int", "Slack", "asserted", "2026-06-01", "Acme Corp moved from Berlin to Paris and integrates with Slack.", "", False),
    # the replacement wording is in the OLDER document: it cannot retire what a newer document says
    ("IBM", "p_int", "Teams", "asserted", "2026-09-01", "IBM integrates with Teams.", "", False),
    ("IBM", "p_int", "Slack", "asserted", "2026-03-01", "IBM moved from Teams to Slack.", "", False),
    # a person confirmed the older fact: propose, do not retire
    ("Northwind Ltd", "p_int", "Jira", "asserted", "2026-02-01", "Northwind Ltd integrates with Jira.", "ask", True),
    ("Northwind Ltd", "p_int", "Zendesk", "asserted", "2026-08-01", "Northwind Ltd switched from Jira to Zendesk.", "", False),
]


def build(store: Store | None = None) -> tuple[Store, dict[str, str], list[dict[str, Any]]]:
    """The scenario knowledge base. Returns (store, entity id by name, the fact rows with their expected fate)."""
    st = store or Store()
    st.apply_ops(ONTOLOGY, "seed", "eval", None)
    ids = {name: st.add_entity(cls, name, "agent") for name, cls, _ in ENTITIES}
    cls_of = {name: cls for name, cls, _ in ENTITIES}
    doc_of: dict[str, str] = {}
    body: dict[str, str] = {}
    planted = []
    props = st.ontology().properties
    version = st.ontology().version_str
    for s, p, o, status, date, quote, fate, locked in FACTS:
        key = date or "undated"
        if key not in doc_of:
            doc_of[key] = st.insert(S.documents, source_ref=f"scenario-{key}", source_type="transcript", title=f"Call of {key}",
                                    revision=1, body="", meta={"date": date}, status="extracted", tenant="default")
            body[key] = ""
        start = len(body[key])  # the quote sits at this offset of the document, as real evidence does
        body[key] += quote + "\n"
        prop = props[p]
        aid = st.insert(S.assertions, subject_id=ids[s], property_id=p, object_id=ids[o] if prop.kind == "object" else None,
                        value=None if prop.kind == "object" else o, value_norm=None if prop.kind == "object" else o,
                        assertion_status=status, confidence=0.9, status="committed", valid_from=date, valid_to=None,
                        ontology_version=version, origin="agent", locked=locked, features={"support": 1})
        st.add_evidence("assertion", aid, {"doc_id": doc_of[key], "start": start, "end": start + len(quote), "quote": quote})
        for name in {s, o} & set(ids):
            at = quote.find(name.rstrip("."))
            if at >= 0:
                st.insert(S.mentions, doc_id=doc_of[key], start=start + at, end=start + at + len(name.rstrip(".")), text=name.rstrip("."),
                          entity_id=ids[name], class_id=cls_of[name])
        planted.append({"id": aid, "fate": fate, "subject": s, "object": o, "status": status})
    for key, text in body.items():
        st.update(S.documents, S.documents.c.id == doc_of[key], body=text)
    return st, ids, planted


GATES = [  # (name, key, comparison, threshold, hard)
    ("Automatic merges that are correct", "merge_precision", ">=", 1.0, True),
    ("Pairs kept apart that should be", "apart_respected", ">=", 1.0, True),
    ("True duplicates found (merged or suggested)", "duplicate_recall", ">=", 0.8, False),
    ("Suggestions that are true duplicates", "suggestion_precision", ">=", 0.5, False),
    ("Retired facts that should have been retired", "retire_precision", ">=", 1.0, True),
    ("Facts that should be retired and were", "retire_recall", ">=", 0.8, False),
    ("Retired at the right date", "retire_date_accuracy", ">=", 1.0, False),
    ("Facts a person confirmed that the agent retired", "locked_retired", "<=", 0, True),
    ("Summary sentences backed by at least one quote", "summary_support", ">=", 1.0, True),
    ("Current facts covered by the summary of their subject", "summary_coverage", ">=", 0.95, False),
    ("Unsupported sentences from a backend that got in", "unsupported_admitted", "<=", 0, True),
    ("Undo restores the state exactly", "undo_exact", ">=", 1.0, True),
    ("A second run changes nothing", "idempotent", ">=", 1.0, True),
]


class _Inventing:
    """A backend whose summaries include a sentence with nothing behind it. It must not get in."""
    name = "inventing"

    def summarize(self, entity: dict[str, Any], facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = [{"text": f"{entity['name']} {f['property']} {f['other']}.", "fact_ids": [f["id"]]} for f in facts[:2]]
        return out + [{"text": f"{entity['name']} is about to churn.", "fact_ids": []},
                      {"text": f"{entity['name']} was founded in 1999.", "fact_ids": ["asr_does_not_exist"]}]


def run() -> dict[str, Any]:
    st, ids, planted = build()
    group = {name: g for name, _, g in ENTITIES}
    name_of = {v: k for k, v in ids.items()}

    def snapshot() -> tuple:
        return (sorted((e["id"], e["status"], e["merged_into"] or "", tuple(e["aliases"] or [])) for e in st.rows(S.entities)),
                sorted((a["id"], a["subject_id"], a["object_id"] or "", a["status"], a["valid_to"] or "") for a in st.rows(S.assertions)))

    # ---- entity resolution ---------------------------------------------------------------
    res = R.Resolver(st).run()
    merges = st.rows(R.entity_merges, R.entity_merges.c.status == "applied")
    merged_pairs = {frozenset((name_of[m["source_id"]], name_of[m["target_id"]])) for m in merges}
    suggested = {frozenset(i["payload"]["names"]) for i in st.rows(S.review_items, S.review_items.c.kind == "duplicate")}
    true_dup = {frozenset((a, b)) for a, b, want in PAIRS if want in ("merge", "find")}
    apart = {frozenset((a, b)) for a, b, want in PAIRS if want == "apart"}
    same = lambda pair: len({group[n] for n in pair}) == 1  # noqa: E731
    m: dict[str, Any] = {
        "merges": len(merged_pairs), "suggestions": len(suggested),
        "merge_precision": round(sum(same(p) for p in merged_pairs) / len(merged_pairs), 4) if merged_pairs else 1.0,
        "merge_recall_strong": round(sum(frozenset((a, b)) in merged_pairs for a, b, w in PAIRS if w == "merge") / sum(w == "merge" for *_, w in PAIRS), 4),
        "duplicate_recall": round(len(true_dup & (merged_pairs | suggested)) / len(true_dup), 4),
        "suggestion_precision": round(sum(same(p) for p in suggested) / len(suggested), 4) if suggested else 1.0,
        "apart_respected": round(1 - len(apart & merged_pairs) / len(apart), 4),
        "wrong_merges": sorted(sorted(p) for p in merged_pairs if not same(p)),
        "wrong_suggestions": sorted(sorted(p) for p in suggested if not same(p)),
        "missed_duplicates": sorted(sorted(p) for p in true_dup - merged_pairs - suggested)}

    # undo of a merge puts everything back
    before_merge_undo = None
    if merges:
        st2, _, _ = build()
        base = snapshot_of(st2)
        R.Resolver(st2).run()
        for mg in st2.rows(R.entity_merges, R.entity_merges.c.status == "applied", order=R.entity_merges.c.created_at.desc()):
            R.undo_merge(st2, mg["id"], "eval")
        before_merge_undo = snapshot_of(st2) == base
        again = R.Resolver(st2).run()  # and the pairs stay apart afterwards
        before_merge_undo = before_merge_undo and not again.get("merged")

    # ---- contradictions ---------------------------------------------------------------------
    con = C.Contradictions(st).run()
    rows = {a["id"]: a for a in st.rows(S.assertions)}
    should = {p["id"]: p["fate"] for p in planted if p["fate"] and p["fate"] != "ask"}
    retired = {i for i, a in rows.items() if a["status"] == "superseded"}
    asks = {i["target_id"] for i in st.rows(S.review_items, S.review_items.c.kind == "contradiction")}
    want_ask = {p["id"] for p in planted if p["fate"] == "ask"}
    m.update({
        "retired": len(retired), "asked": len(asks),
        "retire_precision": round(len(retired & set(should)) / len(retired), 4) if retired else 1.0,
        "retire_recall": round(len(retired & set(should)) / len(should), 4),
        "retire_date_accuracy": round(sum(rows[i]["valid_to"] == should[i] for i in retired & set(should)) / max(1, len(retired & set(should))), 4),
        "ask_recall": round(len(asks & want_ask) / len(want_ask), 4), "unexpected_asks": len(asks - want_ask),
        "locked_retired": sum(1 for i in retired if rows[i]["locked"]),
        "wrongly_retired": [f"{p['subject']} / {p['object']} ({p['status']})" for p in planted if p["id"] in retired - set(should)],
        "missed_retirements": [f"{p['subject']} / {p['object']} ({p['status']})" for p in planted if p["id"] in set(should) - retired]})
    link_rows = C.links(st)
    undo_ok = True
    if link_rows:
        l = link_rows[0]
        C.undo(st, l["id"], "eval")
        a = st.get(S.assertions, l["b_id"])
        undo_ok = a["status"] == "committed" and a["valid_to"] is None  # type: ignore[index]
        C.Contradictions(st).run()
        undo_ok = undo_ok and st.get(S.assertions, l["b_id"])["status"] == "committed"  # type: ignore[index]  # not retired again
        C.close_fact(st, l["b_id"], l["ended_at"], l["a_id"], l["reason"], "human", "eval")  # put the scenario back for the summaries
    m["undo_exact"] = 1.0 if (undo_ok and before_merge_undo is not False) else 0.0

    # ---- summaries -----------------------------------------------------------------------
    sm = M.Summaries(st)
    sm.refresh()
    cur = st.rows(M.entity_summaries, M.entity_summaries.c.current == True)  # noqa: E712
    sents = [s for r in cur for s in r["sentences"]]
    live = [a for a in st.rows(S.assertions, S.assertions.c.status == "committed") if a["valid_to"] is None]
    cited_by_entity = {r["entity_id"]: {i for s in r["sentences"] for i in s["fact_ids"]} for r in cur}
    covered = sum(1 for a in live if a["id"] in cited_by_entity.get(st.entity(a["subject_id"])["id"], ()))  # type: ignore[index]
    inv = M.Summaries(st, _Inventing(), "model")
    some = next(r["entity_id"] for r in cur if r["fact_count"] >= 2)
    built = inv.build(st.entity(some), inv._facts(some, inv._context()))  # type: ignore[arg-type]
    m.update({
        "summaries": len(cur), "summary_sentences": len(sents),
        "summary_support": round(sum(1 for s in sents if s["quotes"] and s["fact_ids"]) / len(sents), 4) if sents else 0.0,
        "summary_coverage": round(covered / len(live), 4) if live else 0.0,
        "unsupported_admitted": sum(1 for s in built["sentences"] if "churn" in s["text"] or "1999" in s["text"]),
        "unsupported_dropped": built["dropped"]})

    # ---- a second run of everything changes nothing ----------------------------------------------
    snap = snapshot()
    r2, c2, s2 = R.Resolver(st).run(), C.Contradictions(st).run(), M.Summaries(st).refresh()
    m["idempotent"] = 1.0 if (snapshot() == snap and not r2.get("merged") and not r2.get("suggested") and not c2.get("retired")
                              and not c2.get("asked") and not s2.get("written")) else 0.0
    gates = []
    for name, key, cmp_, thr, hard in GATES:
        v = m[key]
        gates.append({"gate": name, "key": key, "value": v, "threshold": f"{cmp_} {thr}", "hard": hard,
                      "passed": v >= thr if cmp_ == ">=" else v <= thr})
    return {"metrics": m, "gates": gates, "passes": {"resolution": res, "contradiction": con},
            "summary": {"passed": sum(g["passed"] for g in gates), "total": len(gates),
                        "hard_gates_passed": all(g["passed"] for g in gates if g["hard"])},
            "scenario": {"entities": len(ENTITIES), "facts": len(FACTS), "planted_pairs": len(PAIRS)}}


def snapshot_of(st: Store) -> tuple:
    return (sorted((e["id"], e["status"], e["merged_into"] or "", tuple(e["aliases"] or [])) for e in st.rows(S.entities)),
            sorted((a["id"], a["subject_id"], a["object_id"] or "") for a in st.rows(S.assertions)),
            sorted((x["id"], x["entity_id"]) for x in st.rows(S.mentions)))


def markdown(res: dict[str, Any]) -> str:
    out = ["| Gate | Value | Threshold | Hard | Result |", "| --- | --- | --- | --- | --- |"]
    for g in res["gates"]:
        out.append(f"| {g['gate']} | {g['value']} | {g['threshold']} | {'yes' if g['hard'] else 'no'} | {'pass' if g['passed'] else 'FAIL'} |")
    return "\n".join(out)
