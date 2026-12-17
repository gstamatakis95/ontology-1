"""Search facade: hybrid retrieval (BM25 + vectors, fused by reciprocal rank), index maintenance, freshness.

With ONTOSVC_ES_URL set, everything here runs on Elasticsearch. Without it the same `search()` runs in process
over the same projected documents, so SQLite tests, the demo and a Postgres-only install keep working.

Rank fusion is done here, not with Elasticsearch's own RRF retriever: that one needs a paid licence, this works
on the free tier and on OpenSearch, and it lets a trace show which retriever found each result.
"""
from __future__ import annotations

import contextvars
import math
import os
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa

from .. import store as S
from .elastic import Elastic
from .embed import make_embedder
from .project import KINDS, Projector, iso, now_us

SEARCHABLE = ("entities", "facts", "chunks", "schema", "documents")
RRF_K = 60
#: the marker a request must see applied before it reads (set from the cookie a write handed out)
WANT_SEQ: contextvars.ContextVar[tuple[str, int]] = contextvars.ContextVar("onto_want_seq", default=("", 0))
#: (valid_at, tx_at) for a time-travel read, when the caller asked for one
_WORD = re.compile(r"[a-z0-9]+")

LEXICAL = {
    "entities": ["name^4", "name.prefix^2", "name.prefix._2gram", "aliases^3", "aliases.prefix", "summary"],
    "facts": ["text^2", "subject_name^2", "object_name^2", "property_label", "value_norm", "quotes"],
    "chunks": ["text", "title"],
    "schema": ["label^4", "label.prefix^2", "aliases^3", "definition"],
    "documents": ["title^3", "body"],
    "versions": ["text", "name^2", "value_norm"],
}
BASE = {
    "entities": [{"term": {"status": "active"}}],
    "facts": [{"term": {"live": True}}],
    "chunks": [{"bool": {"must_not": {"term": {"status": "superseded"}}}}],
    "schema": [{"term": {"active": True}}],
    "documents": [{"bool": {"must_not": {"term": {"status": "superseded"}}}}],
    "versions": [],
}
HAS_VECTOR = ("entities", "facts", "chunks", "schema")


@dataclass
class When:
    """A point or a period on each time axis. Valid time: when a fact holds in the world. Transaction time: when the
    system believed it. A point asks "what held at t"; a period asks "what held at any moment of it"."""
    valid_at: str | None = None
    tx_at: str | None = None
    valid_from: str | None = None
    valid_to: str | None = None
    tx_from: str | None = None
    tx_to: str | None = None

    def __post_init__(self) -> None:
        for k, v in vars(self).items():
            if v and iso(v) is None:
                raise ValueError(f"{k} is not an ISO-8601 date or time: {v!r}")

    @property
    def any(self) -> bool:
        return any(vars(self).values())

    @property
    def travels(self) -> bool:
        """True when the question is about an earlier state of belief, which only the versions model can answer."""
        return bool(self.tx_at or self.tx_from or self.tx_to)

    def filters(self) -> list[dict[str, Any]]:
        out = []
        for axis, at, frm, to in (("valid", self.valid_at, self.valid_from, self.valid_to), ("tx", self.tx_at, self.tx_from, self.tx_to)):
            if at:
                out.append({"range": {axis: {"gte": at, "lte": at, "relation": "contains"}}})
            elif frm or to:
                out.append({"range": {axis: {**({"gte": frm} if frm else {}), **({"lt": to} if to else {}), "relation": "intersects"}}})
        return out

    def holds(self, doc: dict[str, Any]) -> bool:
        """The same test in process, for the fallback."""
        for axis, at, frm, to in (("valid", self.valid_at, self.valid_from, self.valid_to), ("tx", self.tx_at, self.tx_from, self.tx_to)):
            a, b = doc.get(f"{axis}_from") or "", doc.get(f"{axis}_to") or "9999"
            if at and not (a <= at < b):
                return False
            if (frm or to) and not (a < (to or "9999") and (frm or "") < b):
                return False
        return True


def rrf(rankings: dict[str, list[str]], k: int = RRF_K) -> list[tuple[str, float, dict[str, int]]]:
    """Reciprocal rank fusion: score(d) = sum over retrievers of 1 / (k + rank). Returns (id, score, rank per retriever)."""
    score: dict[str, float] = defaultdict(float)
    ranks: dict[str, dict[str, int]] = defaultdict(dict)
    for name, ids in rankings.items():
        for i, d in enumerate(ids, 1):
            score[d] += 1.0 / (k + i)
            ranks[d][name] = i
    return [(d, round(s, 6), ranks[d]) for d, s in sorted(score.items(), key=lambda x: (-x[1], x[0]))]


def present(kind: str, src: dict[str, Any]) -> dict[str, Any]:
    """One search result in the shape agents and the search box read."""
    t = {k: src.get(k) for k in ("valid_from", "valid_to", "tx_from", "tx_to")}
    if kind == "facts":
        v = src.get("view") or {}
        return {"kind": "fact", "id": src["id"], "label": src.get("text"), "text": src.get("text"), "subject": src.get("subject_name"),
                "subject_id": src.get("subject_id"), "property": src.get("property_label"), "property_id": src.get("property_id"),
                "object": src.get("object_name") or src.get("value_norm"), "object_id": src.get("object_id"), "confidence": src.get("confidence"),
                "review": src.get("review"), "stance": src.get("stance"), "state": src.get("state"), "proof_count": src.get("proof_count"),
                "evidence": [{"quote": e.get("quote"), "doc_id": e.get("doc_id"), "doc_title": e.get("doc_title")} for e in (v.get("evidence") or [])[:3]], **t}
    if kind == "entities":
        return {"kind": "entity", "id": src["id"], "label": src.get("name"), "text": src.get("summary") or src.get("name"), "aliases": src.get("aliases"),
                "class_id": src.get("class_id"), "review": src.get("review"), "facts": src.get("facts"), "documents": src.get("documents"), **t}
    if kind == "chunks":
        return {"kind": "passage", "id": src["id"], "label": src.get("title"), "text": src.get("text"), "doc_id": src.get("doc_id"),
                "start": src.get("start"), "end": src.get("end"), "source_type": src.get("source_type"), **t}
    if kind == "schema":
        return {"kind": src.get("kind"), "id": src["id"], "label": src.get("label"), "text": src.get("definition") or src.get("hint") or "",
                "aliases": src.get("aliases"), "review": src.get("review"), **t}
    if kind == "documents":
        return {"kind": "document", "id": src["id"], "label": src.get("title"), "text": (src.get("body") or "")[:400], "source_type": src.get("source_type"), **t}
    return {"kind": f"version:{src.get('kind')}", "id": src.get("vid"), "logical_id": src.get("logical_id"), "label": src.get("text"),
            "text": src.get("text"), "data": src.get("data"), "current": src.get("current"), **t}


class LocalIndex:
    """In-process stand-in for Elasticsearch: the same documents, BM25 and cosine over them. Rebuilt when the data changes."""

    def __init__(self, projector: Projector):
        self.p = projector
        self.stamp: tuple[Any, ...] | None = None
        self.docs: dict[str, dict[str, dict[str, Any]]] = {}
        self.toks: dict[str, dict[str, list[str]]] = {}
        self.df: dict[str, Counter[str]] = {}
        self.checked = 0.0

    def _stamp(self) -> tuple[Any, ...]:
        st = self.p.st
        with st.engine.connect() as c:
            return tuple(tuple(c.execute(sa.select(sa.func.count(), sa.func.max(t.c[col]))).one()) for t, col in (
                (S.oplog, "seq"), (S.assertions, "created_at"), (S.entities, "created_at"), (S.review_tags, "at"), (S.evidence, "id"),
                (S.chunks, "id"), (S.review_items, "decided_at")))

    @staticmethod
    def text_of(kind: str, d: dict[str, Any]) -> str:
        parts: list[Any] = {"entities": [d.get("name"), *(d.get("aliases") or []), d.get("summary")], "facts": [d.get("text"), *(d.get("quotes") or [])],
                            "chunks": [d.get("text"), d.get("title")], "schema": [d.get("label"), *(d.get("aliases") or []), d.get("definition")],
                            "documents": [d.get("title"), d.get("body")]}[kind]
        return " ".join(str(x) for x in parts if x)

    def refresh(self) -> None:
        if time.time() - self.checked < 0.5:
            return
        stamp = self._stamp()
        self.checked = time.time()
        if stamp == self.stamp:
            return
        for kind in SEARCHABLE:
            build = getattr(self.p, kind)
            self.docs[kind] = {d["id"]: d for page in self.p.pages(kind) for d in build(page)}
            self.toks[kind] = {i: _WORD.findall(self.text_of(kind, d).lower()) for i, d in self.docs[kind].items()}
            self.df[kind] = Counter(t for toks in self.toks[kind].values() for t in set(toks))
        self.stamp = stamp

    @staticmethod
    def passes(kind: str, d: dict[str, Any], filters: dict[str, Any], when: When) -> bool:
        if kind == "entities" and d["status"] != "active" or kind == "facts" and not d["live"] or kind == "schema" and not d["active"]:
            return False
        if kind in ("chunks", "documents") and d.get("status") == "superseded":
            return False
        for k, v in filters.items():
            have = d.get(k)
            want = v if isinstance(v, list) else [v]
            if not (set(have) & set(want) if isinstance(have, list) else have in want):
                return False
        return when.holds(d) if when.any else True

    def rank(self, kind: str, q: str, qvec: list[float] | None, size: int, filters: dict[str, Any], when: When) -> dict[str, list[str]]:
        self.refresh()
        docs = {i: d for i, d in self.docs[kind].items() if self.passes(kind, d, filters, when)}
        out: dict[str, list[str]] = {}
        qt = _WORD.findall(q.lower())
        n = max(1, len(self.docs[kind]))
        avg = sum(len(t) for t in self.toks[kind].values()) / n or 1.0
        scores = {}
        for i in docs:
            toks = self.toks[kind][i]
            tf = Counter(toks)
            s = 0.0
            for t in qt:
                f = tf.get(t, 0) or (0.5 if any(x.startswith(t) for x in tf) else 0)  # a typed prefix still matches
                if f:
                    idf = math.log(1 + (n - self.df[kind].get(t, 0) + 0.5) / (self.df[kind].get(t, 0) + 0.5))
                    s += idf * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * len(toks) / avg))
            if s > 0:
                head = _WORD.findall(str(docs[i].get("name") or docs[i].get("label") or docs[i].get("title") or "").lower())
                # a match in the name counts for more than one in the running text, as the field boosts do in Elasticsearch
                scores[i] = s * (1 + 2 * sum(1 for t in qt if any(h.startswith(t) for h in head)) / len(qt))
        out["lexical"] = sorted(scores, key=lambda i: (-scores[i], i))[:size]
        if qvec is not None and kind in HAS_VECTOR:
            sims = {i: sum(a * b for a, b in zip(qvec, d["vector"])) for i, d in docs.items() if d.get("vector")}
            out["vector"] = [i for i in sorted(sims, key=lambda i: (-sims[i], i))[:size] if sims[i] > 0.15]
        return out


class Search:
    def __init__(self, store: Any, es_url: str | None = None, prefix: str | None = None, embedder: Any = None):
        self.st = store
        self.embedder = embedder or make_embedder()
        self.projector = Projector(store, self.embedder)
        url = es_url if es_url is not None else os.environ.get("ONTOSVC_ES_URL", "")
        self.es: Elastic | None = None
        if url:
            self.es = Elastic(url, prefix or os.environ.get("ONTOSVC_ES_PREFIX", "onto"), self.embedder.dims,
                              api_key=os.environ.get("ONTOSVC_ES_API_KEY"), user=os.environ.get("ONTOSVC_ES_USER"),
                              password=os.environ.get("ONTOSVC_ES_PASSWORD"),
                              verify=os.environ.get("ONTOSVC_ES_CA_CERTS") or True)
        self.history: Any = None  # the version log read from Elasticsearch (history.py)
        self.asof: Any = None     # read models of past points (asof.py)
        if self.es is not None:
            from .asof import AsOf
            from .history import EsTemporal

            self.history, self.asof = EsTemporal(store, self), AsOf(self)
        self.local = LocalIndex(self.projector)
        self.wait_ms = int(os.environ.get("ONTOSVC_SYNC_WAIT_MS", "1500"))
        self._seen: tuple[str, int] = ("", 0)

    @property
    def enabled(self) -> bool:
        return self.es is not None

    # ---- index maintenance -------------------------------------------------------------------------------
    def apply(self, affected: dict[str, set[str]], version: int | None = None) -> dict[str, dict[str, int]]:
        """Rebuild the named documents from the write model and write them. An id with no row any more is deleted."""
        assert self.es is not None
        stats = {}
        for kind in ("entities", "facts", "documents", "chunks", "schema", "oplog", "blobs"):
            ids = sorted(affected.get(kind) or ())
            if not ids:
                continue
            ver = version or now_us()  # taken before the read: a later read always carries a later version
            if kind == "schema":
                docs = self.projector.schema(None if "*" in ids else ids)
                gone = [] if "*" in ids else [i for i in ids if i not in {d["id"] for d in docs}]
            else:
                docs = getattr(self.projector, kind)(ids)
                gone = [i for i in ids if i not in {d["id"] for d in docs}]
            stats[kind] = self.es.bulk(kind, docs, gone, ver)
        return stats

    def reindex(self, kinds: list[str] | None = None, log: Any = None) -> dict[str, int]:
        """Build each read model into a new index, then move the alias. Readers see the old index until the switch."""
        assert self.es is not None
        out = {}
        if kinds is None:
            # Without a versions table the versions index is itself the record of history (built from the change stream),
            # so a routine rebuild leaves it alone. Name it explicitly to start history afresh from the current rows.
            keep_history = not self.projector.has_versions_table() and self.es.serving("versions") is not None
            kinds = [k for k in KINDS if not (k == "versions" and keep_history)]
        for kind in kinds:
            new = self.es.create(kind)
            n = 0
            if kind == "versions":
                if not self.projector.has_versions_table():
                    from .cdc import wal_lsn

                    self.es.set_checkpoint(history_floor_lsn=wal_lsn(self.st))
                for docs in self.projector.version_pages():
                    self.es.bulk(kind, docs, version=now_us(), only=new)
                    n += len(docs)
            else:
                for page in self.projector.pages(kind):
                    ver = now_us()
                    docs = getattr(self.projector, kind)(page)
                    self.es.bulk(kind, docs, version=ver, only=new)
                    n += len(docs)
            self.es.req("POST", f"/{new}/_refresh")
            self.es.swap(kind, new)
            out[kind] = n
            if log:
                log(f"{kind}: {n} documents in {new}")
        return out

    def ensure(self) -> dict[str, int]:
        """Create missing read models and fill the ones that were just created."""
        assert self.es is not None
        made = self.es.ensure(KINDS)
        return self.reindex(made) if made else {}

    def status(self) -> dict[str, Any]:
        if not self.es:
            return {"engine": "in-process", "embedder": self.embedder.name, "elasticsearch": None}
        P = self.projector
        src = {"entities": S.entities, "facts": S.assertions, "documents": S.documents, "chunks": S.chunks}
        models = {}
        for kind in KINDS:
            m: dict[str, Any] = {"index": self.es.serving(kind), "documents": self.es.count(kind)}
            if kind in src:
                m["rows"] = self.st.count(src[kind])
                m["in_sync"] = m["rows"] == m["documents"]
            models[kind] = m
        cp = self.es.checkpoint()
        return {"engine": "elasticsearch", "embedder": self.embedder.name, "elasticsearch": self.es.ping().get("version", {}).get("number"),
                "models": models, "checkpoint": cp, "time_travel": {"from_elasticsearch": self.history.ready(), **self.asof.status()}, "history": "versions table" if P.has_versions_table() else "derived from the change stream"}

    # ---- freshness ---------------------------------------------------------------------------------------
    def fresh(self) -> bool:
        """Wait, briefly, until the change stream has applied the caller's own last write. Reads are eventually consistent;
        this only keeps a person from seeing the list as it was before the edit they just made."""
        epoch, want = WANT_SEQ.get()
        if not self.es or not want or (epoch, want) <= self._seen or self.wait_ms <= 0:
            return True
        end = time.time() + self.wait_ms / 1000
        while True:
            cp = self.es.checkpoint()
            if cp.get("epoch") == epoch:
                self._seen = (epoch, max(int(cp.get("seq") or 0), self._seen[1] if self._seen[0] == epoch else 0))
                if self._seen[1] >= want:
                    return True
            if time.time() >= end:
                return False
            time.sleep(0.03)

    # ---- hybrid search -----------------------------------------------------------------------------------
    @staticmethod
    def lexical_query(kind: str, q: str) -> dict[str, Any]:
        fields = LEXICAL[kind]
        plain = [f for f in fields if ".prefix" not in f]
        should: list[dict[str, Any]] = [{"multi_match": {"query": q, "fields": plain, "type": "best_fields", "fuzziness": "AUTO", "prefix_length": 1}},
                                        {"multi_match": {"query": q, "fields": plain, "type": "phrase", "boost": 2}}]
        if len(plain) < len(fields):
            should.append({"multi_match": {"query": q, "fields": [f for f in fields if ".prefix" in f], "type": "bool_prefix"}})
        return {"bool": {"should": should, "minimum_should_match": 1}}

    def search(self, q: str, kinds: list[str] | None = None, mode: str = "hybrid", limit: int = 10, filters: dict[str, Any] | None = None,
               when: When | None = None, budget_tokens: int | None = None, trace: bool = False, pool: int = 50) -> dict[str, Any]:
        """Search every requested read model and return one fused, ranked list per kind plus an overall list.

        mode: lexical (BM25), vector (nearest neighbours), hybrid (both, fused by reciprocal rank).
        filters: exact-match field filters, e.g. {"class_path": "cls_x", "review": ["ACCEPTED", "REVIEWED"]}.
        when: point or period on either time axis. A transaction-time question is answered from the versions model.
        budget_tokens: stop adding results once their text would exceed this many tokens (4 characters per token).
        """
        if mode not in ("hybrid", "lexical", "vector"):
            raise ValueError("mode is one of hybrid, lexical, vector")
        when = when or When()
        filters = filters or {}
        kinds = [k for k in (kinds or ["entities", "facts", "chunks", "schema"])]
        if when.travels and self.es:
            kinds = ["versions"]
        bad = [k for k in kinds if k not in (*SEARCHABLE, "versions")]
        if bad:
            raise ValueError(f"unknown kind {bad[0]!r} (entities, facts, chunks, schema, documents)")
        q = (q or "").strip()
        t0 = time.time()
        tr: dict[str, Any] = {"mode": mode, "engine": "elasticsearch" if self.es else "in-process", "embedder": self.embedder.name, "retrievers": []}
        if not q:
            return {"query": q, "results": [], "by_kind": {}, **({"trace": tr} if trace else {})}
        qvec = self.embedder.embed([q])[0] if mode != "lexical" else None
        rankings: dict[str, dict[str, list[str]]] = {}
        sources: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        if self.es:
            self.fresh()
            jobs: list[tuple[str, str, dict[str, Any]]] = []
            for kind in kinds:
                flt = [*BASE[kind], *when.filters(), *({"terms": {k: v if isinstance(v, list) else [v]}} for k, v in filters.items())]
                src = {"excludes": ["vector", "body"] if kind != "documents" else ["vector"]}
                if mode != "vector":
                    jobs.append((kind, "lexical", {"size": pool, "_source": src, "query": {"bool": {"must": self.lexical_query(kind, q), "filter": flt}}}))
                if mode != "lexical" and kind in HAS_VECTOR:
                    jobs.append((kind, "vector", {"size": pool, "_source": src, "min_score": 0.575,  # cosine 0.15 on Elasticsearch's (1 + cos) / 2 scale
                                                  "knn": {"field": "vector", "query_vector": qvec, "k": pool, "num_candidates": max(100, pool * 4),
                                                          "filter": {"bool": {"filter": flt}}}}))
            for (kind, name, _), r in zip(jobs, self.es.msearch([(k, b) for k, _, b in jobs]) if jobs else []):
                rankings.setdefault(kind, {})[name] = [h["_id"] for h in r["hits"]["hits"]]
                for h in r["hits"]["hits"]:
                    sources[kind][h["_id"]] = h["_source"]
                tr["retrievers"].append({"kind": kind, "retriever": name, "hits": len(r["hits"]["hits"]), "took_ms": r.get("took")})
        else:
            for kind in [k for k in kinds if k != "versions"]:
                got = self.local.rank(kind, q, qvec, pool, filters, when)
                rankings[kind] = {n: ids for n, ids in got.items() if mode == "hybrid" or n == mode}
                sources[kind] = self.local.docs[kind]
                tr["retrievers"] += [{"kind": kind, "retriever": n, "hits": len(ids)} for n, ids in rankings[kind].items()]
        by_kind: dict[str, list[dict[str, Any]]] = {}
        merged: list[dict[str, Any]] = []
        for kind, rk in rankings.items():
            rows = []
            for i, score, ranks in rrf(rk)[:limit]:
                rows.append({**present(kind, sources[kind][i]), "score": score, **({"ranks": ranks} if trace else {})})
            by_kind[kind] = rows
            merged += rows
        merged.sort(key=lambda r: (-r["score"], r["id"]))
        merged = merged[:limit]
        used = 0
        if budget_tokens:
            kept = []
            for r in merged:
                cost = max(1, len((r.get("text") or "") + (r.get("label") or "")) // 4)
                if kept and used + cost > budget_tokens:
                    break
                kept.append(r)
                used += cost
            merged = kept
        out: dict[str, Any] = {"query": q, "results": merged, "by_kind": by_kind}
        if budget_tokens:
            out["tokens"] = used
        if trace:
            tr["took_ms"] = round((time.time() - t0) * 1000, 1)
            tr["fusion"] = {"method": "reciprocal rank", "k": RRF_K}
            out["trace"] = tr
        return out
