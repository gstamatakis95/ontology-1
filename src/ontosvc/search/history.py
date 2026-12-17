"""Time travel answered by Elasticsearch.

`bitemporal.Temporal` reads the `versions` table in Postgres. `EsTemporal` answers the same questions (snapshot at a
point, one thing's history, ranges on either axis, what was learned in a window, the extent of both axes) from the
`versions` index that the change stream keeps. The store asks it whenever a request looks at another point in time,
so a time-travel read on any route no longer scans `versions` in Postgres.

Two details make the answers identical to the table's, not just close:

  * Elasticsearch keeps dates to the millisecond, the store ticks in microseconds, and a valid-time bound can be a
    plain day. So Elasticsearch is asked a slightly wider question (bounds compared with <= and >= at its own
    resolution) and the exact half-open test is then made here, on the original strings, the same way SQL makes it.
  * Each version document carries the full row (`row`: not indexed, only returned), so a snapshot is rebuilt from what
    Elasticsearch returns alone.

The index is eventually consistent. A question about a past moment the index already covers is answered from it with
no look at Postgres. A question about the latest belief first checks that the index has the newest version (two
index lookups in Postgres, a short wait for the stream), because the store keeps a snapshot once it is built.

Anything that keeps the index from answering (no cluster, an index built before `row` existed, a transport error, an
index that stays behind) falls back to the table for that call and is counted in `stats`.
"""
from __future__ import annotations

import datetime as dt
import logging
import time
from typing import Any

import sqlalchemy as sa

from .. import bitemporal as bt
from .elastic import EsError

log = logging.getLogger("ontosvc.search.history")
PAGE = 5000
_ROW = ["row"]


class NotServed(RuntimeError):
    """The index cannot answer this exactly (for example it was built before version documents carried the row)."""


def _missing(field: str) -> dict[str, Any]:
    return {"bool": {"must_not": {"exists": {"field": field}}}}


def _le(field: str, at: str) -> dict[str, Any]:
    """field <= at, or no lower bound. Wider than the exact test by at most Elasticsearch's resolution."""
    return {"bool": {"should": [_missing(field), {"range": {field: {"lte": at}}}], "minimum_should_match": 1}}


def _ge(field: str, at: str) -> dict[str, Any]:
    return {"bool": {"should": [_missing(field), {"range": {field: {"gte": at}}}], "minimum_should_match": 1}}


def tx_filter(tx_at: str | None) -> list[dict[str, Any]]:
    return [{"term": {"current": True}}] if tx_at is None else [{"range": {"tx_from": {"lte": tx_at}}}, _ge("tx_to", tx_at)]


def valid_filter(valid_at: str) -> list[dict[str, Any]]:
    return [_le("valid_from", valid_at), _ge("valid_to", valid_at)]


def believed(v: dict[str, Any], tx_at: str | None) -> bool:
    return v["tx_to"] is None if tx_at is None else v["tx_from"] <= tx_at and (v["tx_to"] is None or v["tx_to"] > tx_at)


def held(v: dict[str, Any], valid_at: str) -> bool:
    return (v["valid_from"] is None or v["valid_from"] <= valid_at) and (v["valid_to"] is None or v["valid_to"] > valid_at)


def _order(v: dict[str, Any]) -> tuple[str, str, str]:
    """Belief order, with the same tie-break the table uses."""
    return v["tx_from"], v["valid_from"] or "", v["vid"]


class EsTemporal(bt.Temporal):
    def __init__(self, store: Any, search: Any):
        super().__init__(store)
        self.search = search
        self.es = search.es
        self.stats = {"elasticsearch": 0, "fallback": 0}
        self._warned = False

    # ---- plumbing --------------------------------------------------------------------------------------
    def _scan(self, flt: list[dict[str, Any]], order: str = "vid", limit: int | None = None) -> list[dict[str, Any]]:
        """Every version document that passes the filters, as version rows. With a limit the scan follows `order`
        (transaction time, at Elasticsearch's resolution) and stops once the limit is safely passed: after the first
        row beyond it whose millisecond differs, so that the exact sort made by the caller cannot change the cut."""
        self.search.fresh()  # a reader who has just written waits for the stream to bring that write, as on every list
        sort = [{"vid": "asc"}] if order == "vid" else [{"tx_from": "asc"}, {"vid": "asc"}]
        out: list[dict[str, Any]] = []
        after: list[Any] | None = None
        edge: Any = None
        while True:
            body = {"size": PAGE, "query": {"bool": {"filter": flt}}, "sort": sort, "_source": _ROW, "track_total_hits": False,
                    **({"search_after": after} if after else {})}
            hits = self.es.search("versions", body)["hits"]["hits"]
            for h in hits:
                row = h["_source"].get("row")
                if row is None:
                    raise NotServed("version documents carry no row: rebuild the index with `ontosvc search reindex versions`")
                if limit is not None and len(out) >= limit:
                    if edge is None:
                        edge = out[limit - 1]["_ms"]
                    if h["sort"][0] != edge:
                        return out
                out.append({**row, "_ms": h["sort"][0]})
            if len(hits) < PAGE:
                return out
            after = hits[-1]["sort"]

    def _edge(self, field: str, order: str, flt: list[dict[str, Any]] | None = None) -> str | None:
        """The exact smallest or largest value of a time field. Elasticsearch orders by millisecond; the few hits that
        share the extreme millisecond are compared here on their original strings."""
        hits = self.es.search("versions", {"size": 50, "_source": _ROW, "sort": [{field: order}],
                                           "query": {"bool": {"filter": [{"exists": {"field": field}}, *(flt or [])]}}})["hits"]["hits"]
        if hits and "row" not in hits[0]["_source"]:
            raise NotServed("version documents carry no row: rebuild the index with `ontosvc search reindex versions`")
        vals = [h["_source"]["row"][field] for h in hits if h["sort"] == hits[0]["sort"] and h["_source"]["row"].get(field)]
        return (min if order == "asc" else max)(vals) if vals else None

    def _caught_up(self, tx_at: str | None = None) -> None:
        """Make sure the index holds every belief the question is about. The stream is ordered, so the index is complete
        up to its newest version: a question about a moment before that needs no further check. A question about the
        latest belief is compared with the newest version in the table (two index lookups), waiting briefly for the
        stream; if the index stays behind, the table answers instead, because a snapshot is kept once built."""
        newest = self._edge("tx_from", "desc")
        if tx_at is not None and newest is not None and tx_at < newest:
            return
        V = self.V
        with self.store.raw_engine.connect() as c:
            want = tuple(c.execute(sa.select(sa.func.max(V.c.tx_from), sa.func.max(V.c.tx_to))).one())
        end = time.time() + max(0, self.search.wait_ms) / 1000
        while True:
            have = (newest, self._edge("tx_to", "desc"))
            if all(w is None or (h is not None and h >= w) for h, w in zip(have, want)):
                return
            if time.time() >= end:
                raise NotServed(f"the versions index is behind the table (newest belief {have[0]}, table {want[0]})")
            time.sleep(0.05)
            self.es.refresh(["versions"])
            newest = self._edge("tx_from", "desc")

    def _served(self, name: str, es: Any, pg: Any) -> Any:
        try:
            out = es()
            self.stats["elasticsearch"] += 1
            return out
        except (EsError, NotServed, OSError, KeyError) as e:  # httpx transport errors are OSError subclasses or wrap one
            self._fall(name, e)
        except Exception as e:  # noqa: BLE001  (httpx.HTTPError and anything the transport raises: the table still answers)
            self._fall(name, e)
        return pg()

    def _fall(self, name: str, e: Exception) -> None:
        self.stats["fallback"] += 1
        if not self._warned:
            self._warned = True
            log.warning("time travel: %s answered from the versions table, not Elasticsearch (%s)", name, str(e)[:200])

    @staticmethod
    def _clean(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for r in rows:
            r.pop("_ms", None)
        return rows

    # ---- the reads of bitemporal.Temporal ------------------------------------------------------------------
    def snapshot(self, kind: str, valid_at: str | None = None, tx_at: str | None = None, valid_filter: bool = True) -> list[dict[str, Any]]:
        def es() -> list[dict[str, Any]]:
            self._caught_up(tx_at)
            world = valid_at is not None and valid_filter
            flt = [{"term": {"kind": kind}}, *tx_filter(tx_at), *(globals()["valid_filter"](valid_at) if world else [])]
            rows = [v for v in self._scan(flt) if believed(v, tx_at) and (not world or held(v, valid_at))]  # type: ignore[arg-type]
            return self._clean(sorted(rows, key=lambda v: (v["id"], *_order(v))))
        return self._served("snapshot", es, lambda: bt.Temporal.snapshot(self, kind, valid_at, tx_at, valid_filter))

    def get(self, kind: str, id_: str, tx_at: str | None = None) -> dict[str, Any] | None:
        def es() -> dict[str, Any] | None:
            self._caught_up(tx_at)
            rows = [v for v in self._scan([{"term": {"key": f"{kind}:{id_}"}}, *tx_filter(tx_at)]) if believed(v, tx_at)]
            rows = self._clean(sorted(rows, key=_order))
            return rows[-1] if rows else None
        return self._served("get", es, lambda: bt.Temporal.get(self, kind, id_, tx_at))

    def history(self, kind: str, id_: str) -> list[dict[str, Any]]:
        def es() -> list[dict[str, Any]]:
            self._caught_up()
            rows = self._clean(sorted(self._scan([{"term": {"key": f"{kind}:{id_}"}}]), key=_order))
            return bt.with_changes(rows)
        return self._served("history", es, lambda: bt.Temporal.history(self, kind, id_))

    def range(self, kind: str | None = None, valid_from: str | None = None, valid_to: str | None = None,
              tx_from: str | None = None, tx_to: str | None = None, limit: int = 5000) -> list[dict[str, Any]]:
        def es() -> list[dict[str, Any]]:
            flt: list[dict[str, Any]] = [{"term": {"kind": kind}}] if kind else []
            if valid_to is not None:
                flt.append(_le("valid_from", valid_to))
            if valid_from is not None:
                flt.append(_ge("valid_to", valid_from))
            if tx_to is not None:
                flt.append({"range": {"tx_from": {"lte": tx_to}}})
            if tx_from is not None:
                flt.append(_ge("tx_to", tx_from))

            def ok(v: dict[str, Any]) -> bool:
                return ((valid_to is None or v["valid_from"] is None or v["valid_from"] < valid_to)
                        and (valid_from is None or v["valid_to"] is None or v["valid_to"] > valid_from)
                        and (tx_to is None or v["tx_from"] < tx_to) and (tx_from is None or v["tx_to"] is None or v["tx_to"] > tx_from))
            return self._window(flt, ok, limit)
        return self._served("range", es, lambda: bt.Temporal.range(self, kind, valid_from, valid_to, tx_from, tx_to, limit))

    def learned(self, tx_from: str | None, tx_to: str | None = None, kind: str | None = None, limit: int = 2000) -> list[dict[str, Any]]:
        def es() -> list[dict[str, Any]]:
            flt: list[dict[str, Any]] = [{"term": {"kind": kind}}] if kind else []
            if tx_from is not None:
                flt.append({"range": {"tx_from": {"gte": tx_from}}})
            if tx_to is not None:
                flt.append({"range": {"tx_from": {"lte": tx_to}}})
            return self._window(flt, lambda v: (tx_from is None or v["tx_from"] >= tx_from) and (tx_to is None or v["tx_from"] < tx_to), limit)
        return self._served("learned", es, lambda: bt.Temporal.learned(self, tx_from, tx_to, kind, limit))

    def _window(self, flt: list[dict[str, Any]], ok: Any, limit: int) -> list[dict[str, Any]]:
        """The first `limit` exact matches in (tx_from, vid) order. The wider filter can let through rows the exact test
        drops, so the scan is repeated with more room until enough exact rows are in hand or the index is exhausted."""
        self._caught_up()
        want = limit
        while True:
            got = self._scan(flt, order="tx", limit=want)
            rows = sorted((v for v in got if ok(v)), key=lambda v: (v["tx_from"], v["vid"]))
            if len(rows) >= limit or len(got) < want:
                return self._clean(rows[:limit])
            want *= 2

    def axes(self) -> dict[str, Any]:
        def es() -> dict[str, Any]:
            self._caught_up()
            edge = self._edge
            facts = [{"term": {"kind": "assertions"}}]
            ends = [edge("valid_to", "desc", facts), edge("valid_from", "desc", [*facts, _missing("valid_to")])]
            marks: list[dict[str, Any]] = []
            after: dict[str, Any] | None = None
            while True:
                comp: dict[str, Any] = {"size": 1000, "sources": [{"at": {"date_histogram": {"field": "tx_from", "fixed_interval": "1s"}}},
                                                                 {"author_kind": {"terms": {"field": "author_kind", "missing_bucket": True}}}]}
                if after:
                    comp["after"] = after
                r = self.es.search("versions", {"size": 0, "track_total_hits": True, "aggs": {"m": {"composite": comp}}})
                agg = r["aggregations"]["m"]
                marks += [{"at": dt.datetime.fromtimestamp(b["key"]["at"] / 1000, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
                           "author_kind": b["key"]["author_kind"], "n": b["doc_count"]} for b in agg["buckets"]]
                after = agg.get("after_key")
                if not after or len(agg["buckets"]) < 1000:
                    break
            marks.sort(key=lambda m: (m["at"], m["author_kind"] or ""))
            return {"tx": {"min": edge("tx_from", "asc"), "max": edge("tx_from", "desc")},
                    "valid": {"min": edge("valid_from", "asc", facts), "max": max((e for e in ends if e), default=None)},
                    "versions": int(r["hits"]["total"]["value"]), "tx_marks": marks[-400:]}
        return self._served("axes", es, lambda: bt.Temporal.axes(self))
