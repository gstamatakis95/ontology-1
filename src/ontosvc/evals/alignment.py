"""How good are the suggested mappings to standard vocabularies? A labelled set and the metrics over it.

The labelled set covers the two synthetic demo domains: for every learned class and property, and for each of
the two shipped vocabularies, the standard terms a careful reviewer would accept (`ok`), terms that are
defensible but a matter of taste (`maybe`, left out of every score), or nothing at all, when the vocabulary
simply has no such concept. Each (element, vocabulary) pair is one *slot*.

    hit@1, hit@3, MRR      over slots that have an accepted term: where does the matcher rank it
    suggestion precision   of the slots where the matcher puts a term forward (confidence >= 0.5), how many are right
    suggestion recall      of the slots that have an accepted term, how many get it put forward
    restraint              of the slots with no acceptable term, how many are left without a suggestion
    ECE                    calibration of the confidence of the top candidate (5 equal-width bins)

The labels were written by the author of the matcher (Claude) by reading the two vocabularies, not by an
independent annotator, and the confidence curve was fitted on the SaaS domain; the insurance domain is the held-out one.
"""
from __future__ import annotations

import math
from typing import Any

from ..align import vocab as V
from ..align.matcher import SUGGEST_AT, Matcher, get_index
from ..ontology import Ontology

S, F = "schema", "fibo"
PERSON = ["fibo-fnd-aap-ppl:Person"]
ORG = ["cmns-org:Organization"]
POLICY = ["fibo-fbc-dae-gty:InsurancePolicy"]
# (kind, label) -> {vocab: (ok, maybe)}; a vocabulary that is not named has no acceptable term
GOLD: dict[str, dict[tuple[str, str], dict[str, tuple[list[str], list[str]]]]] = {
    "saas_support": {
        ("class", "account"): {S: (["schema:Organization"], ["schema:Corporation"]),
                               F: ([*ORG, "fibo-fnd-pas-pas:Customer", "fibo-fnd-pas-pas:Client"], ["cmns-org:FormalOrganization"])},
        ("class", "bug"): {},
        ("class", "competitor"): {S: (["schema:Organization", "schema:Corporation"], []), F: (ORG, ["cmns-org:FormalOrganization"])},
        ("class", "contact"): {S: (["schema:Person"], []), F: ([*PERSON, "fibo-fnd-aap-ppl:Contact"], [])},
        ("class", "feature"): {F: ([], ["cmns-org:Capability"])},
        ("class", "feature request"): {F: ([], ["fibo-fnd-arr-rep:Request"])},
        ("class", "integration"): {S: ([], ["schema:SoftwareApplication"]), F: ([], ["cmns-org:Capability"])},
        ("class", "issue"): {},
        ("class", "outage"): {},
        ("class", "person"): {S: (["schema:Person"], []), F: (PERSON, [])},
        ("class", "plan"): {S: ([], ["schema:Offer", "schema:Product", "schema:Service"]), F: ([], ["fibo-fnd-pas-pas:Product"])},
        ("class", "region"): {S: (["schema:DefinedRegion", "schema:Place", "schema:AdministrativeArea"], []),
                              F: (["cmns-loc:GeographicRegion", "cmns-loc:Region"], ["cmns-loc:Territory"])},
        ("class", "support agent"): {S: (["schema:Person"], []), F: (PERSON, ["fibo-fnd-org-fm:Employee"])},
        ("class", "team"): {S: ([], ["schema:Organization"]), F: (["cmns-org:OrganizationalSubUnit"], ORG)},
        ("class", "ticket"): {},
        ("property", "account"): {S: ([], ["schema:customer"])},
        ("property", "annual contract value"): {},
        ("property", "breaks"): {F: ([], ["cmns-pts:directlyAffects"])},
        ("property", "comparing us with"): {},
        ("property", "email"): {S: (["schema:email"], []), F: (["fibo-fnd-plc-vrt:hasElectronicMailAddress"], [])},
        ("property", "filed on"): {S: ([], ["schema:dateCreated", "schema:dateIssued"])},
        ("property", "from"): {S: (["schema:worksFor"], []), F: (["fibo-fnd-org-fm:isEmployedBy"], [])},
        ("property", "job title"): {S: (["schema:jobTitle"], [])},
        ("property", "monthly price"): {S: (["schema:price"], []), F: (["fibo-fnd-acc-cur:hasPrice"], ["fibo-loan-ln-ln:hasCost"])},
        ("property", "operates out of"): {S: (["schema:location", "schema:areaServed"], []), F: ([], ["cmns-loc:hasCoverageArea", "cmns-org:isDomiciledIn"])},
        ("property", "owner"): {},
        ("property", "priority"): {},
        ("property", "relies on"): {F: ([], ["cmns-cxtdsg:uses"])},
        ("property", "renewal date"): {F: ([], ["fibo-fbc-fct-breg:hasRenewalDate"])},
        ("property", "seat count"): {},
        ("property", "severity"): {},
        ("property", "status"): {S: ([], ["schema:status"])},
        ("property", "subscribes to"): {},
        ("property", "team"): {S: (["schema:memberOf"], []), F: (["cmns-col:isMemberOf"], [])},
    },
    "insurance_claims": {
        ("class", "adjuster"): {S: ([], ["schema:Person"]), F: ([], ["cmns-pts:Party", "fibo-fnd-org-fm:Employee"])},
        ("class", "auto policy"): {F: (POLICY, [])},
        ("class", "claim"): {F: (["fibo-fnd-law-lcap:Claim"], [])},
        ("class", "contractor"): {S: (["schema:GeneralContractor", "schema:HomeAndConstructionBusiness", "schema:LocalBusiness", "schema:Organization"],
                                      ["schema:AutoRepair", "schema:RoofingContractor"]), F: (["fibo-fnd-pas-pas:Supplier"], ORG)},
        ("class", "coverage"): {},
        ("class", "home policy"): {F: (POLICY, [])},
        ("class", "office"): {S: ([], ["schema:Place", "schema:LocalBusiness"]), F: ([], ["fibo-be-le-fbo:Branch", "cmns-loc:Location", "cmns-loc:PhysicalLocation"])},
        ("class", "party"): {F: (["cmns-pts:Party"], []), S: ([], ["schema:Person", "schema:Organization"])},
        ("class", "policy"): {F: (POLICY, [])},
        ("class", "policyholder"): {F: (["fibo-fbc-dae-gty:Policyholder"], []), S: ([], ["schema:Person"])},
        ("property", "adjuster"): {},
        ("property", "annual premium"): {F: ([], ["fibo-ind-mkt-bas:hasPremium", "fibo-loan-ln-ln:hasCost"])},
        ("property", "carries"): {},
        ("property", "claim amount"): {S: ([], ["schema:amount"]), F: ([], ["fibo-fnd-acc-cur:hasAmount", "fibo-fnd-acc-cur:hasMonetaryAmount"])},
        ("property", "deductible"): {},
        ("property", "email"): {S: (["schema:email"], []), F: (["fibo-fnd-plc-vrt:hasElectronicMailAddress"], [])},
        ("property", "excludes"): {},
        ("property", "expiry date"): {S: ([], ["schema:expires", "schema:validThrough"]),
                                      F: (["fibo-fnd-arr-doc:hasExpirationDate", "fibo-fbc-fct-breg:hasExpiryDate"], [])},
        ("property", "invokes"): {},
        ("property", "made against"): {},
        ("property", "made under"): {},
        ("property", "office"): {S: (["schema:workLocation"], [])},
        ("property", "policyholder"): {F: ([], ["fibo-fnd-rel-rel:isHeldBy"])},
        ("property", "rating"): {S: ([], ["schema:ratingValue", "schema:aggregateRating"]), F: ([], ["fibo-fnd-arr-rt:hasRating", "fibo-fnd-arr-rt:hasRatingScore"])},
        ("property", "status"): {S: ([], ["schema:status"])},
    },
}


def check_gold() -> list[str]:
    """Every term named in the labelled set must exist in the shipped vocabularies."""
    return [f"{dom}: {key}: {t}" for dom, g in GOLD.items() for key, by in g.items() for ok, maybe in by.values()
            for t in ok + maybe if V.find(t) is None]


def slots(o: Ontology, domain: str, embedder: str | None = None) -> list[dict[str, Any]]:
    """One row per (element, vocabulary): the ranked candidates and what the labels say about them."""
    gold, res = GOLD[domain], Matcher(o, get_index(embedder), top_k=10).run()
    out = []
    for el in [*o.active_classes(), *o.active_properties()]:
        kind = "class" if el.id in o.classes else "property"
        if (kind, el.label) not in gold:
            continue
        for vid in (S, F):
            ok, maybe = gold[(kind, el.label)].get(vid, ([], []))
            cands = res[el.id].get(vid, [])
            top = cands[0] if cands else None
            rank = next((i + 1 for i, c in enumerate(cands) if c.term.id in ok), None)
            out.append({"domain": domain, "kind": kind, "label": el.label, "vocab": vid, "ok": ok, "maybe": maybe,
                        "top": top.term.id if top else None, "conf": top.confidence if top else 0.0, "raw": top.raw if top else 0.0,
                        "inherited": bool(top and top.signals.get("inherited")), "rank": rank,
                        "verdict": None if top is None else "maybe" if top.term.id in maybe else top.term.id in ok})
    return out


def metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    pos = [r for r in rows if r["ok"]]
    neg = [r for r in rows if not r["ok"] and not r["maybe"]]
    put = [r for r in rows if r["top"] and r["conf"] >= SUGGEST_AT and r["verdict"] != "maybe"]
    judged = [r for r in rows if r["top"] and r["verdict"] != "maybe"]
    bins: list[list[dict[str, Any]]] = [[] for _ in range(5)]
    for r in judged:
        bins[min(4, int(r["conf"] * 5))].append(r)
    ece = sum(len(b) * abs(sum(x["conf"] for x in b) / len(b) - sum(1 for x in b if x["verdict"] is True) / len(b)) for b in bins if b)
    d = lambda a, b: round(a / b, 3) if b else None  # noqa: E731
    return {"slots": len(rows), "with_accepted_term": len(pos), "with_no_term": len(neg),
            "hit@1": d(sum(1 for r in pos if r["rank"] == 1), len(pos)),
            "hit@3": d(sum(1 for r in pos if r["rank"] and r["rank"] <= 3), len(pos)),
            "mrr": d(sum(1 / r["rank"] for r in pos if r["rank"]), len(pos)),
            "suggested": len(put), "suggestion_precision": d(sum(1 for r in put if r["verdict"] is True), len(put)),
            "suggestion_recall": d(sum(1 for r in pos if r["rank"] == 1 and r["conf"] >= SUGGEST_AT), len(pos)),
            "restraint": d(sum(1 for r in neg if not r["top"] or r["conf"] < SUGGEST_AT), len(neg)),
            "ece": d(ece, len(judged)), "judged": len(judged)}


GATES = [("hit@1", ">=", 0.70), ("hit@3", ">=", 0.80), ("suggestion_precision", ">=", 0.80), ("suggestion_recall", ">=", 0.60),
         ("restraint", ">=", 0.85), ("ece", "<=", 0.15)]


def gates(m: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"metric": k, "op": op, "threshold": th, "value": m[k],
             "pass": m[k] is not None and (m[k] >= th if op == ">=" else m[k] <= th)} for k, op, th in GATES]


def demo_ontology(domain: str) -> Ontology:
    """The ontology the heuristic agents learn from the synthetic corpus of a domain (what `ontosvc demo` shows)."""
    from ..config import Settings
    from ..service import Service
    from . import gold as G
    from . import harness as H

    s = Settings.from_env()
    s.database_url, s.backend = "sqlite://", "heuristic"
    svc = Service(settings=s)
    g = H.Gold(G.generate(domain))
    H.ingest_gold(svc.store, g, g.data["documents"])
    svc.run("discovery")
    return svc.store.ontology()


def run(embedder: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"embedder": get_index(embedder).embedder.name, "missing_terms": check_gold(), "domains": {}, "rows": []}
    for dom in GOLD:
        rows = slots(demo_ontology(dom), dom, embedder)
        out["rows"] += rows
        out["domains"][dom] = metrics(rows)
    out["all"] = metrics(out["rows"])
    out["gates"] = gates(out["all"])
    return out


def fit(rows: list[dict[str, Any]], steps: int = 4000, lr: float = 0.5) -> tuple[float, float]:
    """Platt scaling of the raw score of the top candidate against the labels (plain gradient descent)."""
    data = [(r["raw"], 1.0 if r["verdict"] is True else 0.0) for r in rows if r["top"] and r["verdict"] != "maybe" and not r["inherited"]]
    a, b = 5.0, -2.5
    for _ in range(steps):
        ga = gb = 0.0
        for x, y in data:
            p = 1 / (1 + math.exp(-(a * x + b)))
            ga += (p - y) * x
            gb += p - y
        a, b = a - lr * (ga / len(data) + 0.002 * a), b - lr * gb / len(data)
    return round(a, 2), round(b, 2)
