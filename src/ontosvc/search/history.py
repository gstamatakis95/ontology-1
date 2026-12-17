"""The version log, read from Elasticsearch.

`EsTemporal` answers what `bitemporal.Temporal` answers (snapshot at a point, history of one thing, ranges on
either axis, what was learned in a window, the extent of both axes) from the `versions` index instead of the
`versions` table. It returns the same rows, so everything built on those reads works unchanged: the store's
snapshot of a past point, the `/temporal` routes, the agent tools.

Exactness. The index keeps each version's four times twice: as date fields, which Elasticsearch holds to the
millisecond, and as written (`raw`), to the microsecond the log is ordered by. A query first narrows with the
date fields, with bounds wide enough that nothing that should match is left out, and then applies the write
model's own comparison to the raw strings. Two versions that changed hands inside one millisecond are therefore
told apart exactly as Postgres tells them apart.

Reads here are eventually consistent: a version is visible once the change stream has applied it. A reader that
has just written waits for its own write (`Search.fresh`), as on every other Elasticsearch read.
"""
from __future__ import annotations

import datetime as dt
import time
from typing import Any, Iterable

from .. import bitemporal as bt
from .elastic import REV, EsError
from .project import ms

DAY_MS = 86_400_000
_SRC = ["vid", "kind", "logical_id", "raw", "row", "author", "author_kind", "reason", "prev_vid"]
#: a transaction time this much older than the newest version indexed is taken as settled: nothing will arrive below it
SETTLE_S = 900


def _le(field: str, at: int | None, slack: int = 0) -> list[dict[str, Any]]:
    return [] if at is None else [{"range": {field: {"lte": at + slack, "format": "epoch_millis"}}}]


def _open_or_ge(field: str, at: int | None, slack: int = 0) -> list[dict[str, Any]]:
    """The bound is missing (open interval, or a free-text value the date field does not hold) or not before `at`."""
    if at is None:
        return []
    return [{"bool": {"should": [{"bool": {"must_not": {"exists": {"field": field}}}}, {"range": {field: {"gte": at - slack, "format": "epoch_millis"}}}],
                      "minimum_should_match": 1}}]


def _open_or_le(field: str, at: int | None, slack: int = 0) -> list[dict[str, Any]]:
    if at is None:
        return []
    return [{"bool": {"should": [{"bool": {"must_not": {"exists": {"field": field}}}}, {"range": {field: {"lte": at + slack, "format": "epoch_millis"}}}],
                      "minimum_should_match": 1}}]


def _row(src: dict[str, Any]) -> dict[str, Any]:
    raw = src.get("raw") or {}
    return {"vid": src["vid"], "kind": src["kind"], "id": src["logical_id"], "valid_from": raw.get("valid_from"), "valid_to": raw.get("valid_to"),
            "tx_from": raw.get("tx_from"), "tx_to": raw.get("tx_to"), "author_kind": src.get("author_kind"), "author": src.get("author"),
            "reason": src.get("reason"), "prev_vid": src.get("prev_vid"), "data": src.get("row") or {}}


class EsTemporal(bt.Temporal):
    """`Temporal` over the `versions` index. `check()` (the invariants of the write model) still reads the table."""

    def __init__(self, store: Any, search: Any):
        super().__init__(store)
        self.search, self.es = search, search.es
        self._ready: tuple[bool, float] = (False, 0.0)

    # ---- is the index able to answer? ----------------------------------------------------------------------
    def ready(self) -> bool:
        """True once the `versions` and `oplog` indices carry whole rows and the source texts are indexed. Until then
        (an index built by an older release, before `ontosvc search reindex`) the caller reads the table instead."""
        ok, at = self._ready
        if ok or time.time() - at < 15:
            return ok
        try:
            ok = all(self.es.rev(k) >= REV.get(k, 1) for k in ("versions", "oplog")) and self.es.serving("blobs") is not None
        except Exception:  # Elasticsearch is away: the table still answers
            ok = False
        self._ready = (ok, time.time())
        return ok

    # ---- fetch ---------------------------------------------------------------------------------------------
    def _scan(self, flt: list[dict[str, Any]], by_tx: bool = False) -> Iterable[dict[str, Any]]:
        self.search.fresh()
        body: dict[str, Any] = {"query": {"bool": {"filter": flt}}, "_source": _SRC}
        if by_tx:
            body["sort"] = [{"tx_from": "asc"}, {"vid": "asc"}]
        for h in self.es.scan("versions", body):
            yield _row(h["_source"])

    @staticmethod
    def _tx_coarse(tx_at: str | None) -> list[dict[str, Any]]:
        if tx_at is None:
            return [{"term": {"current": True}}]
        at = ms(tx_at)
        return [*_le("tx_from", at), *_open_or_ge("tx_to", at)]

    @staticmethod
    def _tx_holds(v: dict[str, Any], tx_at: str | None) -> bool:
        if tx_at is None:
            return v["tx_to"] is None
        return v["tx_from"] <= tx_at and (v["tx_to"] is None or v["tx_to"] > tx_at)

    # ---- point ---------------------------------------------------------------------------------------------
    def snapshot(self, kind: str, valid_at: str | None = None, tx_at: str | None = None, valid_filter: bool = True) -> list[dict[str, Any]]:
        flt = [{"term": {"kind": kind}}, *self._tx_coarse(tx_at)]
        use_valid = valid_at is not None and valid_filter
        if use_valid:
            at = ms(valid_at)  # a day of slack: a day and an instant of that day compare as text, not as moments
            flt += [*_open_or_le("valid_from", at, DAY_MS), *_open_or_ge("valid_to", at, DAY_MS)]
        out = [v for v in self._scan(flt) if self._tx_holds(v, tx_at) and (
            not use_valid or ((v["valid_from"] is None or v["valid_from"] <= valid_at) and (v["valid_to"] is None or v["valid_to"] > valid_at)))]
        return sorted(out, key=lambda v: (v["id"], v["tx_from"], v["vid"]))

    def get(self, kind: str, id_: str, tx_at: str | None = None) -> dict[str, Any] | None:
        r = sorted((v for v in self._scan([{"term": {"kind": kind}}, {"term": {"logical_id": id_}}, *self._tx_coarse(tx_at)]) if self._tx_holds(v, tx_at)),
                   key=lambda v: v["tx_from"])
        return r[-1] if r else None

    # ---- one thing over time -------------------------------------------------------------------------------
    def versions_of(self, kind: str, id_: str) -> list[dict[str, Any]]:
        return sorted(self._scan([{"term": {"kind": kind}}, {"term": {"logical_id": id_}}]), key=lambda v: (v["tx_from"], v["vid"]))

    def facts_of(self, entity_id: str, property_id: str | None = None, as_subject: bool = False) -> list[dict[str, Any]]:
        ends = ("subject_id",) if as_subject else ("subject_id", "object_id")
        flt: list[dict[str, Any]] = [{"term": {"kind": "assertions"}},
                                     {"bool": {"should": [{"term": {k: entity_id}} for k in ends], "minimum_should_match": 1}}]
        if property_id is not None:
            flt.append({"term": {"property_id": property_id}})
        return sorted(self._scan(flt), key=lambda v: (v["tx_from"], v["vid"]))

    # ---- ranges --------------------------------------------------------------------------------------------
    def _first(self, flt: list[dict[str, Any]], keep: Any, limit: int | None) -> list[dict[str, Any]]:
        """The first `limit` matching versions in (tx_from, vid) order. The index orders by millisecond, so reading goes
        on to the end of the millisecond the limit falls in before the exact order decides."""
        out: list[dict[str, Any]] = []
        edge: str | None = None
        for v in self._scan(flt, by_tx=True):
            if limit and len(out) >= limit:
                edge = edge or out[-1]["tx_from"][:23]
                if v["tx_from"][:23] > edge:
                    break
            if keep(v):
                out.append(v)
        out.sort(key=lambda v: (v["tx_from"], v["vid"]))
        return out[:limit] if limit else out

    def range(self, kind: str | None = None, valid_from: str | None = None, valid_to: str | None = None,
              tx_from: str | None = None, tx_to: str | None = None, limit: int = 5000) -> list[dict[str, Any]]:
        flt: list[dict[str, Any]] = [{"term": {"kind": kind}}] if kind else []
        flt += [*_open_or_le("valid_from", ms(valid_to), DAY_MS), *_open_or_ge("valid_to", ms(valid_from), DAY_MS),
                *_le("tx_from", ms(tx_to)), *_open_or_ge("tx_to", ms(tx_from))]

        def keep(v: dict[str, Any]) -> bool:
            return ((valid_to is None or v["valid_from"] is None or v["valid_from"] < valid_to)
                    and (valid_from is None or v["valid_to"] is None or v["valid_to"] > valid_from)
                    and (tx_to is None or v["tx_from"] < tx_to) and (tx_from is None or v["tx_to"] is None or v["tx_to"] > tx_from))
        return self._first(flt, keep, limit)

    def learned(self, tx_from: str | None, tx_to: str | None = None, kind: str | None = None, limit: int = 2000) -> list[dict[str, Any]]:
        flt: list[dict[str, Any]] = [{"term": {"kind": kind}}] if kind else []
        if (a := ms(tx_from)) is not None:
            flt.append({"range": {"tx_from": {"gte": a, "format": "epoch_millis"}}})
        flt += _le("tx_from", ms(tx_to))
        return self._first(flt, lambda v: (tx_from is None or v["tx_from"] >= tx_from) and (tx_to is None or v["tx_from"] < tx_to), limit)

    # ---- axes ----------------------------------------------------------------------------------------------
    def _edge(self, field: str, last: bool, flt: list[dict[str, Any]]) -> str | None:
        """The smallest (or largest) value of one of the four times, as written. The date field finds the millisecond;
        the raw strings of that millisecond decide."""
        q = {"bool": {"filter": [*flt, {"exists": {"field": field}}]}}
        r = self.es.search("versions", {"size": 1, "query": q, "sort": [{field: "desc" if last else "asc"}], "_source": False})
        if not r["hits"]["hits"]:
            return None
        at = r["hits"]["hits"][0]["sort"][0]
        r = self.es.search("versions", {"size": 500, "_source": ["raw"],
                                        "query": {"bool": {"filter": [*flt, {"range": {field: {"gte": at, "lte": at, "format": "epoch_millis"}}}]}}})
        vals = [h["_source"]["raw"][field] for h in r["hits"]["hits"] if h["_source"]["raw"].get(field)]
        return (max(vals) if last else min(vals)) if vals else None

    def axes(self) -> dict[str, Any]:
        self.search.fresh()
        facts = [{"term": {"kind": "assertions"}}]
        ends = [x for x in (self._edge("valid_to", True, facts),
                            self._edge("valid_from", True, [*facts, {"bool": {"must_not": {"exists": {"field": "valid_to"}}}}])) if x]
        r = self.es.search("versions", {"size": 0, "track_total_hits": True, "aggs": {"marks": {"composite": {"size": 400, "sources": [
            {"at": {"date_histogram": {"field": "tx_from", "fixed_interval": "1s", "order": "desc"}}},
            {"who": {"terms": {"field": "author_kind", "order": "desc", "missing_bucket": True}}}]}}}})
        marks = [{"at": dt.datetime.fromtimestamp(b["key"]["at"] / 1000, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
                  "author_kind": b["key"]["who"], "n": b["doc_count"]} for b in reversed(r["aggregations"]["marks"]["buckets"])]
        return {"tx": {"min": self._edge("tx_from", False, []), "max": self._edge("tx_from", True, [])},
                "valid": {"min": self._edge("valid_from", False, facts), "max": max(ends) if ends else None},
                "versions": r["hits"]["total"]["value"], "tx_marks": marks}

    # ---- what a snapshot needs beside versions -----------------------------------------------------------------
    def log_rows(self, tx_at: str | None = None) -> list[dict[str, Any]]:
        """The operation log up to a transaction time (all of it when none is given), in order."""
        self.search.fresh()
        flt = _le("created_at", ms(tx_at))
        rows = [h["_source"]["row"] for h in self.es.scan("oplog", {"query": {"bool": {"filter": flt}}, "_source": ["row"], "sort": [{"seq": "asc"}]})]
        return [r for r in rows if tx_at is None or (r.get("created_at") or "") <= tx_at]

    def blob_text(self, shas: list[str]) -> dict[str, str]:
        """Source text by content hash."""
        return {i: d.get("text") for i, d in self.es.mget("blobs", shas, ["text"]).items()}

    def stamp(self, tx_at: str | None) -> Any:
        """What a cached answer for a point depends on. A transaction time well behind the newest version indexed is
        settled and needs nothing (None). Anything else, above all 'latest belief', changes whenever the log does."""
        self.search.fresh()
        r = self.es.search("versions", {"size": 1, "track_total_hits": True, "_source": ["raw"], "sort": [{"tx_from": "desc"}],
                                        "aggs": {"seq": {"max": {"field": "_seq_no"}}}})
        hits = r["hits"]["hits"]
        newest = hits[0]["_source"]["raw"]["tx_from"] if hits else ""
        if tx_at is not None and (ms(newest) or 0) - (ms(tx_at) or 0) > SETTLE_S * 1000:
            return None
        return [r["hits"]["total"]["value"], r["aggregations"]["seq"]["value"], newest]


__all__ = ["EsTemporal", "EsError", "ms"]
