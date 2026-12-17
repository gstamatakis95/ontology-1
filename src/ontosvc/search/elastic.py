"""Elasticsearch client: index layout, mappings, bulk writes with external versions, alias-swapped rebuilds.

Plain HTTP through httpx, so there is no client-version coupling to the cluster. Each read model is an alias
(`<prefix>-facts`) over one physical index (`<prefix>-facts-<stamp>`). A rebuild fills a new physical index and
moves the alias; while it runs, the change stream writes to every physical index of the model, so the new one
misses nothing. Every write carries an external version taken before the source rows were read: a document
built from an older read can never overwrite one built from a newer read, whatever order they arrive in.
"""
from __future__ import annotations

import json
import time
from typing import Any, Iterable

import httpx

T = {"type": "text"}
K = {"type": "keyword"}
D = {"type": "date", "format": "strict_date_optional_time", "ignore_malformed": True}
R = {"type": "date_range", "format": "strict_date_optional_time"}
B = {"type": "boolean"}
OFF = {"type": "object", "enabled": False}  # stored and returned, not indexed: the row exactly as a screen wants it
NAME = {"type": "text", "analyzer": "folded", "fields": {"sort": {"type": "keyword", "normalizer": "lower", "ignore_above": 512},
                                                          "wc": {"type": "wildcard"}, "prefix": {"type": "search_as_you_type"}}}
TIME = {"valid_from": D, "valid_to": D, "tx_from": D, "tx_to": D, "valid": R, "tx": R, "current": B, "created_at": D}

SETTINGS = {"analysis": {"analyzer": {"folded": {"tokenizer": "standard", "filter": ["lowercase", "asciifolding"]},
                                      "prose": {"tokenizer": "standard", "filter": ["lowercase", "asciifolding", "porter_stem"]}},
                         "normalizer": {"lower": {"type": "custom", "filter": ["lowercase", "asciifolding"]}}}}
PROSE = {"type": "text", "analyzer": "prose"}


def vec(dims: int) -> dict[str, Any]:
    return {"type": "dense_vector", "dims": dims, "index": True, "similarity": "cosine"}


def mappings(dims: int) -> dict[str, dict[str, Any]]:
    return {
        "facts": {**TIME, "id": K, "subject_id": K, "object_id": K, "ends": K, "subject_name": NAME, "object_name": NAME,
                  "subject_class": K, "object_class": K, "subject_class_path": K, "object_class_path": K, "classes": K,
                  "property_id": K, "property_label": NAME, "text": PROSE, "value_norm": {**T, "analyzer": "folded", "fields": {"wc": {"type": "wildcard"}}},
                  "quotes": PROSE, "doc_ids": K, "proof_count": {"type": "integer"}, "has_source": B, "stance": K, "confidence": {"type": "double"},
                  "state": K, "live": B, "review": K, "flagged": B, "flagged_open": B, "origin": K, "locked": B, "link": B, "edge_key": K,
                  "run_id": K, "vector": vec(dims), "view": OFF},
        "entities": {**TIME, "id": K, "name": NAME, "aliases": NAME, "norm": K, "class_id": K, "class_path": K,
                     "class_label": {"type": "keyword", "normalizer": "lower"}, "status": K, "merged_into": K,
                     "review": K, "locked": B, "origin": K, "facts": {"type": "integer"}, "documents": {"type": "integer"},
                     "degree": {"type": "integer"}, "summary": PROSE, "proof_count": {"type": "integer"}, "vector": vec(dims), "view": OFF},
        "documents": {**TIME, "id": K, "title": NAME, "body": {**PROSE, "index_options": "offsets"}, "source_type": K, "source_ref": K,
                      "revision": {"type": "integer"}, "status": K, "date": K, "facts": {"type": "integer"}, "entities": {"type": "integer"},
                      "length": {"type": "integer"}, "view": OFF},
        "chunks": {**TIME, "id": K, "doc_id": K, "idx": {"type": "integer"}, "start": {"type": "integer"}, "end": {"type": "integer"},
                   "text": PROSE, "title": NAME, "source_type": K, "status": K, "vector": vec(dims)},
        "schema": {**TIME, "id": K, "kind": K, "label": NAME, "aliases": NAME, "definition": PROSE, "hint": {"type": "text", "index": False},
                   "active": B, "locked": B, "origin": K, "review": K, "parent": K, "class_path": K, "domain": K, "range": K, "prop_kind": K,
                   "cardinality": K, "vector": vec(dims)},
        "oplog": {**TIME, "id": K, "seq": {"type": "long"}, "layer": K, "changeset_id": K, "op": OFF, "op_kind": K, "op_id": K, "targets": K,
                  "author": K, "author_kind": K, "version": K, "row": OFF},
        # one document per belief: what the system held true, for which period, and from when until when it held it
        "versions": {**TIME, "id": K, "vid": K, "kind": K, "key": K, "logical_id": K, "text": PROSE, "data": {"type": "flattened"},
                     "subject_id": K, "object_id": K, "property_id": K, "class_id": K, "state": K, "name": NAME,
                     "value_norm": {**T, "analyzer": "folded"}, "target_id": K, "doc_id": K, "confidence": {"type": "double"},
                     "author": K, "author_kind": K, "reason": K, "prev_vid": K, "lsn": {"type": "long"}, "closed_lsn": {"type": "long"},
                     "row": OFF, "raw": OFF},
        # source text by content hash, fetched by id only: a version of a document names its text by hash
        "blobs": {"id": K, "text": {"type": "text", "index": False}},
    }


#: revision of a read model's document shape. An index built with an older one is rebuilt by `Search.ensure()`.
REV = {"versions": 2, "oplog": 2}


class EsError(RuntimeError):
    pass


class Elastic:
    def __init__(self, url: str, prefix: str = "onto", dims: int = 256, api_key: str | None = None, user: str | None = None,
                 password: str | None = None, timeout: float = 30.0, verify: Any = True):
        headers = {"Authorization": f"ApiKey {api_key}"} if api_key else {}
        auth = (user, password) if user and not api_key else None
        self.http = httpx.Client(base_url=url.rstrip("/"), headers=headers, auth=auth, timeout=timeout, verify=verify, trust_env=False)
        self.prefix, self.dims = prefix, dims
        self._targets: dict[str, tuple[float, list[str]]] = {}

    # ---- transport -----------------------------------------------------------------------------------
    def req(self, method: str, path: str, body: Any = None, ok: tuple[int, ...] = (), **params: Any) -> Any:
        kw: dict[str, Any] = {"params": {k: v for k, v in params.items() if v is not None}}
        if isinstance(body, (bytes, str)):
            kw.update(content=body, headers={"Content-Type": "application/x-ndjson"})
        elif body is not None:
            kw["json"] = body
        r = self.http.request(method, path, **kw)
        if r.status_code >= 400 and r.status_code not in ok:
            raise EsError(f"{method} {path}: {r.status_code} {r.text[:600]}")
        return r.json() if r.content else {}

    def ping(self) -> dict[str, Any]:
        return self.req("GET", "/")

    def alias(self, kind: str) -> str:
        return f"{self.prefix}-{kind}"

    # ---- indices -------------------------------------------------------------------------------------
    def physical(self, kind: str) -> list[str]:
        r = self.req("GET", f"/{self.alias(kind)}-*", ok=(404,), expand_wildcards="open", ignore_unavailable="true")
        return sorted(k for k in r if not k.startswith(".")) if isinstance(r, dict) and "error" not in r else []

    def serving(self, kind: str) -> str | None:
        r = self.req("GET", f"/_alias/{self.alias(kind)}", ok=(404,))
        return next(iter(r), None) if "error" not in r else None

    def rev(self, kind: str) -> int:
        """Document-shape revision the serving index of `kind` was built with (0 when there is none)."""
        name = self.serving(kind)
        if name is None:
            return 0
        m = self.req("GET", f"/{name}/_mapping", ok=(404,))
        return int((((m.get(name) or {}).get("mappings") or {}).get("_meta") or {}).get("rev") or 1)

    def scoped(self, prefix: str) -> "Elastic":
        """The same cluster under another index prefix (the read models of one past point live under their own)."""
        other = object.__new__(type(self))
        other.http, other.prefix, other.dims, other._targets = self.http, prefix, self.dims, {}
        return other

    def create(self, kind: str, **settings: Any) -> str:
        name = f"{self.alias(kind)}-{time.strftime('%Y%m%d%H%M%S')}-{int(time.time() * 1000) % 1000:03d}"
        body = {"settings": {**SETTINGS, "number_of_shards": 1, "number_of_replicas": 0, **settings},
                "mappings": {"dynamic": False, "properties": mappings(self.dims)[kind], "_meta": {"dims": self.dims, "rev": REV.get(kind, 1)}}}
        self.req("PUT", f"/{name}", body)
        self._targets.pop(kind, None)
        return name

    def swap(self, kind: str, new: str, drop_old: bool = True) -> None:
        old = [i for i in self.physical(kind) if i != new]
        actions: list[dict[str, Any]] = [{"remove": {"index": i, "alias": self.alias(kind)}} for i in old if self.serving(kind) == i]
        actions.append({"add": {"index": new, "alias": self.alias(kind)}})
        self.req("POST", "/_aliases", {"actions": actions})
        if drop_old:
            for i in old:
                self.req("DELETE", f"/{i}", ok=(404,))
        self._targets.pop(kind, None)

    def ensure(self, kinds: Iterable[str]) -> list[str]:
        """Create any read model that does not exist yet. Returns the kinds to fill: the ones just created (empty), and
        the ones whose index was built with an older document shape."""
        made = []
        for kind in kinds:
            if self.serving(kind) is None:
                self.swap(kind, self.create(kind), drop_old=False)
                made.append(kind)
            elif self.rev(kind) < REV.get(kind, 1):
                made.append(kind)
        if "error" in self.req("GET", f"/{self.prefix}-meta", ok=(404,)):
            self.req("PUT", f"/{self.prefix}-meta", {"settings": {"number_of_shards": 1, "number_of_replicas": 0},
                                                      "mappings": {"dynamic": False, "properties": {"seq": {"type": "long"}}}}, ok=(400,))
        return made

    def drop_all(self) -> None:
        """Remove every index under this prefix (tests, or before a clean rebuild)."""
        r = self.req("GET", f"/{self.prefix}-*", ok=(404,), expand_wildcards="open")
        for name in (r if isinstance(r, dict) and "error" not in r else {}):
            self.req("DELETE", f"/{name}", ok=(404,))
        self._targets.clear()

    def targets(self, kind: str) -> list[str]:
        """Every physical index a write must reach: the serving one and any being rebuilt."""
        hit = self._targets.get(kind)
        if hit and time.time() - hit[0] < 3:
            return hit[1]
        got = self.physical(kind)
        self._targets[kind] = (time.time(), got)
        return got

    def refresh(self, kinds: Iterable[str]) -> None:
        names = ",".join(f"{self.alias(k)}-*" for k in kinds)
        if names:
            self.req("POST", f"/{names}/_refresh", ok=(404,), ignore_unavailable="true")

    # ---- writes --------------------------------------------------------------------------------------
    def bulk(self, kind: str, docs: list[dict[str, Any]], deletes: Iterable[str] = (), version: int | None = None,
             only: str | None = None) -> dict[str, int]:
        """Index and delete in every target index. Stale writes (a newer version is already there) are counted, not errors."""
        lines: list[str] = []
        ver = {"version": version, "version_type": "external_gte"} if version is not None else {}
        for idx in ([only] if only else self.targets(kind)):
            for d in docs:
                lines += [json.dumps({"index": {"_index": idx, "_id": d["id"], **ver}}), json.dumps(d, default=str)]
            for i in deletes:
                lines.append(json.dumps({"delete": {"_index": idx, "_id": i, **ver}}))
        stats = {"indexed": 0, "deleted": 0, "stale": 0}
        for i in range(0, len(lines), 2000):
            r = self.req("POST", "/_bulk", "\n".join(lines[i:i + 2000]) + "\n")
            for item in r.get("items", []):
                (op, res), = item.items()
                if res.get("status") == 409:
                    stats["stale"] += 1
                elif res.get("status", 200) >= 400 and not (op == "delete" and res.get("status") == 404):
                    raise EsError(f"bulk {op} {res.get('_id')}: {json.dumps(res.get('error'))[:500]}")
                else:
                    stats["indexed" if op == "index" else "deleted"] += 1
        return stats

    def delete_by(self, kind: str, query: dict[str, Any]) -> int:
        r = self.req("POST", f"/{self.alias(kind)}-*/_delete_by_query", {"query": query}, ok=(404,), conflicts="proceed", refresh="true")
        return int(r.get("deleted", 0))

    # ---- reads ---------------------------------------------------------------------------------------
    def search(self, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.req("POST", f"/{self.alias(kind)}/_search", body)

    def msearch(self, searches: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
        lines = []
        for kind, body in searches:
            lines += [json.dumps({"index": self.alias(kind)}), json.dumps(body)]
        rs = self.req("POST", "/_msearch", "\n".join(lines) + "\n")["responses"]
        for r in rs:
            if "error" in r:
                raise EsError(json.dumps(r["error"])[:600])
        return rs

    def mget(self, kind: str, ids: list[str], source: Any = True) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for i in range(0, len(ids), 1000):
            r = self.search(kind, {"size": 1000, "query": {"ids": {"values": ids[i:i + 1000]}}, "_source": source})
            out.update({h["_id"]: h["_source"] for h in r["hits"]["hits"]})
        return out

    def scan(self, kind: str, body: dict[str, Any], page: int = 2000) -> Iterable[dict[str, Any]]:
        """Every hit of a query, in the order of its `sort` (default: index order), read from one point-in-time view so a
        concurrent write neither repeats nor drops a row."""
        pit = self.req("POST", f"/{self.alias(kind)}/_pit", ok=(404,), keep_alive="1m").get("id")
        if not pit:
            return
        sort = [*(body.get("sort") or []), {"_shard_doc": "asc"}]
        after = None
        try:
            while True:
                r = self.req("POST", "/_search", {**body, "size": page, "sort": sort, "pit": {"id": pit, "keep_alive": "1m"}, "track_total_hits": False,
                                                  **({"search_after": after} if after else {})})
                hits = r["hits"]["hits"]
                yield from hits
                if len(hits) < page:
                    return
                after, pit = hits[-1]["sort"], r.get("pit_id", pit)
        finally:
            self.req("DELETE", "/_pit", {"id": pit}, ok=(404,))

    def count(self, kind: str, query: dict[str, Any] | None = None) -> int:
        return int(self.req("POST", f"/{self.alias(kind)}/_count", {"query": query or {"match_all": {}}}, ok=(404,)).get("count", 0))

    # ---- sync checkpoint -------------------------------------------------------------------------------
    def checkpoint(self) -> dict[str, Any]:
        r = self.req("GET", f"/{self.prefix}-meta/_source/checkpoint", ok=(404,))
        return r if "error" not in r and r else {"seq": 0}

    def set_checkpoint(self, **vals: Any) -> None:
        """Merge into the checkpoint document (one writer per stream; the read-modify-write is not contended)."""
        self.req("PUT", f"/{self.prefix}-meta/_doc/checkpoint", {**{k: v for k, v in self.checkpoint().items() if k != "seq" or "seq" not in vals}, **vals})
