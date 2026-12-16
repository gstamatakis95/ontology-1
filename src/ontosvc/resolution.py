"""Entity resolution that uses more than the name.

Population resolves a name while it reads one document: normalised name, aliases, one-edit variants. This pass
runs afterwards over the whole knowledge base and looks at what is known about two entities:

  key           the class declares an identifying property (`set_key`) and both entities have the same value
  name          one name contains the other once company suffixes are dropped, an acronym, an initial, or a close spelling
  neighbours    the two entities are linked to the same things by the same properties (rare neighbours count for more)
  company       the two entities are mentioned in documents together with the same other entities
  vetoes        different key values, different values of a single-valued property, a human cannot-link rule,
                different numbers in the names (TCK-4666 and TCK-4664), disjoint or unrelated classes

A pair with an equal key, or with a strong name match and strong shared context, is merged at once and can be undone
(every merge records exactly what it moved). A weaker pair becomes a `duplicate` review item that carries the
evidence. Entities a person has confirmed or edited are never merged away by the agent.
"""
from __future__ import annotations

import difflib
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa

from . import store as S
from .extraction import name_key
from .ontology import Ontology
from .store import Store, now

J = sa.JSON

entity_merges = S._t("entity_merges", S._id(), sa.Column("source_id", sa.String(40), index=True),
                     sa.Column("target_id", sa.String(40), index=True), sa.Column("score", sa.Float),
                     sa.Column("evidence", J), sa.Column("moved", J),  # the ids of every row the merge re-pointed
                     sa.Column("status", sa.String(12), index=True),  # applied | undone
                     sa.Column("author_kind", sa.String(10)), sa.Column("author", sa.String(200)),
                     sa.Column("undone_by", sa.String(200)), sa.Column("undone_at", sa.String(40)),
                     sa.Column("created_at", sa.String(40)))

LIVE = ("committed",)
_SUFFIX = {"inc", "incorporated", "corp", "corporation", "co", "company", "ltd", "limited", "llc", "plc", "gmbh", "ag", "sa",
           "bv", "group", "holdings", "the"}
_TOKEN = re.compile(r"[a-z0-9]+")


@dataclass
class ResParams:
    merge_name: float = 0.85  # name evidence needed for an automatic merge ...
    merge_context: float = 0.5  # ... together with this much shared context
    suggest: float = 0.55  # combined score from which a pair is shown to a reviewer
    max_block: int = 40  # a token shared by more entities than this says nothing
    auto_merge: bool = True


def _tokens(name: str) -> list[str]:
    return _TOKEN.findall(name.lower())


def _core(name: str) -> list[str]:
    t = [x for x in _tokens(name) if x not in _SUFFIX]
    return t or _tokens(name)


def name_evidence(a: str, b: str) -> tuple[float, str]:
    """How strongly two names point at one thing, and why. Symmetric."""
    ta, tb = _core(a), _core(b)
    if not ta or not tb:
        return 0.0, ""
    if ta == tb:
        return 0.97, "same name apart from a company suffix or punctuation"
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if len(short) == 1 and len(long_) >= 2 and len(short[0]) >= 2 and short[0] == "".join(w[0] for w in long_):
        return 0.85, "acronym"
    if len(short) == len(long_) and len(short) >= 2 and short[-1] == long_[-1] and all(
            x == y or (len(x) == 1 and y.startswith(x)) or (len(y) == 1 and x.startswith(y)) for x, y in zip(short, long_)):
        return 0.85, "initial"
    if len(short) < len(long_) and (long_[:len(short)] == short or long_[-len(short):] == short) and len("".join(short)) >= 4:
        return 0.8, "one name contains the other"
    r = difflib.SequenceMatcher(None, " ".join(ta), " ".join(tb)).ratio()
    return (round(r, 2), "close spelling") if r >= 0.8 else (0.0, "")


class Resolver:
    def __init__(self, store: Store, params: ResParams | None = None):
        self.st, self.p = store, params or ResParams()
        S.md.create_all(store.engine)
        self.stats: Counter = Counter()

    # ---- what is known about each entity -----------------------------------------------------
    def _load(self) -> None:
        st = self.st
        self.o: Ontology = st.ontology()
        self.ents = {e["id"]: e for e in st.active_entities()}
        self.neigh: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
        self.single: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        self.keyval: dict[str, set[str]] = defaultdict(set)
        key_of = {c.id: self._key(c.id) for c in self.o.classes.values()}
        for a in st.rows(S.assertions, S.assertions.c.status.in_(LIVE)):
            if a["assertion_status"] != "asserted" or a["valid_to"]:
                continue
            p = self.o.properties.get(a["property_id"])
            s = a["subject_id"]
            if p is None or s not in self.ents:
                continue
            val = a["object_id"] or a["value_norm"] or str(a["value"])
            self.neigh[s].add((p.id, ">", val))
            if a["object_id"] and a["object_id"] in self.ents:
                self.neigh[a["object_id"]].add((p.id, "<", s))
            if p.cardinality == "one":
                self.single[s][p.id].add(val)
            if key_of.get(self.ents[s]["class_id"]) == p.id:
                self.keyval[s].add(val)
        self.freq: Counter = Counter(n for ns in self.neigh.values() for n in ns)
        docs: dict[str, set[str]] = defaultdict(set)
        for m in st.rows(S.mentions):
            if m["entity_id"] in self.ents:
                docs[m["doc_id"]].add(m["entity_id"])
        self.company: dict[str, Counter] = defaultdict(Counter)
        for ids in docs.values():
            if len(ids) > 60:
                continue
            for i in ids:
                for j in ids:
                    if i != j:
                        self.company[i][j] += 1
        self.popular: Counter = Counter(j for c in self.company.values() for j in c)
        self.cannot = {frozenset((r["payload"]["a"], r["payload"]["b"])) for r in st.active_rules("cannot_link")}

    def _key(self, cid: str) -> str | None:
        for c in [cid, *self.o.ancestors(cid)]:
            if c in self.o.classes and self.o.classes[c].key:
                return self.o.classes[c].key
        return None

    def _names(self, e: dict[str, Any]) -> list[str]:
        return [e["name"], *(e["aliases"] or [])]

    def _related(self, a: str, b: str) -> bool:
        return self.o.is_a(a, b) or self.o.is_a(b, a)

    # ---- scoring ---------------------------------------------------------------------------
    def score(self, a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any] | None:
        """Evidence for one pair, or None when the pair is ruled out."""
        if a["id"] == b["id"] or not self._related(a["class_id"], b["class_id"]):
            return None
        if any(frozenset((name_key(n), other["id"])) in self.cannot
               for e, other in ((a, b), (b, a)) for n in self._names(e)):
            return None
        ka, kb = self.keyval.get(a["id"], set()), self.keyval.get(b["id"], set())
        key_equal = bool(ka & kb)
        vetoes = []
        if ka and kb and not key_equal:
            vetoes.append("different values of the identifying property")
        clash = [self.o.properties[p].label for p, va in self.single.get(a["id"], {}).items()
                 if (vb := self.single.get(b["id"], {}).get(p)) and not (va & vb)]
        if clash:
            vetoes.append("different values of " + ", ".join(sorted(clash)[:3]))
        if re.findall(r"\d+", a["name"]) != re.findall(r"\d+", b["name"]) and not key_equal:
            vetoes.append("different numbers in the names")
        name, why = max((name_evidence(x, y) for x in self._names(a) for y in self._names(b)), key=lambda t: t[0])
        na, nb = self.neigh.get(a["id"], set()), self.neigh.get(b["id"], set())
        # two entities that point at each other are related things, not one thing
        linked = any(n[2] == b["id"] for n in na) or any(n[2] == a["id"] for n in nb)
        if linked:
            vetoes.append("a fact links the two to each other")
        shared = sorted(na & nb, key=lambda n: self.freq[n])
        nscore = sum(1 / math.log2(1 + self.freq[n]) for n in shared)
        ca, cb = self.company.get(a["id"], Counter()), self.company.get(b["id"], Counter())
        friends = [j for j in ca if j in cb and j not in (a["id"], b["id"])]
        cscore = sum(1 / math.log2(2 + self.popular[j]) for j in friends)
        context = round(min(1.0, nscore / 2 + cscore / 4), 3)
        total = 0.97 if key_equal else round(0.6 * name + 0.4 * context, 3)
        if not key_equal and name == 0.0:
            return None
        return {"a": a["id"], "b": b["id"], "score": total, "name": name, "name_reason": why, "context": context,
                "key_equal": key_equal, "vetoes": vetoes,
                "shared_facts": [self._say(n) for n in shared[:5]],
                "shared_company": [self.ents[j]["name"] for j in sorted(friends, key=lambda j: self.popular[j])[:5]]}

    def _say(self, n: tuple[str, str, str]) -> str:
        p = self.o.properties[n[0]]
        other = self.ents[n[2]]["name"] if n[2] in self.ents else n[2]
        return f"{p.label} {other}" if n[1] == ">" else f"{other} {p.label}"

    def candidates(self) -> list[dict[str, Any]]:
        self._load()
        block: dict[str, list[str]] = defaultdict(list)
        for e in self.ents.values():
            toks = {t for n in self._names(e) for t in _core(n) if len(t) >= 3}
            toks |= {"".join(w[0] for w in _core(n)) for n in self._names(e) if len(_core(n)) >= 2}  # its acronym
            toks |= {"key:" + v for v in self.keyval.get(e["id"], ())}
            for t in toks:
                block[t].append(e["id"])
        seen: set[frozenset[str]] = set()
        out = []
        for tok, ids in block.items():
            if len(ids) > self.p.max_block and not tok.startswith("key:"):
                continue
            for i, x in enumerate(ids):
                for y in ids[i + 1:]:
                    pair = frozenset((x, y))
                    if pair in seen:
                        continue
                    seen.add(pair)
                    ev = self.score(self.ents[x], self.ents[y])
                    if ev and (ev["score"] >= self.p.suggest or ev["key_equal"]):
                        out.append(ev)
        return sorted(out, key=lambda e: (-e["score"], e["a"], e["b"]))

    def decision(self, ev: dict[str, Any]) -> str:
        """'merge' | 'suggest' | 'skip' for one scored pair."""
        a, b = self.ents[ev["a"]], self.ents[ev["b"]]
        strong = ev["key_equal"] or (ev["name"] >= self.p.merge_name and ev["context"] >= self.p.merge_context)
        if ev["vetoes"]:
            return "suggest" if ev["key_equal"] or (ev["name"] >= 0.9 and ev["context"] >= self.p.merge_context) else "skip"
        if strong and self.p.auto_merge and not (a["locked"] and b["locked"]):
            return "merge"
        return "suggest"

    # ---- acting ----------------------------------------------------------------------------
    def run(self, author: str = "resolution") -> dict[str, Any]:
        self.stats = Counter()
        st = self.st
        gone: set[str] = set()
        known = {frozenset(i["payload"]["pair"]) for i in st.rows(S.review_items, S.review_items.c.kind == "duplicate")}
        undone = {frozenset((m["source_id"], m["target_id"])) for m in st.rows(entity_merges, entity_merges.c.status == "undone")}
        for ev in self.candidates():
            if ev["a"] in gone or ev["b"] in gone:
                continue
            pair = frozenset((ev["a"], ev["b"]))
            what = self.decision(ev)
            if what == "merge" and pair not in undone:
                src, dst = self._direction(self.ents[ev["a"]], self.ents[ev["b"]])
                merge(st, src["id"], dst["id"], "agent", author, ev)
                gone.add(src["id"])
                self.stats["merged"] += 1
            elif what != "skip" and pair not in known:
                st.insert(S.review_items, kind="duplicate", target_id=ev["a"], status="open", confidence=ev["score"],
                          priority=round(0.4 + ev["score"] / 2, 3),
                          payload={"pair": sorted(pair), "names": [self.ents[ev["a"]]["name"], self.ents[ev["b"]]["name"]],
                                   "evidence": ev})
                self.stats["suggested"] += 1
        return dict(self.stats)

    def _direction(self, a: dict[str, Any], b: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """(source, target): keep the one a person touched, then the one more is known about, then the longer name."""
        def rank(e: dict[str, Any]) -> tuple:
            return (bool(e["locked"]), len(self.neigh.get(e["id"], ())), len(e["name"]), e["created_at"] or "")
        return (a, b) if rank(a) < rank(b) else (b, a)


def merge(st: Store, src: str, dst: str, author_kind: str, author: str, evidence: dict[str, Any] | None = None) -> str | None:
    """Merge and remember exactly which rows were re-pointed, so that the merge can be taken back."""
    S.md.create_all(st.engine)
    s, d = st.get(S.entities, src), st.get(S.entities, dst)
    if not s or not d or src == dst:
        return None
    moved = {"mentions": [m["id"] for m in st.rows(S.mentions, S.mentions.c.entity_id == src)],
             "subjects": [a["id"] for a in st.rows(S.assertions, S.assertions.c.subject_id == src)],
             "objects": [a["id"] for a in st.rows(S.assertions, S.assertions.c.object_id == src)],
             "target_aliases": list(d["aliases"] or []), "target_locked": bool(d["locked"])}
    st.merge_entities(src, dst, author_kind, author)
    return st.insert(entity_merges, source_id=src, target_id=dst, score=(evidence or {}).get("score"), evidence=evidence or {},
                     moved=moved, status="applied", author_kind=author_kind, author=author)


def undo_merge(st: Store, merge_id: str, reviewer: str) -> dict[str, Any]:
    """Take a merge back: the source entity returns with its mentions and facts, and the pair is kept apart from now on."""
    S.md.create_all(st.engine)
    m = st.get(entity_merges, merge_id)
    if m is None:
        raise KeyError(merge_id)
    if m["status"] != "applied":
        raise ValueError(f"merge is already {m['status']}")
    src, dst, mv = m["source_id"], m["target_id"], m["moved"]
    later = st.rows(entity_merges, entity_merges.c.source_id == dst, entity_merges.c.status == "applied")
    if later:
        raise ValueError("the entity this was merged into has itself been merged since: undo that merge first")
    s = st.get(S.entities, src)
    st.update(S.entities, S.entities.c.id == src, status="active", merged_into=None)
    st.update(S.entities, S.entities.c.id == dst, aliases=mv.get("target_aliases", []), locked=mv.get("target_locked", False))
    for table, col, ids in ((S.mentions, "entity_id", mv["mentions"]), (S.assertions, "subject_id", mv["subjects"]),
                            (S.assertions, "object_id", mv["objects"])):
        if ids:
            st.update(table, table.c.id.in_(ids) & (table.c[col] == dst), **{col: src})
    st.update(entity_merges, entity_merges.c.id == merge_id, status="undone", undone_by=reviewer, undone_at=now())
    st.log_abox({"op": "unmerge_entities", "source": src, "target": dst, "merge": merge_id}, "human", reviewer)
    d = st.get(S.entities, dst)
    for name, eid in ((s["name"], dst), (d["name"], src)):  # type: ignore[index]
        st.add_rule("cannot_link", {"a": name_key(name), "b": eid}, reviewer, "review")
    for r in st.active_rules("must_link"):  # a must-link written by the merge would join them again
        if r["payload"].get("entity_id") == dst and name_key(r["payload"].get("name", "")) in {name_key(n) for n in [s["name"], *s["aliases"]]}:  # type: ignore[index]
            st.update(S.rules, S.rules.c.id == r["id"], active=False)
    return {"restored": src, "kept_apart_from": dst}


def decide_duplicate(st: Store, review: Any, item: dict[str, Any], action: str, reviewer: str) -> dict[str, Any]:
    """A reviewer's answer to a `duplicate` item: accept merges, reject keeps the two apart for good."""
    a_id, b_id = item["payload"]["pair"]
    a, b = st.entity(a_id), st.entity(b_id)
    if a is None or b is None or a["id"] == b["id"]:
        return {"note": "already merged"}
    if action == "accept":
        r = Resolver(st)
        r._load()
        src, dst = r._direction(a, b) if a["id"] in r.ents and b["id"] in r.ents else (a, b)
        mid = merge(st, src["id"], dst["id"], "human", reviewer, item["payload"].get("evidence"))
        st.set_tag("entity", dst["id"], "REVIEWED", reviewer)
        for n in [src["name"], *src["aliases"]]:
            st.add_rule("must_link", {"name": n, "entity_id": dst["id"]}, reviewer, "review")
        return {"merged": src["id"], "into": dst["id"], "merge_id": mid}
    review.forbid_link(a["name"], b["id"], reviewer)
    review.forbid_link(b["name"], a["id"], reviewer)
    return {"kept_apart": [a["id"], b["id"]]}
