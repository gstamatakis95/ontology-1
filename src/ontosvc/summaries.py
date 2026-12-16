"""Entity summaries backed by quotes.

A summary is a short list of sentences about one entity. Every sentence cites the facts it was built from, and through
them the exact quotes in the sources, with a proof count (how many separate passages support it). A sentence that
cites no existing fact is dropped, so a summary cannot say more than the knowledge base does.

Summaries are derived data. They are regenerated when the facts behind them change (a hash over the entity's facts,
their state, review tag and evidence), and every earlier version is kept. A person can write the text themselves; that
version is locked, is not overwritten, and is marked stale when the facts under it change.

Writing the sentences is a backend step. `compose` below is the offline implementation (templates over the facts,
grouped by property). A model backend can supply `summarize(entity, facts)`; its output goes through the same check.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from typing import Any

import sqlalchemy as sa

from . import store as S
from .store import Store

J = sa.JSON

entity_summaries = S._t("entity_summaries", S._id(), sa.Column("entity_id", sa.String(40), index=True),
                        sa.Column("version", sa.Integer), sa.Column("current", sa.Boolean, index=True),
                        sa.Column("text", sa.Text), sa.Column("sentences", J),  # [{text, fact_ids, proof_count, quotes}]
                        sa.Column("proof_count", sa.Integer), sa.Column("fact_count", sa.Integer),
                        sa.Column("source_hash", sa.String(64)), sa.Column("stale", sa.Boolean, default=False),
                        sa.Column("locked", sa.Boolean, default=False), sa.Column("origin", sa.String(10)),  # agent | human
                        sa.Column("author", sa.String(200)), sa.Column("dropped", sa.Integer, default=0),
                        sa.Column("created_at", sa.String(40)))

MAX_SENTENCES = 12
QUOTES_PER_SENTENCE = 2


def _join(xs: list[str]) -> str:
    xs = list(dict.fromkeys(xs))
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1]


def compose(entity: dict[str, Any], facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Template sentences: one per property and direction for what holds now, one for what used to hold, one each for
    what is denied, asked for or only talked about. Returns [{text, fact_ids}]."""
    name = entity["name"]
    groups: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    for f in facts:
        kind = ("past" if f["assertion_status"] == "asserted" else "past_" + f["assertion_status"]) if f["ended"] else f["assertion_status"]
        if kind.startswith("past_") and kind != "past_negated":
            continue  # a request or a possibility that is over says nothing worth a sentence
        groups[(f["property"], f["direction"], kind)].append(f)
    out = []
    for (prop, direction, kind), fs in groups.items():
        fs = sorted(fs, key=lambda f: (f["valid_from"] or "", f["other"]))
        others = _join([f["other"] for f in fs])
        core = f"{name} {prop} {others}" if direction == "out" else f"{others} {prop} {name}"
        if fs[0]["is_attribute"]:
            core = f"{name}: {prop} {others}"
        if kind == "asserted":
            since = [f["valid_from"] for f in fs if f["valid_from"]]
            text = core + (f" (since {min(since)})" if len(fs) == 1 and since else "") + "."
        elif kind == "past":
            until = max((f["valid_to"] or "") for f in fs)
            text = f"Earlier: {core}" + (f" (until {until})" if until else "") + "."
        elif kind == "past_negated":
            until = max((f["valid_to"] or "") for f in fs)
            text = f"Denied earlier: {core}" + (f" (until {until})" if until else "") + "."
        elif kind == "negated":
            text = f"Denied: {core}."
        elif kind == "requested":
            text = f"Asked for: {core}."
        else:
            text = f"Discussed as a possibility: {core}."
        out.append({"text": text, "fact_ids": [f["id"] for f in fs]})
    return out


class Summaries:
    def __init__(self, store: Store, backend: Any = None, mode: str = "template"):
        """mode: template (no model call) | model (the backend writes the sentences, when it can) | off."""
        self.st, self.backend, self.mode = store, backend, mode
        S.md.create_all(store.engine)
        self.stats: Counter = Counter()
        self._titles: dict[str, str] = {}

    # ---- the facts of an entity, as the summariser sees them ------------------------------------
    def _context(self) -> dict[str, Any]:
        st = self.st
        o = st.ontology()
        tags = st.tags()
        by_ent: dict[str, list[dict[str, Any]]] = defaultdict(list)
        rows = [a for a in st.rows(S.assertions, S.assertions.c.status.in_(["committed", "superseded"]))
                if a["property_id"] in o.properties and st.tag_of(a, tags) != "REJECTED"]
        ev: dict[str, list[dict[str, Any]]] = defaultdict(list)
        ids = [a["id"] for a in rows]
        for i in range(0, len(ids), 500):
            for e in st.rows(S.evidence, S.evidence.c.target_id.in_(ids[i:i + 500])):
                ev[e["target_id"]].append(e)
        ents = {e["id"]: e for e in st.rows(S.entities)}
        for a in rows:
            by_ent[a["subject_id"]].append(a)
            if a["object_id"]:
                by_ent[a["object_id"]].append(a)
        titles = {d["id"]: d["title"] for d in st.rows(S.documents, S.documents.c.id.in_(list({e["doc_id"] for es in ev.values() for e in es})))} if ev else {}
        return {"o": o, "tags": tags, "by_ent": by_ent, "ev": ev, "ents": ents, "titles": titles}

    def _facts(self, eid: str, ctx: dict[str, Any]) -> list[dict[str, Any]]:
        o, ents = ctx["o"], ctx["ents"]
        merged: dict[tuple, dict[str, Any]] = {}
        for a in ctx["by_ent"].get(eid, []):
            p = o.properties[a["property_id"]]
            out = a["subject_id"] == eid
            other_id = a["object_id"] if out else a["subject_id"]
            other = ents[other_id]["name"] if other_id and other_id in ents else str(a["value"] if a["value"] is not None else a["value_norm"])
            f = {"id": a["id"], "ids": [a["id"]], "property": p.label, "direction": "out" if out else "in", "other": other,
                 "is_attribute": p.kind == "data", "assertion_status": a["assertion_status"], "ended": bool(a["valid_to"]),
                 "valid_from": a["valid_from"], "valid_to": a["valid_to"], "confidence": a["confidence"],
                 "review": self.st.tag_of(a, ctx["tags"]), "evidence": list(ctx["ev"].get(a["id"], []))}
            k = (p.id, f["direction"], other_id or other, a["assertion_status"], f["ended"])
            if k in merged:  # the same statement held in two rows (after an entity merge): one fact, pooled evidence
                merged[k]["ids"].append(a["id"])
                merged[k]["evidence"] += f["evidence"]
            else:
                merged[k] = f
        return list(merged.values())

    @staticmethod
    def _hash(facts: list[dict[str, Any]], name: str) -> str:
        sig = sorted((i, f["assertion_status"], f["valid_to"] or "", f["review"], f["other"], len(f["evidence"]))
                     for f in facts for i in f["ids"])
        return hashlib.sha256(json.dumps([name, sig]).encode()).hexdigest()

    # ---- building --------------------------------------------------------------------------
    def build(self, entity: dict[str, Any], facts: list[dict[str, Any]]) -> dict[str, Any]:
        by_id = {f["id"]: f for f in facts}
        drafted = None
        if self.mode == "model" and hasattr(self.backend, "summarize"):
            slim = [{k: f[k] for k in ("id", "property", "direction", "other", "assertion_status", "ended", "valid_from", "valid_to")}
                    | {"quotes": [e["quote"] for e in f["evidence"][:QUOTES_PER_SENTENCE]]} for f in facts]
            drafted = self.backend.summarize({"name": entity["name"], "class": entity.get("class")}, slim)
            self.stats["model_calls"] += 1
        if not drafted:
            drafted = compose(entity, facts)
        sentences, dropped = [], 0
        for s in drafted:
            cited = [by_id[i] for i in dict.fromkeys(s.get("fact_ids") or []) if i in by_id]
            if not cited or not (s.get("text") or "").strip():
                dropped += 1  # a sentence with nothing behind it does not get in
                continue
            evs = sorted({(e["doc_id"], e["start"], e["end"]): e for f in cited for e in f["evidence"]}.values(),
                         key=lambda e: (e["doc_id"], e["start"]))
            sentences.append({"text": s["text"].strip(), "fact_ids": [i for f in cited for i in f["ids"]], "proof_count": len(evs),
                              "current": not all(f["ended"] for f in cited),
                              "quotes": [{"doc_id": e["doc_id"], "start": e["start"], "end": e["end"], "quote": e["quote"],
                                          "speaker": e.get("speaker"), "doc_title": self._titles.get(e["doc_id"])}
                                         for e in evs[:QUOTES_PER_SENTENCE]]})
        sentences.sort(key=lambda s: (not s["current"], -s["proof_count"], s["text"]))
        sentences = sentences[:MAX_SENTENCES]
        proof = len({(e["doc_id"], e["start"], e["end"]) for f in facts for e in f["evidence"]})
        return {"text": " ".join(s["text"] for s in sentences), "sentences": sentences, "proof_count": proof,
                "fact_count": len(facts), "dropped": dropped}

    def refresh(self, entity_ids: list[str] | None = None, force: bool = False) -> dict[str, Any]:
        """Bring summaries in line with the facts. Only entities whose facts changed are rewritten."""
        self.stats = Counter()
        if self.mode == "off":
            return {}
        st, ctx = self.st, self._context()
        self._titles = ctx["titles"]
        o = ctx["o"]
        cur = {r["entity_id"]: r for r in st.rows(entity_summaries, entity_summaries.c.current == True)}  # noqa: E712
        todo = entity_ids if entity_ids is not None else [e["id"] for e in ctx["ents"].values() if e["status"] == "active"]
        for eid in todo:
            e = ctx["ents"].get(eid)
            if e is None or e["status"] != "active":
                continue
            facts = self._facts(eid, ctx)
            h = self._hash(facts, e["name"])
            c = cur.get(eid)
            if c and c["source_hash"] == h and not force:
                self.stats["unchanged"] += 1
                continue
            if c and c["locked"]:  # a person wrote this one: flag it, never overwrite it
                if not c["stale"] and c["source_hash"] != h:
                    st.update(entity_summaries, entity_summaries.c.id == c["id"], stale=True)
                    self.stats["marked_stale"] += 1
                continue
            if not facts and not c:
                continue
            cls = o.classes.get(e["class_id"])
            built = self.build({**e, "class": cls.label if cls else None}, facts)
            if c:
                st.update(entity_summaries, entity_summaries.c.id == c["id"], current=False)
            st.insert(entity_summaries, entity_id=eid, version=(c["version"] + 1 if c else 1), current=True, source_hash=h,
                      stale=False, locked=False, origin="agent", author=getattr(self.backend, "name", "template") if self.mode == "model" else "template",
                      **built)
            self.stats["written"] += 1
            self.stats["sentences_dropped"] += built["dropped"]
        return dict(self.stats)

    # ---- reading and editing -----------------------------------------------------------------
    def get(self, eid: str, ctx: dict[str, Any] | None = None) -> dict[str, Any] | None:
        e = self.st.entity(eid)
        if e is None:
            return None
        rows = self.st.rows(entity_summaries, entity_summaries.c.entity_id == e["id"], entity_summaries.c.current == True)  # noqa: E712
        if not rows:
            return None
        c = rows[0]
        ctx = ctx or self._context()
        fresh = self._hash(self._facts(e["id"], ctx), e["name"]) == c["source_hash"]
        return {**c, "stale": bool(c["stale"]) or not fresh}

    def history(self, eid: str) -> list[dict[str, Any]]:
        e = self.st.entity(eid)
        return self.st.rows(entity_summaries, entity_summaries.c.entity_id == (e["id"] if e else eid),
                            order=entity_summaries.c.version.desc())

    def write(self, eid: str, text: str, reviewer: str) -> dict[str, Any]:
        """A person's own wording. Kept until a person changes it or hands the summary back to the agent."""
        e = self.st.entity(eid)
        if e is None:
            raise KeyError(eid)
        if not text.strip():
            raise ValueError("the summary text is empty")
        ctx = self._context()
        facts = self._facts(e["id"], ctx)
        rows = self.st.rows(entity_summaries, entity_summaries.c.entity_id == e["id"], entity_summaries.c.current == True)  # noqa: E712
        for c in rows:
            self.st.update(entity_summaries, entity_summaries.c.id == c["id"], current=False)
        proof = len({(x["doc_id"], x["start"], x["end"]) for f in facts for x in f["evidence"]})
        self.st.insert(entity_summaries, entity_id=e["id"], version=(rows[0]["version"] + 1 if rows else 1), current=True,
                       text=text.strip(), sentences=[], proof_count=proof, fact_count=len(facts),
                       source_hash=self._hash(facts, e["name"]), stale=False, locked=True, origin="human", author=reviewer, dropped=0)
        self.st.log_abox({"op": "write_summary", "entity": e["id"]}, "human", reviewer)
        return self.get(e["id"], ctx)  # type: ignore[return-value]

    def release(self, eid: str, reviewer: str) -> dict[str, Any] | None:
        """Hand a hand-written summary back: the next version is generated from the facts again."""
        e = self.st.entity(eid)
        if e is None:
            raise KeyError(eid)
        self.st.update(entity_summaries, (entity_summaries.c.entity_id == e["id"]) & (entity_summaries.c.current == True), locked=False)  # noqa: E712
        self.st.log_abox({"op": "release_summary", "entity": e["id"]}, "human", reviewer)
        self.refresh([e["id"]], force=True)
        return self.get(e["id"])


def proof_counts(st: Store, assertion_ids: list[str]) -> dict[str, int]:
    """How many separate passages support each fact."""
    out: dict[str, set] = defaultdict(set)
    for i in range(0, len(assertion_ids), 500):
        for e in st.rows(S.evidence, S.evidence.c.target_id.in_(assertion_ids[i:i + 500])):
            out[e["target_id"]].add((e["doc_id"], e["start"], e["end"]))
    return {i: len(out.get(i, ())) for i in assertion_ids}
