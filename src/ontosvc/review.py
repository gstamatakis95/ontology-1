"""Human review, correction and guidance.

Every reviewer action writes (1) typed ops to the log and (2) a rule, so the same mistake is
filtered on the next run. Human-edited elements are locked: agents can only open a proposal about
them. The review log doubles as the data for tier 5 (weighted edit cost, acceptance, calibration).
"""
from __future__ import annotations

from typing import Any

from . import store as S
from .backends.base import StepBackend
from .ontology import Ontology, OpError, apply_op, diff, touched
from .store import Store, now
from .text import new_id, norm_label
from .values import compatible, normalize

REASONS = ("wrong_type", "not_relevant", "hallucinated", "duplicate", "wrong_span", "wrong_value", "other")
# tier 5 edit-cost weights (starting guesses, to be calibrated against timed sessions)
WEIGHTS = {"accept": 0, "rename": 1, "edit_definition": 1, "retype": 2, "redomain": 2, "merge": 2, "split": 3,
           "move": 2, "delete": 1, "add": 3}


def op_signature(op: dict[str, Any], o: Ontology) -> str:
    """Label-based identity of a proposal, stable across runs (ids of new elements are not)."""
    def lab(x: Any) -> str:
        el = o.get(x) if isinstance(x, str) else None
        return norm_label(el.label if el else str(x or ""))

    k = op["op"]
    if k == "add_class":
        return f"add_class|{norm_label(op['label'])}"
    if k == "add_property":
        return f"add_property|{op.get('kind', 'object')}|{norm_label(op['label'])}|{lab(op['domain'])}"
    if k == "add_alias":
        return f"add_alias|{lab(op['target'])}|{norm_label(op['alias'].lstrip('~'))}"
    if k == "set_parent":
        return f"set_parent|{lab(op['target'])}|{lab(op.get('parent'))}"
    if k == "set_disjoint":
        return "set_disjoint|" + "|".join(sorted((lab(op["a"]), lab(op["b"]))))
    return k + "|" + "|".join(lab(op.get(f)) for f in ("target", "source", "property") if op.get(f))


class Review:
    def __init__(self, store: Store, backend: StepBackend | None = None):
        self.store, self.backend = store, backend

    # ---- change sets (TBox) ---------------------------------------------------------------
    def decide_changeset(self, cs_id: str, decisions: list[dict[str, Any]], reviewer: str,
                         accept_rest: bool = False) -> dict[str, Any]:
        """decisions: [{op_id, action: accept|reject|edit, op?: edited op, reason?: code, note?}]."""
        st = self.store
        cs = st.get(S.change_sets, cs_id)
        if cs is None:
            raise KeyError(cs_id)
        if cs["status"] in ("accepted", "rejected", "reverted", "reviewed"):
            raise ValueError(f"change set is already {cs['status']}")
        rows = st.rows(S.change_ops, S.change_ops.c.changeset_id == cs_id, order=S.change_ops.c.idx)
        if cs["status"] in ("applied", "partially_reviewed"):
            return self._correct_applied(cs_id, rows, decisions, reviewer, accept_rest)
        by_id = {d["op_id"]: d for d in decisions}
        onto = st.ontology()
        # label lookup that also covers elements this change set would add
        preview = onto.copy()
        for r in rows:
            try:
                apply_op(preview, r["op"], "seed")
            except OpError:
                pass
        to_apply: list[tuple[dict[str, Any], str]] = []
        outcome: dict[str, str] = {}
        for r in rows:
            if r["status"] != "proposed":
                continue
            d = by_id.get(r["id"]) or ({"action": "accept"} if accept_rest else None)
            if d is None:
                continue
            act = d["action"]
            if act == "accept":
                to_apply.append((r["op"], "agent"))
                outcome[r["id"]] = "accepted"
            elif act == "edit":
                edited = {**r["op"], **d["op"]}
                to_apply.append((edited, "human"))
                outcome[r["id"]] = "edited"
                self._rules_from_edit(r["op"], edited, preview, reviewer)
                st.update(S.change_ops, S.change_ops.c.id == r["id"], note=d.get("note"), op=edited,
                          reason=_edit_kind(r["op"], edited))
            elif act == "reject":
                outcome[r["id"]] = "rejected"
                reason = d.get("reason", "other")
                st.update(S.change_ops, S.change_ops.c.id == r["id"], reason=reason, note=d.get("note"))
                self._rules_from_reject(r["op"], preview, reviewer, reason)
            else:
                raise ValueError(f"unknown action {act}")
        applied, failed, version = st.apply_ops(to_apply, "agent", reviewer, cs_id)
        failed_ids = {id(op) for op, _ in failed}
        applied_iter = iter(to_apply)
        for r in rows:
            if r["id"] not in outcome:
                continue
            status = outcome[r["id"]]
            if status in ("accepted", "edited"):
                op, _ = next(applied_iter)
                if id(op) in failed_ids:
                    status = "skipped"
                    st.update(S.change_ops, S.change_ops.c.id == r["id"],
                              note=next(msg for o2, msg in failed if o2 is op))
            st.update(S.change_ops, S.change_ops.c.id == r["id"], status=status)
            self._tag_op(r["op"], status, reviewer)
        left = st.count(S.change_ops, S.change_ops.c.changeset_id == cs_id, S.change_ops.c.status == "proposed")
        status = "partially_decided" if left else ("accepted" if applied else "rejected")
        st.update(S.change_sets, S.change_sets.c.id == cs_id, status=status, decided_at=now(),
                  version_after=version if applied else None)
        migration = self.migrate(applied, reviewer) if applied else {}
        return {"changeset_id": cs_id, "status": status, "applied": len(applied), "version": version,
                "failed": [{"op": o2, "error": msg} for o2, msg in failed], "migration": migration}

    # ---- non-blocking flow: apply first, correct afterwards ---------------------------------
    def apply_changeset(self, cs_id: str, author: str) -> dict[str, Any]:
        """Apply every proposed op of an agent change set at once. Ops stay 'applied' until a person looks at them."""
        st = self.store
        rows = [r for r in st.rows(S.change_ops, S.change_ops.c.changeset_id == cs_id, order=S.change_ops.c.idx)
                if r["status"] == "proposed"]
        applied, failed, version = st.apply_ops([r["op"] for r in rows], "agent", author, cs_id)
        bad = {id(op): msg for op, msg in failed}
        ops_in = [r["op"] for r in rows]
        for r, op in zip(rows, ops_in):
            st.update(S.change_ops, S.change_ops.c.id == r["id"], status="skipped" if id(op) in bad else "applied",
                      note=bad.get(id(op)))
        st.update(S.change_sets, S.change_sets.c.id == cs_id, status="applied" if applied else "rejected", decided_at=now(),
                  version_after=version if applied else None)
        migration = self.migrate(applied, author) if applied else {}
        return {"changeset_id": cs_id, "status": "applied" if applied else "rejected", "applied": len(applied),
                "version": version, "failed": [{"op": o2, "error": msg} for o2, msg in failed], "migration": migration}

    def _correct_applied(self, cs_id: str, rows: list[dict[str, Any]], decisions: list[dict[str, Any]], reviewer: str,
                         accept_rest: bool) -> dict[str, Any]:
        """Review of a change set that is already live. accept confirms, edit and reject become human ops on top of
        the applied ones (so they lock what they touch), then instances are brought in line with the corrected schema."""
        st = self.store
        by_id = {d["op_id"]: d for d in decisions}
        onto = st.ontology()
        log = st.rows(S.oplog, S.oplog.c.changeset_id == cs_id, S.oplog.c.layer == "tbox", order=S.oplog.c.seq)
        fixes: list[dict[str, Any]] = []
        owner: dict[int, str] = {}
        outcome: dict[str, str] = {}
        rejected_ids = {r["op"].get("id") for r in rows if r["status"] == "applied" and r["op"]["op"] in ("add_class", "add_property")
                        and (by_id.get(r["id"]) or {}).get("action") == "reject"}
        for r in rows:
            if r["status"] != "applied":
                continue
            d = by_id.get(r["id"]) or ({"action": "accept"} if accept_rest else None)
            if d is None:
                continue
            act, op = d["action"], r["op"]
            before = next((x["inverse"] for x in log if x["op"] == op), {"elements": []})
            if act == "accept":
                outcome[r["id"]] = "accepted"
                continue
            if act == "edit":
                edited = {**op, **d["op"]}
                self._rules_from_edit(op, edited, onto, reviewer)
                new = _edit_ops(op, edited)
                st.update(S.change_ops, S.change_ops.c.id == r["id"], note=d.get("note"), op=edited, reason=_edit_kind(op, edited))
                outcome[r["id"]] = "edited"
            elif act == "reject":
                reason = d.get("reason", "other")
                st.update(S.change_ops, S.change_ops.c.id == r["id"], reason=reason, note=d.get("note"))
                self._rules_from_reject(op, onto, reviewer, reason)
                new = _undo_ops(op, before, onto, d.get("merge_into"), rejected_ids)
                outcome[r["id"]] = "rejected"
            else:
                raise ValueError(f"unknown action {act}")
            for n in new:
                owner[id(n)] = r["id"]
            fixes.extend(new)
        # properties go before the classes they use, so that a rejected class is no longer in use when it is deprecated
        rank = lambda o2: 0 if o2["op"] != "deprecate" else (1 if o2["target"] in onto.properties else 2)  # noqa: E731
        fixes.sort(key=rank)
        version, failed, applied = onto.version_str, [], []
        if fixes:
            fcs = st.insert(S.change_sets, status="accepted", kind="correction", author=reviewer, base_version=onto.version_str,
                            rationale=f"Review of applied change set {cs_id}", decided_at=now())
            applied, failed, version = st.apply_ops(fixes, "human", reviewer, fcs)
            st.insert_many(S.change_ops, [dict(changeset_id=fcs, idx=i, op=f, confidence=1.0, support=0, evidence=[],
                                               status="accepted" if any(f is a for a in applied) else "skipped",
                                               note=next((m for o2, m in failed if o2 is f), None)) for i, f in enumerate(fixes)])
            st.update(S.change_sets, S.change_sets.c.id == fcs, version_after=version if applied else None)
        by_row = {r["id"]: r for r in rows}
        for rid, status in outcome.items():
            st.update(S.change_ops, S.change_ops.c.id == rid, status=status)
            self._tag_op(by_row[rid]["op"], status, reviewer)
        for f, msg in failed:
            st.update(S.change_ops, S.change_ops.c.id == owner[id(f)], note=f"correction failed: {msg}")
        left = st.count(S.change_ops, S.change_ops.c.changeset_id == cs_id, S.change_ops.c.status == "applied")
        status = "partially_reviewed" if left else "reviewed"
        st.update(S.change_sets, S.change_sets.c.id == cs_id, status=status)
        migration = self.migrate(applied, reviewer) if applied else {}
        return {"changeset_id": cs_id, "status": status, "applied": len(applied), "version": version,
                "failed": [{"op": o2, "error": msg} for o2, msg in failed], "migration": migration,
                "revalidation": self.revalidate() if applied else {}}

    def _tag_op(self, op: dict[str, Any], status: str, reviewer: str) -> None:
        """Carry a decision on a schema op over to the review tag of the class or property it is about."""
        tag = {"accepted": "ACCEPTED", "edited": "REVIEWED", "rejected": "REJECTED"}.get(status)
        target = op.get("id") or op.get("target")
        if not tag or not target:
            return
        adds = op["op"] in ("add_class", "add_property")
        if tag == "REJECTED" and not adds and op["op"] != "deprecate":
            tag = "REVIEWED"  # a detail of the element was taken back, the element itself stays
        cur = self.store.tags().get(target)
        if tag == "ACCEPTED" and (not adds or cur in ("REVIEWED", "REJECTED")):
            return  # confirming one detail does not confirm the element, and never outranks an edit
        el = self.store.ontology().get(target)
        if el is not None:
            self.store.set_tag("class" if el.__class__.__name__ == "ClassDef" else "property", target, tag, reviewer)

    def tag(self, kind: str, target_id: str, tag: str, reviewer: str) -> dict[str, Any]:
        """Set a review tag by hand. ACCEPTED locks the target against later agent runs. REJECTED takes it out of
        the live view: a fact is rejected, an entity is set aside, a class or property is deprecated."""
        st = self.store
        if kind == "fact":
            a = st.get(S.assertions, target_id)
            if a is None:
                raise KeyError(target_id)
            if tag == "ACCEPTED":
                self._commit(a, reviewer)
            elif tag == "REJECTED":
                self._reject(a, reviewer, "other")
            else:
                st.set_tag(kind, target_id, tag, reviewer)
            st.update(S.review_items, (S.review_items.c.target_id == target_id) & (S.review_items.c.status == "open"),
                      status={"ACCEPTED": "accepted", "REJECTED": "rejected"}.get(tag, "superseded"), decided_by=reviewer, decided_at=now())
        elif kind == "entity":
            e = st.entity(target_id)
            if e is None:
                raise KeyError(target_id)
            st.set_tag(kind, e["id"], tag, reviewer)
            if tag == "ACCEPTED":
                st.update(S.entities, S.entities.c.id == e["id"], locked=True)
            elif tag == "REJECTED":
                st.update(S.entities, S.entities.c.id == e["id"], status="rejected", locked=True)
                for n in [e["name"], *(e["aliases"] or [])]:
                    st.add_rule("forbid_entity", {"name": n}, reviewer, "review")
                self.revalidate()
        elif kind in ("class", "property"):
            if st.ontology().get(target_id) is None:
                raise KeyError(target_id)
            if tag == "REJECTED":
                return self.human_ops([{"op": "deprecate", "target": target_id}], reviewer, "rejected in review")
            if tag == "ACCEPTED":
                st.apply_ops([{"op": "lock", "target": target_id}], "human", reviewer, None)
            st.set_tag(kind, target_id, tag, reviewer)
        else:
            raise ValueError(f"unknown kind {kind!r} (fact, entity, class, property)")
        return {"kind": kind, "id": target_id, "review": tag}

    def revalidate(self) -> dict[str, int]:
        """Bring agent facts in line with the current schema after a correction. A fact that no longer fits is held
        with a violation item, a held fact that now fits becomes available, and values are re-normalised when a
        datatype changed. Facts a person committed or edited are never touched."""
        st, o = self.store, self.store.ontology()
        ents = {e["id"]: e["class_id"] for e in st.active_entities()}
        out = {"held": 0, "released": 0, "renormalised": 0}
        for a in st.rows(S.assertions, S.assertions.c.status.in_(["committed", "pending"])):
            if a["locked"] or a["origin"] != "agent":
                continue
            p = o.properties.get(a["property_id"])
            if p is None or p.status == "deprecated":
                continue
            feats = dict(a["features"] or {})
            had = list(feats.get("violations") or [])
            if a["status"] == "pending" and not had:
                continue  # held for a conflict, not for the schema
            v: list[str] = []
            upd: dict[str, Any] = {}
            s_cls = ents.get(a["subject_id"])
            if s_cls is None or not o.is_a(s_cls, p.domain):
                v.append(f"domain: subject is not a {o.classes[p.domain].label}")
            if p.kind == "object":
                o_cls = ents.get(a["object_id"] or "")
                if o_cls is None or not o.is_a(o_cls, p.range):
                    v.append(f"range: object is not a {o.classes[p.range].label}")
            else:
                dtype, vn = normalize(a["value"], p.range if p.range != "string" else None)
                if p.range == "string" and dtype != "string":
                    vn = normalize(a["value"], None)[1]
                elif not compatible(p.range, dtype):
                    v.append(f"datatype: expected {p.range}, got {dtype}")
                if p.range == "enum" and p.enum_values and vn not in p.enum_values:
                    v.append(f"enum: {vn!r} not in {p.enum_values}")
                if v:
                    pass
                elif vn != a["value_norm"]:
                    upd["value_norm"] = vn
                    out["renormalised"] += 1
            if v and a["status"] == "committed":
                upd.update(status="pending", features={**feats, "violations": v})
                if not st.count(S.review_items, S.review_items.c.target_id == a["id"], S.review_items.c.status == "open"):
                    st.insert(S.review_items, kind="violation", target_id=a["id"], status="open", confidence=a["confidence"],
                              priority=0.7, payload={"violations": v, "cause": "schema correction"})
                out["held"] += 1
            elif not v and a["status"] == "pending":
                upd.update(status="committed", features={**feats, "violations": []})
                st.update(S.review_items, (S.review_items.c.target_id == a["id"]) & (S.review_items.c.status == "open") &
                          (S.review_items.c.kind == "violation"), status="superseded")
                out["released"] += 1
            if upd:
                st.update(S.assertions, S.assertions.c.id == a["id"], **upd)
        return out

    def _rules_from_reject(self, op: dict[str, Any], o: Ontology, reviewer: str, reason: str) -> None:
        st = self.store
        st.add_rule("rejected_op", {"signature": op_signature(op, o), "reason": reason}, reviewer, "changeset")
        if op["op"] == "add_class":
            st.add_rule("forbid_type", {"label": op["label"]}, reviewer, "changeset")
        elif op["op"] == "add_property":
            st.add_rule("forbid_property", {"label": op["label"]}, reviewer, "changeset")
        elif op["op"] == "add_alias":
            el = o.get(op["target"])
            if el is not None:
                st.add_rule("cannot_merge", {"a": op["alias"], "b": el.label}, reviewer, "changeset")

    def _rules_from_edit(self, before: dict[str, Any], after: dict[str, Any], o: Ontology, reviewer: str) -> None:
        st = self.store
        if before["op"] == "add_class":
            if norm_label(before["label"]) != norm_label(after["label"]):
                after.setdefault("aliases", list(before.get("aliases", [])))
                if before["label"] not in after["aliases"]:
                    after["aliases"] = [*after["aliases"], before["label"]]  # old label keeps mapping to the class
            if before.get("parent") != after.get("parent") and after.get("parent"):
                par = o.get(after["parent"])
                if par is not None:
                    st.add_rule("force_parent", {"child": after["label"], "parent": par.label}, reviewer, "changeset")
        if before["op"] == "set_parent" and before.get("parent") != after.get("parent"):
            child, par = o.get(after["target"]), o.get(after.get("parent") or "")
            if child is not None and par is not None:
                st.add_rule("force_parent", {"child": child.label, "parent": par.label}, reviewer, "changeset")

    def human_ops(self, ops: list[dict[str, Any]], reviewer: str, rationale: str = "", kind: str = "human") -> dict[str, Any]:
        """Direct human edits: applied at once as an accepted change set; touched elements become locked."""
        st = self.store
        base = st.ontology()
        for op in ops:
            if op["op"] in ("add_class", "add_property") and "id" not in op:
                op["id"] = new_id("cls" if op["op"] == "add_class" else "prp")
            for part in op.get("into", []):
                part.setdefault("id", new_id("cls"))
        cs = st.insert(S.change_sets, status="accepted", kind=kind, author=reviewer, base_version=base.version_str,
                       rationale=rationale, decided_at=now())
        applied, failed, version = st.apply_ops(ops, "human", reviewer, cs)
        st.insert_many(S.change_ops, [dict(changeset_id=cs, idx=i, op=op, confidence=1.0, support=0, evidence=[],
                                           status="accepted" if op in applied else "skipped",
                                           note=next((m for o2, m in failed if o2 is op), None))
                                      for i, op in enumerate(ops)])
        st.update(S.change_sets, S.change_sets.c.id == cs, version_after=version if applied else None,
                  status="accepted" if applied else "rejected")
        for op in applied:  # human structure edits also steer later discovery runs
            o = st.ontology()
            self._tag_op(op, "rejected" if op["op"] == "deprecate" else "edited", reviewer)
            if op["op"] == "set_parent" and op.get("parent"):
                st.add_rule("force_parent", {"child": o.get(op["target"]).label, "parent": o.get(op["parent"]).label}, reviewer, "human")  # type: ignore[union-attr]
            elif op["op"] == "deprecate":
                el = o.get(op["target"])
                st.add_rule("forbid_type" if el.__class__.__name__ == "ClassDef" else "forbid_property", {"label": el.label}, reviewer, "human")  # type: ignore[union-attr]
        return {"changeset_id": cs, "applied": len(applied), "version": version,
                "failed": [{"op": o2, "error": m} for o2, m in failed], "migration": self.migrate(applied, reviewer)}

    def revert_changeset(self, cs_id: str, reviewer: str, force: bool = False) -> dict[str, Any]:
        st = self.store
        log = st.rows(S.oplog, S.oplog.c.changeset_id == cs_id, S.oplog.c.layer == "tbox", order=S.oplog.c.seq)
        if not log:
            raise KeyError(f"change set {cs_id} has no applied ops")
        mine = {i for r in log for i in touched(r["op"])} | {i for r in log for i in r["inverse"].get("remove", [])}
        later = [r for r in st.rows(S.oplog, S.oplog.c.layer == "tbox", S.oplog.c.seq > log[-1]["seq"])
                 if set(touched(r["op"])) & mine]
        if later and not force:
            return {"reverted": False, "conflicts": [{"seq": r["seq"], "op": r["op"]} for r in later]}
        cs = st.insert(S.change_sets, status="accepted", kind="revert", author=reviewer, rationale=f"Revert {cs_id}",
                       base_version=st.ontology().version_str, decided_at=now())
        inverse = [r["inverse"] for r in reversed(log)]
        applied, failed, version = st.apply_ops(inverse, "seed", reviewer, cs)
        st.update(S.change_sets, S.change_sets.c.id == cs, version_after=version)
        st.update(S.change_sets, S.change_sets.c.id == cs_id, status="reverted")
        return {"reverted": True, "changeset_id": cs, "version": version, "failed": len(failed)}

    # ---- migration after schema change -----------------------------------------------------
    def migrate(self, ops: list[dict[str, Any]], reviewer: str) -> dict[str, int]:
        """Deterministic ops (merge) are rewritten in place; semantic ones (split, deprecate) queue re-typing."""
        st, out = self.store, {"retyped": 0, "repointed": 0, "queued": 0, "retracted": 0}
        o = st.ontology()
        for op in ops:
            k = op["op"]
            if k == "merge":
                if op["source"] in o.classes:
                    out["retyped"] += st.update(S.entities, S.entities.c.class_id == op["source"], class_id=op["target"])
                else:
                    out["repointed"] += st.update(S.assertions, S.assertions.c.property_id == op["source"], property_id=op["target"])
            elif k in ("split", "deprecate"):
                src = op.get("source") or op.get("target")
                if src in o.classes and o.classes[src].status != "accepted":
                    parts = [p["id"] for p in op.get("into", [])]
                    for e in st.rows(S.entities, S.entities.c.class_id == src, S.entities.c.status == "active"):
                        guess = self._guess_part(e, parts, o) if parts else o.classes[src].parent
                        if guess and (not parts or len(parts) == 1):
                            st.update(S.entities, S.entities.c.id == e["id"], class_id=guess)
                            out["retyped"] += 1
                        else:
                            if not parts:  # its class is gone and has no parent: set the entity aside until someone types it
                                st.update(S.entities, S.entities.c.id == e["id"], status="untyped")
                            st.insert(S.review_items, kind="retype", target_id=e["id"], status="open", priority=0.8,
                                      confidence=0.0, payload={"candidates": parts, "suggested": guess, "from": src})
                            out["queued"] += 1
                elif src in o.properties and o.properties[src].status != "accepted":
                    out["retracted"] += st.update(S.assertions, (S.assertions.c.property_id == src) &
                                                  (S.assertions.c.status.in_(["committed", "pending"])), status="retracted")
        return out

    def _guess_part(self, e: dict[str, Any], parts: list[str], o: Ontology) -> str | None:
        """Suggest a split target from the evidence quotes that mention the entity."""
        text = " ".join(ev["quote"].lower() for ev in self.store.rows(
            S.evidence, S.evidence.c.target_id.in_([a["id"] for a in self.store.rows(
                S.assertions, S.assertions.c.subject_id == e["id"], limit=20)] or [""])))
        hits = [p for p in parts if any(norm_label(l) in norm_label(text) for l in [o.classes[p].label, *o.classes[p].aliases])]
        return hits[0] if len(hits) == 1 else None

    # ---- review items (ABox) -----------------------------------------------------------------
    def decide_item(self, item_id: str, action: str, reviewer: str, reason: str | None = None,
                    edit: dict[str, Any] | None = None) -> dict[str, Any]:
        st = self.store
        it = st.get(S.review_items, item_id)
        if it is None:
            raise KeyError(item_id)
        if it["status"] != "open":
            raise ValueError(f"item is already {it['status']}")
        if action == "defer":
            st.update(S.review_items, S.review_items.c.id == item_id, status="deferred", decided_by=reviewer, decided_at=now())
            return {"status": "deferred"}
        result: dict[str, Any] = {}
        if it["kind"] == "lock_conflict":
            if action == "accept":
                result = self.human_ops([it["payload"]["op"]], reviewer, "accepted lock override proposal")
            else:
                st.add_rule("rejected_op", {"signature": op_signature(it["payload"]["op"], st.ontology()),
                                            "reason": reason or "other"}, reviewer, "review")
        elif it["kind"] == "retype":
            if action in ("accept", "edit"):
                cls = (edit or {}).get("class_id") or it["payload"].get("suggested")
                if not cls:
                    raise ValueError("a class_id is required")
                self.retype_entity(it["target_id"], cls, reviewer)
        elif it["kind"] == "duplicate":  # two entities that may be one (resolution.py)
            from .resolution import decide_duplicate

            result = decide_duplicate(st, self, it, "accept" if action in ("accept", "edit") else "reject", reviewer)
        elif it["kind"] == "contradiction":  # a fact that a newer one may have ended (contradiction.py)
            from .contradiction import decide as decide_contradiction

            result = decide_contradiction(st, it, "accept" if action in ("accept", "edit") else "reject", reviewer, edit)
        else:
            a = st.get(S.assertions, it["target_id"])
            if a is None:
                raise KeyError(it["target_id"])
            if action == "accept":
                self._commit(a, reviewer)
            elif action == "reject":
                self._reject(a, reviewer, reason or "other")
            elif action == "edit":
                result = self._edit(a, edit or {}, reviewer, reason)
            else:
                raise ValueError(f"unknown action {action}")
        status = {"accept": "accepted", "reject": "rejected", "edit": "edited"}[action]
        st.update(S.review_items, S.review_items.c.id == item_id, status=status, reason=reason, decided_by=reviewer,
                  decided_at=now())
        return {"status": status, **result}

    def _commit(self, a: dict[str, Any], reviewer: str) -> None:
        st, o = self.store, self.store.ontology()
        p = o.properties.get(a["property_id"])
        if p is not None and p.cardinality == "one" and a["assertion_status"] == "asserted":
            for other in st.rows(S.assertions, S.assertions.c.subject_id == a["subject_id"],
                                 S.assertions.c.property_id == a["property_id"], S.assertions.c.status == "committed"):
                if other["id"] != a["id"] and other["assertion_status"] == "asserted" and other["valid_to"] is None:
                    st.update(S.assertions, S.assertions.c.id == other["id"], status="superseded",
                              valid_to=a["valid_from"] or now()[:10])
        st.update(S.assertions, S.assertions.c.id == a["id"], status="committed", locked=True, confidence=1.0)
        st.set_tag("fact", a["id"], "ACCEPTED", reviewer)
        st.log_abox({"op": "approve", "id": a["id"]}, "human", reviewer)

    def _reject(self, a: dict[str, Any], reviewer: str, reason: str) -> None:
        st = self.store
        st.update(S.assertions, S.assertions.c.id == a["id"], status="rejected", locked=True)
        st.set_tag("fact", a["id"], "REJECTED", reviewer)
        st.log_abox({"op": "retract", "id": a["id"], "reason": reason}, "human", reviewer)
        st.add_rule("block_fact", {"subject": a["subject_id"], "property": a["property_id"],
                                   "object": a["object_id"] or a["value_norm"]}, reviewer, "review")
        ev = st.evidence_for(a["id"])
        if ev:
            st.add_rule("fact_example", {"quote": ev[0]["quote"], "verdict": "reject", "reason": reason,
                                         "property": a["property_id"]}, reviewer, "review")

    def _edit(self, a: dict[str, Any], edit: dict[str, Any], reviewer: str, reason: str | None) -> dict[str, Any]:
        """edit keys: property_id, object_id, value, assertion_status, subject_class (re-type the subject)."""
        st, o = self.store, self.store.ontology()
        if edit.get("subject_class"):
            self.retype_entity(a["subject_id"], edit["subject_class"], reviewer)
        if not any(k in edit for k in ("property_id", "object_id", "value", "assertion_status")):
            self._commit(a, reviewer)
            return {"assertion_id": a["id"]}
        pid = edit.get("property_id", a["property_id"])
        prop = o.properties[pid]
        value = edit.get("value", a["value"])
        vnorm = normalize(value, prop.range if prop.range != "string" else None)[1] if prop.kind == "data" else None
        self._reject(a, reviewer, reason or "wrong_value")
        wording = (a["features"] or {}).get("predicate")
        if wording and edit.get("assertion_status") and edit["assertion_status"] != a["assertion_status"] and pid == a["property_id"]:
            # the same wording must not be misread again: later extractions take the corrected status
            st.add_rule("predicate_status", {"predicate": wording, "property": pid, "status": edit["assertion_status"]},
                        reviewer, "review")
        new = st.insert(S.assertions, subject_id=a["subject_id"], property_id=pid,
                        object_id=edit.get("object_id", a["object_id"]) if prop.kind == "object" else None,
                        value=value if prop.kind == "data" else None, value_norm=vnorm,
                        assertion_status=edit.get("assertion_status", a["assertion_status"]), confidence=1.0,
                        status="committed", speaker=a["speaker"], valid_from=a["valid_from"], valid_to=None,
                        ontology_version=o.version_str, origin="human", locked=True, features={}, run_id=None)
        for ev in st.evidence_for(a["id"]):
            st.add_evidence("assertion", new, ev)
            st.add_rule("fact_example", {"quote": ev["quote"], "verdict": "corrected", "property": pid,
                                         "object": edit.get("object_id") or vnorm}, reviewer, "review")
        st.set_tag("fact", new, "REVIEWED", reviewer)
        st.log_abox({"op": "assert", "id": new, "corrects": a["id"]}, "human", reviewer)
        return {"assertion_id": new}

    # ---- guidance ---------------------------------------------------------------------------
    def retype_entity(self, eid: str, class_id: str, reviewer: str) -> None:
        st = self.store
        e = st.entity(eid)
        if e is None or class_id not in st.ontology().classes:
            raise KeyError(eid if e is None else class_id)
        st.update(S.entities, S.entities.c.id == e["id"], class_id=class_id, locked=True,
                  **({"status": "active"} if e["status"] == "untyped" else {}))
        st.set_tag("entity", e["id"], "REVIEWED", reviewer)
        st.log_abox({"op": "retype_entity", "id": e["id"], "from": e["class_id"], "to": class_id}, "human", reviewer)
        st.add_rule("type_example", {"name": e["name"], "class": class_id}, reviewer, "review")
        self.revalidate()  # facts held because of the old type become available again

    def merge_entities(self, source: str, target: str, reviewer: str) -> None:
        from .extraction import name_key

        src = self.store.get(S.entities, source)
        self.store.merge_entities(source, target, "human", reviewer)
        self.store.set_tag("entity", target, "REVIEWED", reviewer)
        if src:
            self.store.add_rule("must_link", {"name": src["name"], "entity_id": target}, reviewer, "review")
            for al in src["aliases"]:
                self.store.add_rule("must_link", {"name": al, "entity_id": target}, reviewer, "review")
        _ = name_key

    def forbid_link(self, name: str, entity_id: str, reviewer: str) -> None:
        from .extraction import name_key

        self.store.add_rule("cannot_link", {"a": name_key(name), "b": entity_id}, reviewer, "review")

    def pin(self, target: str, reviewer: str) -> dict[str, Any]:
        return self.human_ops([{"op": "lock", "target": target}], reviewer, "pin")

    # ---- curator ------------------------------------------------------------------------------
    def curator(self, message: str, reviewer: str) -> dict[str, Any]:
        """Natural-language edit request -> a draft change set with a diff. Nothing is applied here."""
        if self.backend is None:
            raise RuntimeError("curator needs a backend")
        st, o = self.store, self.store.ontology()
        draft, problems = [], []
        for op in self.backend.curate(message, o.to_dict()):
            op = dict(op)
            for f in ("target", "source", "parent", "a", "b", "domain"):
                if op.get(f) is None or op[f] in o.classes or op[f] in o.properties:
                    continue
                el = o.find_class(op[f]) or o.find_property(op[f])
                if el is None:
                    problems.append(f"unknown element {op[f]!r}")
                    break
                op[f] = el.id
            else:
                if op["op"] == "add_class":
                    op.setdefault("id", new_id("cls"))
                for part in op.get("into", []):
                    part.setdefault("id", new_id("cls"))
                draft.append(op)
        if not draft:
            return {"changeset_id": None, "ops": [], "problems": problems or ["no edit recognised"]}
        sim, valid = o.copy(), []
        for op in draft:
            try:
                apply_op(sim, op, "human")
                valid.append(op)
            except OpError as e:
                problems.append(str(e))
        cs = st.insert(S.change_sets, status="proposed", kind="curator", author=reviewer, base_version=o.version_str,
                       rationale=message)
        st.insert_many(S.change_ops, [dict(changeset_id=cs, idx=i, op=op, status="proposed", confidence=1.0, support=0,
                                           evidence=[]) for i, op in enumerate(valid)])
        return {"changeset_id": cs, "ops": valid, "diff": diff(o, sim), "problems": problems}

    def apply_curator(self, cs_id: str, reviewer: str) -> dict[str, Any]:
        """Approve a curator draft: its ops are human edits, so they lock what they touch."""
        st = self.store
        rows = st.rows(S.change_ops, S.change_ops.c.changeset_id == cs_id, S.change_ops.c.status == "proposed",
                       order=S.change_ops.c.idx)
        applied, failed, version = st.apply_ops([r["op"] for r in rows], "human", reviewer, cs_id)
        for r in rows:
            st.update(S.change_ops, S.change_ops.c.id == r["id"], status="accepted" if r["op"] in applied else "skipped")
        st.update(S.change_sets, S.change_sets.c.id == cs_id, status="accepted" if applied else "rejected",
                  version_after=version if applied else None, decided_at=now())
        return {"applied": len(applied), "version": version, "failed": [{"op": o2, "error": m} for o2, m in failed],
                "migration": self.migrate(applied, reviewer)}


def _edit_kind(before: dict[str, Any], after: dict[str, Any]) -> str:
    """Classify an edit into a tier 5 operation type."""
    if before.get("label") != after.get("label"):
        return "rename"
    if before.get("parent") != after.get("parent"):
        return "move"
    if before.get("domain") != after.get("domain") or before.get("range") != after.get("range"):
        return "redomain"
    return "edit_definition"


def _edit_ops(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    """Human ops that turn an already applied agent op into its edited form, keeping the element id."""
    k, out = before["op"], []
    if k in ("add_class", "add_property"):
        t = before["id"]
        if k == "add_property" and after.get("kind", before.get("kind")) != before.get("kind"):
            return [{"op": "deprecate", "target": t}, {**after, "id": new_id("prp")}]
        if after.get("label") != before.get("label"):
            out.append({"op": "rename", "target": t, "label": after["label"]})
        if after.get("definition") != before.get("definition"):
            out.append({"op": "set_definition", "target": t, "definition": after.get("definition", "")})
        if k == "add_class" and after.get("parent") != before.get("parent"):
            out.append({"op": "set_parent", "target": t, "parent": after.get("parent")})
        if k == "add_property":
            if any(after.get(f) != before.get(f) for f in ("domain", "range", "enum_values")):
                out.append({"op": "set_domain_range", "target": t, "domain": after["domain"], "range": after["range"],
                            **({"enum_values": after["enum_values"]} if "enum_values" in after else {})})
            if after.get("cardinality", "many") != before.get("cardinality", "many"):
                out.append({"op": "set_cardinality", "target": t, "cardinality": after.get("cardinality", "many")})
        return out or [{"op": "lock", "target": t}]
    return [after]  # setters (set_parent, set_cardinality, set_key, ...) simply run again with the corrected value


def _undo_ops(op: dict[str, Any], inverse: dict[str, Any], o: Ontology, merge_into: str | None,
              also_rejected: set[str | None]) -> list[dict[str, Any]]:
    """Human ops that take back an applied agent op without disturbing anything applied after it."""
    k = op["op"]
    prev = {e["id"]: e for e in inverse.get("elements", [])}
    if k in ("add_class", "add_property"):
        t = op["id"]
        if merge_into and o.get(merge_into) is not None and type(o.get(merge_into)) is type(o.get(t)):
            return [{"op": "merge", "source": t, "target": merge_into}]
        out = []
        if k == "add_class":  # a rejected class takes the properties that only exist because of it
            out = [{"op": "deprecate", "target": p.id} for p in o.active_properties()
                   if (p.domain == t or (p.kind == "object" and p.range == t)) and p.id not in also_rejected]
        return out + [{"op": "deprecate", "target": t}]
    if k == "add_alias":
        return [{"op": "remove_alias", "target": op["target"], "alias": op["alias"]}]
    if k == "set_disjoint":
        return [{**op, "value": False}]
    t = op.get("target")
    was = prev.get(t or "", {})
    if k == "set_parent":
        return [{"op": "set_parent", "target": t, "parent": was.get("parent")}]
    if k == "set_key":
        return [{"op": "set_key", "target": t, "property": was.get("key")}]
    if k == "set_cardinality":
        return [{"op": "set_cardinality", "target": t, "cardinality": was.get("cardinality", "many")}]
    if k == "set_domain_range":
        return [{"op": "set_domain_range", "target": t, "domain": was.get("domain"), "range": was.get("range")}]
    if k == "rename":
        return [{"op": "rename", "target": t, "label": was.get("label")}]
    if k == "set_definition":
        return [{"op": "set_definition", "target": t, "definition": was.get("definition", "")}]
    return []


def _as_reviewer(fn: Any) -> Any:
    """Every version written while a person's action runs carries that person and the action as its author and reason."""
    import functools
    import inspect

    pos = list(inspect.signature(fn).parameters).index("reviewer") - 1

    @functools.wraps(fn)
    def wrapped(self: "Review", *a: Any, **kw: Any) -> Any:
        who = kw.get("reviewer", a[pos] if len(a) > pos else "reviewer")
        kind = "agent" if str(who).startswith("mcp:") else "human"
        with self.store.acting(kind, str(who), fn.__name__.lstrip("_").replace("_", " ")):
            return fn(self, *a, **kw)
    return wrapped


for _n, _f in list(vars(Review).items()):
    if callable(_f) and not isinstance(_f, (staticmethod, classmethod)):
        import inspect as _i

        if "reviewer" in _i.signature(_f).parameters:
            setattr(Review, _n, _as_reviewer(_f))
