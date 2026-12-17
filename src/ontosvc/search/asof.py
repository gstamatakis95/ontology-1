"""Read models of a past point, in Elasticsearch.

The ordinary read models (`facts`, `entities`, ...) hold the present. A request that names a point of the
valid-by-transaction plane gets its own set, built on first use from the version log in Elasticsearch
(history.py) with the same document builders (project.py), under its own index prefix:

    <prefix>-asof-<key>-facts, -entities, -documents, -schema, -oplog

`views.Views` then answers the request from that set exactly as it answers a present-day request from the
live one, so every list, facet, graph slice and count of the workbench works at any point with no code of its
own. The write database is not read at all.

The first read of a point does not wait for its set. The build starts in the background and, until it is done,
the reads of that point are answered in process from a snapshot loaded out of the same version index (what the
service did before, with Elasticsearch in place of the versions table). So the first read costs what it used to,
later ones cost what a present-day read costs, and Postgres is read by neither.

A set is keyed by the point and, unless the point's transaction time is settled, by the state of the log, so
"what was true in March, as we believe today" is rebuilt after the next write and "what we believed on the 3rd"
is built once. Sets are few and short-lived: the newest `ONTOSVC_ASOF_KEEP` (6) are kept, none longer than
`ONTOSVC_ASOF_TTL_S` (3600) after its last use. A build is proportional to what existed at the point; one runs at
a time, and a point nobody asked for again while it waited is skipped.
"""
from __future__ import annotations

import contextvars
import copy
import hashlib
import json
import os
import threading
import time
from collections import defaultdict
from typing import Any

from .. import store as S
from .elastic import REV, Elastic, EsError

MODELS = ("entities", "facts", "documents", "schema", "oplog")
BUILD_REV = 1  # raise when the documents of a set change shape


class _Set(Elastic):
    """The indices of one point. If they were removed under a running request (evicted by another process),
    the first failing call rebuilds them and is repeated once."""

    def __init__(self, base: Elastic, prefix: str, rebuild: Any):
        self.http, self.prefix, self.dims, self._targets = base.http, prefix, base.dims, {}
        self._rebuild, self._busy = rebuild, False

    def req(self, method: str, path: str, body: Any = None, ok: tuple[int, ...] = (), **params: Any) -> Any:
        try:
            return super().req(method, path, body, ok, **params)
        except EsError as e:
            if self._busy or "index_not_found" not in str(e):
                raise
            self._rebuild(self)
            return super().req(method, path, body, ok, **params)


class AsOf:
    def __init__(self, search: Any):
        self.search, self.es = search, search.es
        self.enabled = os.environ.get("ONTOSVC_ASOF", "1") != "0"
        self.keep = max(1, int(os.environ.get("ONTOSVC_ASOF_KEEP", "6")))
        self.ttl = int(os.environ.get("ONTOSVC_ASOF_TTL_S", "3600"))
        self.wait_ms = int(os.environ.get("ONTOSVC_ASOF_WAIT_MS", "0"))
        self._lock, self._slot = threading.Lock(), threading.Lock()
        self._threads: dict[str, threading.Thread] = {}
        self._asked: dict[str, float] = {}
        self._checked: dict[str, float] = {}
        self._used: dict[str, float] = {}
        self.builds: list[dict[str, Any]] = []  # the last few builds, for /search/status
        self.built = 0

    def _root(self) -> str:
        return f"{self.es.prefix}-asof-"

    def client(self) -> Elastic | None:
        """The read models of the point the current request looks at, or None when the request is not answered from
        them: no view, switched off, the version index cannot answer yet, or the set is still being built. A point seen
        for the first time starts its build in the background; until it is done (the caller waits `ONTOSVC_ASOF_WAIT_MS`
        for it, 0 by default) its reads are answered in process from the same Elasticsearch version log."""
        p, m, h = S.current_view(), S.view_memo(), S.view_history()
        if not self.enabled or p is None or m is None or h is None:
            return None
        if "asof" in m:
            return m["asof"]
        if "stamp" not in m:
            m["stamp"] = h.stamp(p.tx_at)
        key = hashlib.sha1(json.dumps([p.valid_at, p.tx_at, m["stamp"], BUILD_REV, REV, self.es.dims]).encode()).hexdigest()[:12]
        sub = _Set(self.es, self._root() + key, lambda s: self._build(s, key, p))
        self._asked[key] = time.time()
        if not self._ready(sub, key):
            with self._lock:
                th = self._threads.get(key)
                if th is None or not th.is_alive():
                    ctx = contextvars.copy_context()  # the build reads through the caller's view of the past
                    th = self._threads[key] = threading.Thread(target=ctx.run, args=(self._background, sub, key, p), daemon=True, name=f"asof-{key}")
                    th.start()
            th.join(self.wait_ms / 1000 if self.wait_ms > 0 else 0)
            if th.is_alive() or not self._ready(sub, key):
                return None
        self._used[key] = time.time()
        m["asof"] = sub
        return sub

    def _ready(self, sub: _Set, key: str) -> bool:
        if time.time() - self._checked.get(key, 0) < 30:
            return True
        if sub.serving("oplog") is None:  # the aliases are added together at the end of a build: one says all
            return False
        self._checked[key] = time.time()
        return True

    def _background(self, sub: _Set, key: str, p: Any) -> None:
        """One build at a time. A point nobody has asked for since it queued (a slider dragged past it) is skipped."""
        queued = time.time()
        with self._slot:
            try:
                if time.time() - queued > 2 and time.time() - self._asked.get(key, 0) > 10:
                    return
                if not self._ready(sub, key):
                    self._build(sub, key, p)
            except Exception as e:  # the reads keep being answered in process; the next one tries again
                self.builds = [*self.builds[-9:], {"key": key, "valid_at": p.valid_at, "tx_at": p.tx_at, "error": str(e)[:300], "at": S.now()}]

    def wait(self, seconds: float = 60.0) -> None:
        """Block until the builds under way are done (tests, benchmarks)."""
        for th in list(self._threads.values()):
            th.join(seconds)

    def _build(self, sub: _Set, key: str, p: Any) -> None:
        t0, P = time.time(), self.search.projector
        plain = copy.copy(P)
        plain.embedder = None  # only the entity page's duplicate lookup uses vectors; the other models are built without
        sub._busy = True
        try:
            self._drop([n for n in self._sets().get(key, {})])  # what an interrupted build left behind
            names, counts = {}, {}
            for kind in MODELS:
                names[kind], counts[kind] = sub.create(kind, refresh_interval="-1"), 0
                build = getattr(P if kind == "entities" else plain, kind)
                for page in P.pages(kind):
                    docs = build(page)  # under the caller's view: the rows are those of the point
                    sub.bulk(kind, docs, only=names[kind])
                    counts[kind] += len(docs)
            sub.req("POST", f"/{','.join(names.values())}/_refresh")
            sub.req("POST", "/_aliases", {"actions": [{"add": {"index": n, "alias": sub.alias(k)}} for k, n in names.items()]})
        finally:
            sub._busy = False
        self._used[key] = self._checked[key] = time.time()
        self.built += 1
        self.builds = [*self.builds[-9:], {"key": key, "valid_at": p.valid_at, "tx_at": p.tx_at, "documents": counts,
                                           "took_ms": round((time.time() - t0) * 1000), "at": S.now()}]
        self.evict(key)

    # ---- housekeeping ----------------------------------------------------------------------------------------
    def _sets(self) -> dict[str, dict[str, float]]:
        """key -> {index name: created (epoch seconds)} for every set in the cluster."""
        r = self.es.req("GET", f"/{self._root()}*/_settings/index.creation_date", ok=(404,), expand_wildcards="open")
        out: dict[str, dict[str, float]] = defaultdict(dict)
        for name, v in (r.items() if isinstance(r, dict) and "error" not in r else []):
            out[name[len(self._root()):].split("-")[0]][name] = int(v["settings"]["index"]["creation_date"]) / 1000
        return out

    def _drop(self, names: list[str]) -> None:
        for i in range(0, len(names), 20):
            self.es.req("DELETE", "/" + ",".join(names[i:i + 20]), ok=(404,))

    def evict(self, keep_key: str = "") -> int:
        """Remove sets unused for longer than the time limit, then the least recently used beyond the count limit."""
        now, sets = time.time(), self._sets()
        used = {k: max(self._used.get(k, 0), max(v.values())) for k, v in sets.items()}
        order = sorted((k for k in sets if k != keep_key), key=lambda k: used[k], reverse=True)
        room = self.keep - (1 if keep_key in sets else 0)
        gone = [k for i, k in enumerate(order) if i >= room or now - used[k] > self.ttl]
        self._drop([n for k in gone for n in sets[k]])
        for k in gone:
            self._checked.pop(k, None)
            self._used.pop(k, None)
        return len(gone)

    def drop_all(self) -> int:
        """Forget every past point (after a purge of source text: no copy of it may outlive the purge)."""
        sets = self._sets()
        self._drop([n for v in sets.values() for n in v])
        self._checked.clear()
        self._used.clear()
        return len(sets)

    def status(self) -> dict[str, Any]:
        sets = self._sets()
        return {"enabled": self.enabled, "keep": self.keep, "ttl_s": self.ttl, "sets": len(sets), "indices": sum(len(v) for v in sets.values()),
                "built": self.built, "recent_builds": self.builds}
