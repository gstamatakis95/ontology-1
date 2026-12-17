"""Removing a source, and everything derived from it.

Deleting a document is a statement on the transaction axis: from now on we no longer believe what only that
document told us. Nothing is erased. The document, its segments, chunks, mentions and evidence leave current
belief (their versions get `tx_to`), facts that lose their last piece of evidence are retracted, facts that
keep other evidence lose only that support, timelines that a retracted fact had cut are joined again, and
entities left with no mention and no fact are set aside as orphaned. Asking what was believed before the
deletion still returns all of it. `purge=True` additionally erases the stored text of the source from the
version log, for the case where the content itself must go.

What a person locked is never retracted by the cascade: it gets a review item saying its source is gone.
"""
from __future__ import annotations

from typing import Any

import sqlalchemy as sa

from . import store as S

_EXPLICIT_END = ("until", "from_to", "ended")  # a backend that read an end names its rule "backend+until"


def retime(store: S.Store, subject_id: str, property_id: str) -> int:
    """Re-derive where each value of a functional property ends after its timeline lost or gained a member:
    an agent's value ends where the next one starts, unless its own wording gave the end."""
    facts = [a for a in store.rows(S.assertions, S.assertions.c.subject_id == subject_id, S.assertions.c.property_id == property_id,
                                   S.assertions.c.status.in_(["committed", "superseded"]))
             if a["assertion_status"] == "asserted" and a["valid_from"]]
    facts.sort(key=lambda a: a["valid_from"])
    n = 0
    for i, a in enumerate(facts):
        rule = ((a["features"] or {}).get("temporal") or {}).get("rule", "")
        if a["locked"] or any(k in rule for k in _EXPLICIT_END):
            continue
        nxt = next((b["valid_from"] for b in facts[i + 1:] if b["valid_from"] > a["valid_from"]), None)
        if nxt != a["valid_to"]:
            from .bitemporal import today

            store.update(S.assertions, S.assertions.c.id == a["id"], valid_to=nxt,
                         status="superseded" if nxt and nxt <= today() else "committed")
            n += 1
    return n


def delete_document(store: S.Store, doc_id: str, author: str = "reviewer", author_kind: str = "human", purge: bool = False,
                    all_revisions: bool = True) -> dict[str, Any]:
    doc = store.get(S.documents, doc_id)
    if doc is None:
        raise KeyError(doc_id)
    docs = [d for d in store.rows(S.documents, S.documents.c.source_ref == doc["source_ref"])] if all_revisions else [doc]
    ids = [d["id"] for d in docs]
    out: dict[str, Any] = {"documents": ids, "evidence": 0, "mentions": 0, "facts_retracted": 0, "facts_kept": 0,
                           "facts_flagged": 0, "entities_orphaned": 0, "timelines_rejoined": 0}
    onto = store.ontology()
    with store.acting(author_kind, author, f"source {doc['source_ref']} deleted", atomic=True):
        ev = store.rows(S.evidence, S.evidence.c.doc_id.in_(ids))
        targets = {e["target_id"] for e in ev}
        ents = {m["entity_id"] for m in store.rows(S.mentions, S.mentions.c.doc_id.in_(ids)) if m["entity_id"]}
        out["evidence"] = store.delete(S.evidence, S.evidence.c.doc_id.in_(ids))
        out["mentions"] = store.delete(S.mentions, S.mentions.c.doc_id.in_(ids))
        for t in (S.chunks, S.segments, S.pii_map, S.unmapped):
            store.delete(t, t.c.doc_id.in_(ids))
        store.delete(S.documents, S.documents.c.id.in_(ids))
        for it in store.rows(S.review_items, S.review_items.c.status == "open"):
            if (it["payload"] or {}).get("doc_id") in ids and it["target_id"] not in targets:
                store.update(S.review_items, S.review_items.c.id == it["id"], status="superseded")
        removed, timelines = [], set()
        dates: dict[str, Any] = {}
        for aid in sorted(targets):
            a = store.get(S.assertions, aid)
            if a is None or a["status"] in ("retracted", "rejected", "merged"):
                continue
            left = len(store.evidence_for(aid))
            ents.update(x for x in (a["subject_id"], a["object_id"]) if x)
            if left:
                vals: dict[str, Any] = {"features": {**(a["features"] or {}), "support": left}}
                if not a["locked"] and not (a["features"] or {}).get("temporal") and a["valid_from"]:
                    # its start was the day of the deleted source: it now starts with the earliest source that is left
                    days = [dates.setdefault(e["doc_id"], ((store.get(S.documents, e["doc_id"]) or {}).get("meta") or {}).get("date"))
                            for e in store.evidence_for(aid)]
                    if all(days) and min(days) > a["valid_from"] and (a["valid_to"] is None or min(days) < a["valid_to"]):
                        vals["valid_from"] = min(days)
                        p = onto.properties.get(a["property_id"])
                        if p is not None and p.cardinality == "one" and a["assertion_status"] == "asserted":
                            timelines.add((a["subject_id"], a["property_id"]))
                store.update(S.assertions, S.assertions.c.id == aid, **vals)
                out["facts_kept"] += 1
            elif a["locked"] or a["origin"] == "human":
                store.insert(S.review_items, kind="orphaned", target_id=aid, status="open", confidence=a["confidence"], priority=0.9,
                             payload={"note": "the only source of this fact was deleted", "source_ref": doc["source_ref"]})
                out["facts_flagged"] += 1
            else:
                store.update(S.assertions, S.assertions.c.id == aid, status="retracted")
                store.update(S.review_items, (S.review_items.c.target_id == aid) & (S.review_items.c.status == "open"), status="superseded")
                store.log_abox({"op": "retract", "id": aid, "reason": "source deleted", "source_ref": doc["source_ref"]}, author_kind, author)
                removed.append(aid)
                p = onto.properties.get(a["property_id"])
                if p is not None and p.cardinality == "one" and a["assertion_status"] == "asserted":
                    timelines.add((a["subject_id"], a["property_id"]))
        out["facts_retracted"] = len(removed)
        out["timelines_rejoined"] = sum(retime(store, s, p) for s, p in sorted(timelines))
        try:  # facts another module closed because of a fact that is now gone
            from . import contradiction  # type: ignore[attr-defined]

            contradiction.on_facts_removed(store, removed)
        except (ImportError, AttributeError):
            pass
        for eid in sorted(ents):
            e = store.get(S.entities, eid)
            if e is None or e["status"] != "active" or e["locked"] or e["origin"] != "agent":
                continue
            if store.count(S.mentions, S.mentions.c.entity_id == eid) or store.count(
                    S.assertions, (S.assertions.c.subject_id == eid) | (S.assertions.c.object_id == eid),
                    S.assertions.c.status.in_(["committed", "pending", "superseded"])):
                continue
            store.update(S.entities, S.entities.c.id == eid, status="orphaned")
            out["entities_orphaned"] += 1
        store.log_abox({"op": "delete_document", "ids": ids, "source_ref": doc["source_ref"], "purge": purge}, author_kind, author)
    if purge:
        out["purged_versions"] = purge_text(store, ids)
    return out


def purge_text(store: S.Store, doc_ids: list[str]) -> int:
    """Erase the stored words of deleted sources from the version log: quotes, context, mention text, PII tokens.
    The versions stay (so counts and intervals still add up) with their text replaced by a marker. Irreversible."""
    V, n = S.versions, 0
    with store.raw_engine.begin() as c:
        for r in list(c.execute(sa.select(V.c.vid, V.c.kind, V.c.id, V.c.data).where(
                V.c.kind.in_(["documents", "evidence", "mentions", "segments", "chunks", "pii_map", "unmapped"])))):
            d = r.data or {}
            if d.get("doc_id") not in doc_ids and not (r.kind == "documents" and r.id in doc_ids):
                continue
            red = {k: ("[purged]" if k in ("quote", "context", "text", "title", "token", "label", "speaker", "heading") and v else v)
                   for k, v in d.items()}
            if r.kind == "documents":
                red["meta"] = {"date": (d.get("meta") or {}).get("date")}
            for k in [x for x in d if x.endswith("_sha") and d[x]]:
                c.execute(S.blobs.delete().where(S.blobs.c.sha == d[k]))
            c.execute(V.update().where(V.c.vid == r.vid).values(data=red))
            n += 1
    return n
