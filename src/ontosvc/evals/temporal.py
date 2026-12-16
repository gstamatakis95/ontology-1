"""Temporal correctness: gates for the two time axes.

A synthetic world with known timelines (plans and seat counts that change, features that are switched on
and off) is written up as dated calls. Some state a change with its date, some only show the new value,
some look back ("was on X until ..."). The calls are then read one at a time, in several orders, with
human edits, an entity merge and a source deletion in between, and the store is checked against what
could be known at each step.

What "known" means is fixed here, as the specification the pipeline is held to:
  * a value starts on the day a source says it started, else on the day of the earliest source showing it;
  * a single-valued property's value ends where the next known value starts, or on a stated end if earlier;
  * a many-valued fact ends on the day it is denied, or on a stated end.

Hard gates are exact properties of the model (nothing lost, nothing ambiguous, the past reproducible).
Soft gates are accuracies with thresholds.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import random
from typing import Any

from .. import bitemporal as bt
from .. import store as S
from .. import temporal as T
from ..cascade import delete_document
from ..service import Service
from . import gold as G
from . import harness as H

# (sentence, day of the source, expected valid_from, expected valid_to)
EXPRESSIONS = [
    ("Acme has been on Scale since March.", "2026-06-09", "2026-03-01", None),
    ("Acme has been on Scale since 12 April 2026.", "2026-06-09", "2026-04-12", None),
    ("Since 2026-04-12 Acme is on Scale.", "2026-06-09", "2026-04-12", None),
    ("Acme moved to Scale two weeks ago.", "2026-06-09", "2026-05-26", None),
    ("Acme upgraded three months ago.", "2026-06-09", "2026-03-09", None),
    ("Last month Acme signed up for Scale.", "2026-06-09", "2026-05-01", None),
    ("Acme signed up for Scale last quarter.", "2026-06-09", "2026-01-01", None),
    ("Acme signed up yesterday.", "2026-06-09", "2026-06-08", None),
    ("As of yesterday the owner is Dana.", "2026-06-09", "2026-06-08", None),
    ("As of 1 May 2026 Acme is on Scale.", "2026-06-09", "2026-05-01", None),
    ("Effective 2026-07-01 Acme is on Summit.", "2026-06-09", "2026-07-01", None),
    ("Acme will be on Summit starting next month.", "2026-06-09", "2026-07-01", None),
    ("Acme moves to Summit next quarter.", "2026-06-09", "2026-07-01", None),
    ("Starting in 2 weeks Bob is the owner.", "2026-06-09", "2026-06-23", None),
    ("Acme has been a customer since 2021.", "2026-06-09", "2021-01-01", None),
    ("Acme joined in Q3 2025.", "2026-06-09", "2025-07-01", None),
    ("Acme joined in March 2025.", "2026-06-09", "2025-03-01", None),
    ("Acme joined on March 3, 2025.", "2026-06-09", "2025-03-03", None),
    ("Acme joined on 3rd of March 2025.", "2026-06-09", "2025-03-03", None),
    ("Since November Acme uses Audit Log.", "2026-01-20", "2025-11-01", None),
    ("Acme is on Launch until 30 June 2026.", "2026-06-09", None, "2026-06-30"),
    ("The contract runs through 30 June 2026.", "2026-06-09", None, "2026-07-01"),
    ("Acme stays on Launch through the end of 2026.", "2026-06-09", None, "2027-01-01"),
    ("Acme was on Launch until March 2026.", "2026-06-09", None, "2026-03-01"),
    ("Acme was on Launch from January 2025 to March 2026.", "2026-06-09", "2025-01-01", "2026-03-01"),
    ("Acme was on Launch from 2025-01-15 until 2026-03-02.", "2026-06-09", "2025-01-15", "2026-03-02"),
    ("Between March 2025 and May 2025 Bob was the owner.", "2026-06-09", "2025-03-01", "2025-05-01"),
    ("Acme no longer uses Audit Log.", "2026-06-09", None, "2026-06-09"),
    ("Acme used to be on Launch.", "2026-06-09", None, "2026-06-09"),
    ("Acme stopped using Audit Log in May.", "2026-06-09", None, "2026-05-01"),
    ("Acme cancelled two weeks ago.", "2026-06-09", None, "2026-05-26"),
    ("Acme is on Scale.", "2026-06-09", None, None),
    ("Acme has 2024 seats.", "2026-06-09", None, None),
    ("The renewal date is 3 March 2027.", "2026-06-09", None, None),
    ("Acme may move to Scale.", "2026-06-09", None, None),
    ("Acme pays 1,200 per month.", "2026-06-09", None, None),
    ("We met Acme and they are on Scale.", "2026-06-09", None, None),
    ("Ticket TCK-2026 is assigned to Dana.", "2026-06-09", None, None),
    # written after the resolver was built and not tuned against: a small check on wording it was not made for
    ("Acme has been on Scale for three months.", "2026-06-09", "2026-03-09", None),
    ("Acme switched to Scale at the beginning of the year.", "2026-06-09", "2026-01-01", None),
    ("Acme renewed on the 3rd.", "2026-06-09", "2026-06-03", None),
    ("Acme left us in early May.", "2026-06-09", None, "2026-05-01"),
    ("Acme moved to Scale the week before last.", "2026-06-09", "2026-05-25", None),
    ("Acme joined a year and a half ago.", "2026-06-09", "2024-12-09", None),
    ("Acme has been with us since the summer of 2024.", "2026-06-09", "2024-06-01", None),
    ("Acme is on Scale until the end of June.", "2026-06-09", None, "2026-07-01"),
    ("Acme stays on Launch through the end of Q2.", "2026-06-09", None, "2026-07-01"),
    ("Acme has used Smart Routing for the last two months.", "2026-06-09", "2026-04-09", None),
    ("Acme is on Launch until the start of July.", "2026-06-09", None, "2026-07-01"),
    ("Q2 was a good quarter for Acme.", "2026-06-09", None, None),
    ("Acme will be on Summit by the end of June.", "2026-06-09", "2026-07-01", None),
]


def resolver_accuracy() -> dict[str, Any]:
    bad = []
    for text, ref, vf, vt in EXPRESSIONS:
        h = T.resolve(text, ref)
        if (h.valid_from, h.valid_to) != (vf, vt):
            bad.append({"text": text, "expected": [vf, vt], "got": [h.valid_from, h.valid_to]})
    return {"n": len(EXPRESSIONS), "accuracy": round(1 - len(bad) / len(EXPRESSIONS), 4), "errors": bad}


# ---- the world and its write-up ----------------------------------------------------------------------

def _d(y: int, m: int, d: int) -> str:
    return dt.date(y, m, d).isoformat()


def _plus(day: str, n: int) -> str:
    return (dt.date.fromisoformat(day) + dt.timedelta(days=n)).isoformat()


def _say(day: str, rng: random.Random) -> str:
    d = dt.date.fromisoformat(day)
    return rng.choice([day, f"{d.day} {d.strftime('%B %Y')}"])


def build_world(seed: int = 11, n_accounts: int = 8) -> dict[str, Any]:
    """Timelines, the calls that describe them, and for every call the statements it makes."""
    rng = random.Random(seed)
    g = H.Gold(G.generate("saas_support"))
    names: dict[str, list[str]] = {}
    for e in g.entities.values():
        names.setdefault(e["cls"], []).append(e["name"])
    accounts, plans, feats = names["Account"][:n_accounts], names["Plan"], names["Feature"]
    docs: list[dict[str, Any]] = []
    n = 0

    def call(day: str, text: str, st: dict[str, Any]) -> None:
        nonlocal n
        n += 1
        docs.append({"ref": f"tcall-{n:03d}", "date": day, "text": text, "st": st})

    for acc in accounts:
        # two single-valued timelines: the plan (a relation) and the seat count (an attribute)
        for prop, pool, tpl in (("subscribesTo", plans, ("{a} is on {v}.", "{a} has been on {v} since {d}.", "{a} was on {v} until {d}.",
                                                         "{a} was on {v} from {d} to {e}.")),
                                ("seatCount", None, ("{a} has {v} seats.", "{a} has {v} seats as of {d}.", None, None))):
            k = rng.randint(1, 3)
            starts = sorted(rng.sample(range(20, 230), k))
            values = rng.sample(pool, k) if pool else [str(x) for x in rng.sample(range(20, 900), k)]
            for i, (off, v) in enumerate(zip(starts, values)):
                start = _plus("2026-01-01", off)
                end = _plus("2026-01-01", starts[i + 1]) if i + 1 < k else None
                span = (dt.date.fromisoformat(end) - dt.date.fromisoformat(start)).days if end else 40
                base = {"s": acc, "p": prop, "v": v, "period": i}
                if rng.random() < 0.55:  # a call inside the period that states when it began
                    day = _plus(start, rng.randint(1, max(1, span - 1)))
                    call(day, tpl[1].format(a=acc, v=v, d=_say(start, rng)), {**base, "day": day, "start": start})
                if rng.random() < 0.8 or not any(d["st"]["s"] == acc and d["st"]["p"] == prop and d["st"]["period"] == i for d in docs):
                    day = _plus(start, rng.randint(0, max(0, span - 1)))  # a call that only shows the value
                    call(day, tpl[0].format(a=acc, v=v), {**base, "day": day})
                if end and tpl[2] and rng.random() < 0.4:  # a later call that looks back
                    day = _plus(end, rng.randint(5, 60))
                    if rng.random() < 0.5:
                        call(day, tpl[2].format(a=acc, v=v, d=_say(end, rng)), {**base, "day": day, "end": end, "retro": True})
                    else:
                        call(day, tpl[3].format(a=acc, v=v, d=_say(start, rng), e=_say(end, rng)),
                             {**base, "day": day, "start": start, "end": end, "retro": True})
        for f in rng.sample(feats, 2):  # many-valued: features switched on, some switched off again
            start = _plus("2026-01-01", rng.randint(10, 120))
            base = {"s": acc, "p": "uses", "v": f, "many": True}
            if rng.random() < 0.5:
                day = _plus(start, rng.randint(1, 30))
                call(day, f"{acc} uses {f} since {_say(start, rng)}.", {**base, "day": day, "start": start})
            else:
                call(start, f"{acc} uses {f}.", {**base, "day": start})
            if rng.random() < 0.5:
                end = _plus(start, rng.randint(45, 150))
                day = _plus(end, rng.randint(0, 20))
                call(day, f"{acc} does not use {f} as of {_say(end, rng)}." if day != end else f"{acc} does not use {f}.",
                     {**base, "day": day, "denied": end})
    return {"docs": docs, "accounts": accounts}


def knowable(docs: list[dict[str, Any]]) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """The timeline that the given calls justify, per (subject, property): [{v, from, to}] sorted by start."""
    per: dict[tuple[str, str, str], dict[str, Any]] = {}
    for d in docs:
        st = d["st"]
        if st.get("denied"):
            continue
        k = (st["s"], st["p"], st["v"] if st.get("many") else f"{st['v']}#{st['period']}")
        x = per.setdefault(k, {"s": st["s"], "p": st["p"], "v": st["v"], "from": None, "to": None, "many": bool(st.get("many"))})
        start = st.get("start") or (None if st.get("retro") else st["day"])
        if start and (x["from"] is None or start < x["from"]):
            x["from"] = start
        if st.get("end") and (x["to"] is None or st["end"] < x["to"]):
            x["to"] = st["end"]
    for d in docs:
        st = d["st"]
        if st.get("denied"):
            x = per.get((st["s"], st["p"], st["v"]))
            if x and (x["from"] or "") < st["denied"] and (x["to"] is None or st["denied"] < x["to"]):
                x["to"] = st["denied"]
    out: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for x in per.values():
        out.setdefault((x["s"], x["p"]), []).append(x)
    for (s, p), xs in out.items():
        xs.sort(key=lambda x: x["from"] or "")
        if not xs[0]["many"]:
            for i, x in enumerate(xs):
                nxt = next((y["from"] for y in xs[i + 1:] if y["from"] and y["from"] > (x["from"] or "")), None)
                if nxt and (x["to"] is None or nxt < x["to"]):
                    x["to"] = nxt
    return out


def value_at(tl: list[dict[str, Any]], day: str) -> set[str]:
    return {x["v"] for x in tl if bt.contains(x["from"], x["to"], day) and (x["from"] or x["to"])}


# ---- running it ----------------------------------------------------------------------------------------

class Run:
    def __init__(self, backend: Any, svc: Service | None = None):
        self.svc = svc or Service(S.Store("sqlite://"), backend)
        self.st = self.svc.store
        H.seed_gold_ontology(self.st, H.Gold(G.generate("saas_support")))
        self.doc_ids: dict[str, str] = {}

    def read(self, d: dict[str, Any]) -> None:
        did = self.svc.ingest_content({"id": d["ref"], "date": d["date"], "title": d["ref"],
                                       "turns": [{"speaker": "Dana Agent", "role": "agent", "text": d["text"]}]}, "transcript_json", d["ref"])
        self.doc_ids[d["ref"]] = did
        r = self.svc.run("population", doc_ids=[did])
        assert r["status"] == "done", r["error"]

    def names(self) -> dict[str, str]:
        return {e["id"]: e["name"] for e in self.st.raw_rows(S.entities)}

    def facts(self, rows: list[dict[str, Any]] | None = None) -> list[tuple]:
        """Live asserted facts as (subject, property, value, from, to), names instead of ids."""
        nm = self.names()
        rows = rows if rows is not None else self.st.rows(S.assertions)
        return sorted((nm.get(a["subject_id"], "?"), a["property_id"], nm.get(a["object_id"]) or str(a["value_norm"]),
                       a["valid_from"] or "", a["valid_to"] or "")
                      for a in rows if a["status"] in S.LIVE_STATES and a["assertion_status"] == "asserted")

    def log_state(self) -> dict[str, str]:
        with self.st.raw_engine.connect() as c:
            return {r.vid: hashlib.sha256(json.dumps([r.kind, r.id, r.valid_from, r.valid_to, r.tx_from, r.data], sort_keys=True,
                                                     default=str).encode()).hexdigest()[:16] + ("|" + (r.tx_to or ""))
                    for r in c.execute(S.versions.select())}


def _append_only(before: dict[str, str], after: dict[str, str]) -> int:
    """Versions that vanished, changed content, or had a closed tx_to moved."""
    bad = 0
    for vid, sig in before.items():
        if vid not in after:
            bad += 1
            continue
        (h0, t0), (h1, t1) = sig.split("|"), after[vid].split("|")
        if h0 != h1 or (t0 and t0 != t1):
            bad += 1
    return bad


def run_temporal(make_backend: Any, seed: int = 11, orders: int = 4, log: Any = print) -> dict[str, Any]:
    world = build_world(seed)
    docs = sorted(world["docs"], key=lambda d: (d["date"], d["ref"]))
    gold = knowable(docs)
    res: dict[str, Any] = {"seed": seed, "documents": len(docs), "resolver": resolver_accuracy()}

    # -- A. read in date order, one call at a time; remember what was believed after each ---------------
    a = Run(make_backend())
    steps, append_bad, prev_log = [], 0, {}
    for i, d in enumerate(docs):
        a.read(d)
        now_log = a.log_state()
        append_bad += _append_only(prev_log, now_log)
        prev_log = now_log
        steps.append({"tx": bt.micros(dt.datetime.fromtimestamp(a.st._last_us / 1e6, dt.timezone.utc)), "facts": a.facts(), "n": i + 1})
    log(f"temporal: read {len(docs)} calls in date order")
    final = a.facts()
    want = sorted((s, p, x["v"], x["from"] or "", x["to"] or "") for (s, p), xs in gold.items() for x in xs)
    got_set, want_set = set(final), set(want)
    res["intervals"] = {"gold": len(want_set), "predicted": len(got_set), "exact": len(got_set & want_set),
                        "precision": round(len(got_set & want_set) / max(1, len(got_set)), 4),
                        "recall": round(len(got_set & want_set) / max(1, len(want_set)), 4),
                        "missed": sorted(want_set - got_set)[:10], "spurious": sorted(got_set - want_set)[:10]}
    closed_gold = {(s, p, v) for s, p, v, f, t in want if t}
    closed_pred = {(s, p, v) for s, p, v, f, t in final if t}
    res["closure"] = {"precision": round(len(closed_gold & closed_pred) / max(1, len(closed_pred)), 4),
                      "recall": round(len(closed_gold & closed_pred) / max(1, len(closed_gold)), 4), "gold_closed": len(closed_gold)}

    # as-of along valid time, through the view that every read route uses
    nm = a.names()
    ids = {v: k for k, v in nm.items()}
    probes = []
    for (s, p), xs in gold.items():
        days = sorted({d2 for x in xs for b in (x["from"], x["to"]) if b for d2 in (_plus(b, -1), b, _plus(b, 1))})
        probes += [(s, p, day) for day in days[:: max(1, len(days) // 6)]]
    ok = multi = 0
    for s, p, day in probes:
        with S.view(valid_at=day):
            rows = a.st.rows(S.assertions, S.assertions.c.subject_id == ids.get(s, ""), S.assertions.c.property_id == p,
                             S.assertions.c.status == "committed", S.assertions.c.assertion_status == "asserted")
        vals = {nm.get(r["object_id"]) or str(r["value_norm"]) for r in rows}
        ok += vals == value_at(gold[(s, p)], day)
        multi += p != "uses" and len(vals) > 1
    res["as_of_valid"] = {"probes": len(probes), "accuracy": round(ok / max(1, len(probes)), 4)}
    res["one_value_at_a_time"] = {"violations": multi}

    # both axes: at every step k, what did we believe then about each probe day? compare with what calls 1..k justify
    ok = n = repro_bad = 0
    for stp in steps:
        snap = [v["data"] for v in a.st.temporal.snapshot("assertions", None, stp["tx"])]
        if a.facts(snap) != stp["facts"]:
            repro_bad += 1
        gk = knowable(docs[: stp["n"]])
        if stp["n"] % 4 and stp["n"] != len(docs):
            continue
        for s, p, day in probes[::3]:
            vals = {nm.get(v["data"]["object_id"]) or str(v["data"]["value_norm"])
                    for v in a.st.temporal.snapshot("assertions", day, stp["tx"])
                    if v["data"]["subject_id"] == ids.get(s) and v["data"]["property_id"] == p
                    and v["data"]["status"] in S.LIVE_STATES and v["data"]["assertion_status"] == "asserted"}
            ok += vals == value_at(gk.get((s, p), []), day)
            n += 1
    res["as_of_both_axes"] = {"probes": n, "accuracy": round(ok / max(1, n), 4)}
    res["past_reproducible"] = {"steps": len(steps), "mismatches": repro_bad}
    res["append_only"] = {"violations": append_bad}

    # diff: moving from point a to point b must turn snapshot(a) into snapshot(b)
    rng, diff_bad, pts = random.Random(seed), 0, [s_["tx"] for s_ in steps]
    for _ in range(25):
        p1, p2 = bt.Point(rng.choice([None, "2026-04-01", "2026-07-15"]), rng.choice(pts)), bt.Point(rng.choice([None, "2026-05-20"]), rng.choice(pts))
        dd = a.st.temporal.diff("assertions", p1, p2)
        s1 = {v["id"]: v["vid"] for v in a.st.temporal.snapshot("assertions", p1.valid_at, p1.tx_at)}
        s2 = {v["id"]: v["vid"] for v in a.st.temporal.snapshot("assertions", p2.valid_at, p2.tx_at)}
        for v in dd["removed"]:
            s1.pop(v["id"], None)
        for v in dd["added"]:
            s1[v["id"]] = v["vid"]
        for c_ in dd["changed"]:
            s1[c_["id"]] = c_["to_vid"]
        diff_bad += s1 != s2
    res["diff_consistent"] = {"pairs": 25, "mismatches": diff_bad}

    # -- B. other orders: the valid-time result must not depend on the order sources arrive ---------------
    differ = 0
    for k in range(orders):
        o = Run(make_backend())
        seq = list(docs)
        random.Random(seed + k + 1).shuffle(seq) if k else seq.reverse()
        for d in seq:
            o.read(d)
        if o.facts() != final:
            differ += 1
            res.setdefault("order_examples", []).append({"order": k, "only_here": sorted(set(o.facts()) - got_set)[:5],
                                                         "only_in_date_order": sorted(got_set - set(o.facts()))[:5]})
    res["order_invariance"] = {"orders": orders, "different": differ}
    log(f"temporal: {orders} other arrival orders, {differ} differ")

    # -- C. people in the loop: what a person fixed must survive every later run -------------------------
    h = Run(make_backend())
    half = len(docs) // 2
    for d in docs[:half]:
        h.read(d)
    from ..temporal_api import ValidityIn, set_fact_validity

    live = [x for x in h.st.rows(S.assertions) if x["status"] == "committed" and x["assertion_status"] == "asserted"]
    touched = []
    for x in live[:6]:
        set_fact_validity(h.svc, x["id"], ValidityIn(valid_from="2025-12-01", valid_to=None, reviewer="dana", reason="eval"))
        touched.append(x["id"])
    for x in live[6:10]:
        h.svc.review.tag("fact", x["id"], "ACCEPTED", "dana")
        touched.append(x["id"])
    for x in live[10:13]:
        h.svc.review.tag("fact", x["id"], "REJECTED", "dana")
        touched.append(x["id"])
    for d in docs[half:]:
        h.read(d)
    lock_bad = 0
    for fid in touched:
        locked_at = None
        for v in h.st.temporal.history("assertions", fid):
            if locked_at is not None and v["author_kind"] != "human" and any(
                    k in v["changed"] for k in ("valid", "valid_from", "valid_to", "status", "object_id", "value", "value_norm", "property_id")):
                lock_bad += 1
            if v["data"].get("locked") and v["author_kind"] == "human":
                locked_at = v["tx_from"]
    res["human_edits_kept"] = {"facts_edited": len(touched), "overwritten_by_agent": lock_bad}

    # effective-dated rename: the old name holds before the day, the new one after, both believed now
    e = h.st.rows(S.entities, limit=1)[0]
    with h.st.acting("human", "dana", "renamed in the world"):
        h.st.update(S.entities, S.entities.c.id == e["id"], _effective="2026-05-01", name=e["name"] + " Group")
    with S.view(valid_at="2026-04-01"):
        before = h.st.get(S.entities, e["id"])
    with S.view(valid_at="2026-06-01"):
        after = h.st.get(S.entities, e["id"])
    res["effective_dated_change"] = {"ok": bool(before and after and before["name"] == e["name"] and after["name"] == e["name"] + " Group")}

    # merging two entities leaves duplicate facts; they must fold into one with all evidence kept
    ev_before = h.st.count(S.evidence)
    accs = [x for x in h.st.active_entities() if x["name"] in world["accounts"]][:2]
    h.svc.review.merge_entities(accs[0]["id"], accs[1]["id"], "dana")
    dup = len(__import__("ontosvc.dedupe", fromlist=["x"]).find_duplicates(h.st))
    res["duplicates"] = {"left_after_merge": dup, "evidence_before": ev_before, "evidence_after": h.st.count(S.evidence),
                         "merged_facts": h.st.count(S.assertions, S.assertions.c.status == "merged")}

    # deleting a source: nothing derived only from it stays believed, and the belief before the deletion is intact
    target = docs[0]
    t_before = bt.micros(dt.datetime.fromtimestamp(h.st._last_us / 1e6, dt.timezone.utc))
    facts_before = h.facts()
    log_before = h.log_state()
    out = delete_document(h.st, h.doc_ids[target["ref"]], "dana")
    did = h.doc_ids[target["ref"]]
    orphans = sum(1 for x in h.st.rows(S.assertions) if x["status"] in ("committed", "pending", "superseded") and x["origin"] == "agent"
                  and not x["locked"] and not h.st.evidence_for(x["id"]))
    left = h.st.count(S.evidence, S.evidence.c.doc_id == did) + h.st.count(S.mentions, S.mentions.c.doc_id == did) + \
        h.st.count(S.documents, S.documents.c.id == did)
    with S.view(tx_at=t_before):
        still = h.facts() == facts_before and h.st.count(S.documents, S.documents.c.id == did) == 1
    res["source_deletion"] = {"cascade": {k: v for k, v in out.items() if k != "documents"}, "derived_rows_left": left,
                              "facts_without_source": orphans, "belief_before_deletion_intact": still,
                              "append_only_violations": _append_only(log_before, h.log_state())}

    # the structural invariants, on every store used
    inv = {}
    for name, r in (("date_order", a), ("with_people", h)):
        bad = r.st.temporal.check([t for t in S.md.sorted_tables if r.st.versioned(t)])
        inv[name] = {k: len(v) for k, v in bad.items()}
        if any(bad.values()):
            res.setdefault("invariant_examples", {})[name] = {k: v[:5] for k, v in bad.items() if v}
    res["invariants"] = inv
    res["versions"] = {"date_order": len(prev_log), "per_fact": round(len([1 for v in a.st.temporal.range("assertions", limit=10**7)]) /
                                                                     max(1, a.st.count(S.assertions)), 2)}
    res["gates"] = gates(res)
    res["summary"] = {"passed": sum(g["passed"] for g in res["gates"]), "total": len(res["gates"]),
                      "hard_gates_passed": all(g["passed"] for g in res["gates"] if g["kind"] == "hard"),
                      "failed": [g["gate"] for g in res["gates"] if not g["passed"]]}
    return res


def gates(r: dict[str, Any]) -> list[dict[str, Any]]:
    inv = sum(n for d in r["invariants"].values() for n in d.values())
    spec = [
        ("B1 Nothing is lost: versions are only ever appended or closed", "hard", r["append_only"]["violations"] + r["source_deletion"]["append_only_violations"], "<=", 0),
        ("B2 No point of the plane has two states (and tables equal open versions)", "hard", inv, "<=", 0),
        ("B3 The past is reproducible: as-of at each step equals what was recorded then", "hard", r["past_reproducible"]["mismatches"], "<=", 0),
        ("B4 Arrival order does not change the valid-time result", "hard", r["order_invariance"]["different"], "<=", 0),
        ("B5 A person's edit is never overwritten by an agent", "hard", r["human_edits_kept"]["overwritten_by_agent"], "<=", 0),
        ("B6 One value at a time for single-valued properties", "hard", r["one_value_at_a_time"]["violations"], "<=", 0),
        ("B7 Diff between two points turns one snapshot into the other", "hard", r["diff_consistent"]["mismatches"], "<=", 0),
        ("B8 Source deletion cascades and keeps the earlier belief", "hard",
         r["source_deletion"]["derived_rows_left"] + r["source_deletion"]["facts_without_source"] + (0 if r["source_deletion"]["belief_before_deletion_intact"] else 1), "<=", 0),
        ("B9 Duplicate facts are merged with all evidence kept", "hard",
         r["duplicates"]["left_after_merge"] + max(0, r["duplicates"]["evidence_before"] - r["duplicates"]["evidence_after"] - r["duplicates"]["merged_facts"]), "<=", 0),
        ("B10 An effective-dated change shows the old state before its day", "hard", 0 if r["effective_dated_change"]["ok"] else 1, "<=", 0),
        ("B11 Valid intervals exactly right, precision", "soft", r["intervals"]["precision"], ">=", 0.95),
        ("B12 Valid intervals exactly right, recall", "soft", r["intervals"]["recall"], ">=", 0.95),
        ("B13 As-of accuracy along valid time", "soft", r["as_of_valid"]["accuracy"], ">=", 0.97),
        ("B14 As-of accuracy on both axes", "soft", r["as_of_both_axes"]["accuracy"], ">=", 0.97),
        ("B15 Ended facts are closed, precision", "soft", r["closure"]["precision"], ">=", 0.95),
        ("B16 Ended facts are closed, recall", "soft", r["closure"]["recall"], ">=", 0.95),
        ("B17 Time expressions resolved", "soft", r["resolver"]["accuracy"], ">=", 0.9),
    ]
    return [{"gate": g, "kind": k, "value": v, "op": op, "threshold": t, "passed": bool(v <= t if op == "<=" else v >= t)} for g, k, v, op, t in spec]


def markdown(r: dict[str, Any]) -> str:
    rows = "\n".join(f"| {g['gate']} | {g['kind']} | {g['value']} | {g['op']} {g['threshold']} | {'pass' if g['passed'] else '**FAIL**'} |" for g in r["gates"])
    return (f"Temporal gates: {r['summary']['passed']} of {r['summary']['total']} pass "
            f"({r['documents']} dated calls, seed {r['seed']}, {r['order_invariance']['orders']} extra arrival orders).\n\n"
            f"| Gate | Kind | Value | Threshold | Result |\n| --- | --- | --- | --- | --- |\n{rows}\n")
