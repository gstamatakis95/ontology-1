"""The workbench reads, answered by Elasticsearch.

Each method returns exactly what the matching method in explore.py, graphview.py or team.py returns, so the
screens do not know which engine answered. Matching, sorting, counting and faceting happen in Elasticsearch;
the rows come back from the stored `view` of each document, so a list costs no database query at all. Labels of
classes and properties are filled in from the ontology at read time (it is small and cached), so a rename shows
at once even before the affected documents are rebuilt.
"""
from __future__ import annotations

import difflib
from collections import Counter, defaultdict
from typing import Any

from .. import store as S
from ..extraction import name_key
from .core import Search, When

MAX_WINDOW = 10000
ORDER = {"REJECTED": 0, "UNREVIEWED": 1, "REVIEWED": 2, "ACCEPTED": 3}


def _csv(v: str) -> list[str]:
    return [x for x in (v or "").split(",") if x]


def _wild(field: str, q: str) -> dict[str, Any]:
    esc = "".join("\\" + ch if ch in "*?\\" else ch for ch in q)
    return {"wildcard": {field: {"value": f"*{esc}*", "case_insensitive": True}}}


def _buckets(agg: dict[str, Any]) -> dict[str, int]:
    return {b["key"]: b["doc_count"] for b in agg.get("buckets", [])}


def time_travelling() -> bool:
    """True when the current request looks at a past (or future) point on either axis (store.view of the bitemporal
    write model). Those reads are not answered from the live indices but from the read models of that point (asof.py)."""
    return S.current_view() is not None


def for_request(svc: Any) -> "Views | None":
    """The views that answer the current request: the live read models, those of the point it looks at, or None when
    Elasticsearch does not serve it (not configured, or a past point the version index cannot answer yet)."""
    search = getattr(svc, "search", None)
    if search is None or not search.enabled:
        return None
    if not time_travelling():
        return Views(svc)
    es = search.asof.client()
    return Views(svc, es) if es is not None else None


class Views:
    def __init__(self, svc: Any, es: Any = None):
        """`es` is the set of read models to answer from: the live one by default, or that of a past point (asof.py)."""
        self.svc = svc
        self.st = svc.store
        self.search: Search = svc.search
        self.es = es or self.search.es

    # ---- helpers -------------------------------------------------------------------------------------
    @staticmethod
    def when() -> When:
        """No time filter: the indices this instance reads already are those of the moment asked for (`for_request`)."""
        return When()

    def _hits(self, kind: str, body: dict[str, Any], offset: int, limit: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """One page, or, past Elasticsearch's result window, a search_after walk (exports ask for everything)."""
        self.search.fresh()
        body = {**body, "track_total_hits": True}
        if offset + limit <= MAX_WINDOW:
            r = self.es.search(kind, {**body, "from": offset, "size": limit})
            return r["hits"]["hits"], r
        first, hits, after = None, [], None
        while len(hits) < offset + limit:
            r = self.es.search(kind, {**body, "size": 5000, **({"search_after": after} if after else {})})
            first = first or r
            page = r["hits"]["hits"]
            if not page:
                break
            hits += page
            after = page[-1]["sort"]
        return hits[offset:offset + limit], first or {"hits": {"total": {"value": 0}}, "aggregations": {}}

    def _fact_view(self, src: dict[str, Any], o: Any) -> dict[str, Any]:
        v = src["view"]
        p = o.properties.get(v["property"]["id"])
        if p is not None:
            v["property"].update(label=p.label, kind=p.kind, range=p.range, cardinality=p.cardinality)
        for side in ("subject", "object"):
            e = v.get(side)
            if e and e["class_id"] in o.classes:
                e["class"] = o.classes[e["class_id"]].label
        return v

    # ---- entities ------------------------------------------------------------------------------------
    def entities(self, q: str = "", class_id: str = "", review: str = "", sort: str = "name", offset: int = 0, limit: int = 50) -> dict[str, Any]:
        o = self.st.ontology()
        ql = q.strip()
        flt: list[dict[str, Any]] = [{"bool": {"must_not": {"term": {"status": "merged"}}}}, *self.when().filters()]
        if ql:
            flt.append({"bool": {"should": [_wild("name.wc", ql), _wild("aliases.wc", ql),
                                            {"multi_match": {"query": ql, "fields": ["name.prefix", "aliases.prefix"], "type": "bool_prefix", "operator": "and"}}],
                                 "minimum_should_match": 1}})
        want = sorted({r for r in review.upper().split(",") if r})
        f_class = {"term": {"class_path": class_id}} if class_id else {"match_all": {}}
        f_review = {"terms": {"review": want}} if want else {"match_all": {}}
        order = {"name": [{"name.sort": "asc"}], "facts": [{"facts": "desc"}, {"name.sort": "asc"}], "class": [{"class_label": {"order": "asc", "missing": "_first"}}, {"name.sort": "asc"}],
                 "documents": [{"documents": "desc"}, {"name.sort": "asc"}], "recent": [{"created_at": "desc"}]}.get(sort, [{"name.sort": "asc"}])
        hits, r = self._hits("entities", {
            "query": {"bool": {"filter": flt}}, "post_filter": {"bool": {"filter": [f_class, f_review]}}, "sort": [*order, {"id": "asc"}],
            "_source": ["view"],
            "aggs": {"review": {"filter": f_class, "aggs": {"t": {"terms": {"field": "review", "size": 10}}}},
                     "class": {"filter": f_review, "aggs": {"t": {"terms": {"field": "class_id", "size": 500}}}}}}, offset, limit)
        rows = []
        for h in hits:
            v = h["_source"]["view"]
            c = o.classes.get(v["class_id"])
            rows.append({**{k: x for k, x in v.items() if k not in ("docs", "reviewed_by", "reviewed_at")}, "class": c.label if c else None})
        a = r.get("aggregations", {})
        return {"total": r["hits"]["total"]["value"], "items": rows,
                "facets": {"review": _buckets(a.get("review", {}).get("t", {})),
                           "class": [{"id": k, "label": o.classes[k].label if k in o.classes else k, "n": n}
                                     for k, n in _buckets(a.get("class", {}).get("t", {})).items()]}}

    def _entity_doc(self, eid: str) -> dict[str, Any] | None:
        seen: set[str] = set()
        while eid and eid not in seen:
            seen.add(eid)
            d = self.es.mget("entities", [eid], {"excludes": ["vector"]}).get(eid)
            if d is None or d["status"] != "merged" or not d.get("merged_into"):
                return d
            eid = d["merged_into"]
        return None

    def duplicates(self, d: dict[str, Any], o: Any, limit: int = 6) -> list[dict[str, Any]]:
        """Entities that may be the same thing: candidates by fuzzy name and by vector, then the same string test as before."""
        names = [d["name"], *(d.get("aliases") or [])]
        base = [{"term": {"status": "active"}}, {"bool": {"must_not": {"ids": {"values": [d["id"]]}}}}]
        fuzzy = {"bool": {"filter": base, "should": [{"multi_match": {"query": n, "fields": ["name", "aliases"], "fuzziness": "AUTO"}} for n in names[:8]],
                          "minimum_should_match": 1}}
        src = ["id", "name", "aliases", "class_id"]
        jobs = [("entities", {"size": 25, "_source": src, "query": fuzzy})]
        vec = self.es.mget("entities", [d["id"]], ["vector"]).get(d["id"], {}).get("vector")
        if vec:
            jobs.append(("entities", {"size": 25, "_source": src, "knn": {"field": "vector", "query_vector": vec, "k": 25, "num_candidates": 200,
                                                                         "filter": {"bool": {"filter": base}}}}))
        cands = {h["_id"]: h["_source"] for r in self.es.msearch(jobs) for h in r["hits"]["hits"]}
        no_dup = {frozenset((r["payload"]["a"], r["payload"]["b"])) for r in self.st.active_rules("cannot_link")}
        out = []
        for other in cands.values():
            if frozenset((name_key(d["name"]), other["id"])) in no_dup or frozenset((name_key(other["name"]), d["id"])) in no_dup:
                continue
            score = max(difflib.SequenceMatcher(None, x.lower(), y.lower()).ratio() for x in names for y in [other["name"], *(other.get("aliases") or [])])
            related = o.is_a(other["class_id"], d["class_id"]) or o.is_a(d["class_id"], other["class_id"])
            if score >= (0.72 if related else 0.9):
                c = o.classes.get(other["class_id"])
                out.append({"id": other["id"], "name": other["name"], "class": c.label if c else other["class_id"], "score": round(score, 2)})
        return sorted(out, key=lambda x: -x["score"])[:limit]

    def entity(self, eid: str) -> dict[str, Any]:
        from ..explore import LIVE_FACT_STATES, describe_op

        self.search.fresh()
        d = self._entity_doc(eid)
        if d is None:
            raise KeyError(eid)
        o = self.st.ontology()
        r = self.es.search("facts", {"size": 2000, "query": {"term": {"ends": d["id"]}}, "_source": ["view"]})
        facts = [self._fact_view(h["_source"], o) for h in r["hits"]["hits"]]
        facts.sort(key=lambda f: (f["state"] not in LIVE_FACT_STATES, f["property"]["label"], f["valid_from"] or ""))
        fact_ids = [f["id"] for f in facts]
        should: list[dict[str, Any]] = [{"term": {"targets": d["id"]}}]
        if fact_ids:
            should.append({"bool": {"filter": [{"term": {"author_kind": "human"}}, {"terms": {"op_id": fact_ids[:5000]}}]}})
        log = self.es.search("oplog", {"size": 40, "sort": [{"seq": "desc"}], "_source": True,
                                       "query": {"bool": {"filter": [{"term": {"layer": "abox"}}], "should": should, "minimum_should_match": 1}}})
        ops = [h["_source"] for h in log["hits"]["hits"]]
        refs = {v for x in ops for k in ("id", "target", "source", "from", "to") if isinstance(v := x["op"].get(k), str) and v.startswith("ent_")}
        names = {i: s["name"] for i, s in self.es.mget("entities", sorted(refs), ["name"]).items()}

        def lab(x: Any) -> str:
            if not isinstance(x, str):
                return str(x)
            el = o.get(x)
            return el.label if el is not None else names.get(x, x)

        merged = self.es.search("entities", {"size": 100, "query": {"term": {"merged_into": d["id"]}}, "_source": ["id", "name"]})
        c = o.classes.get(d["class_id"])
        v = d["view"]
        return {"id": d["id"], "name": d["name"], "aliases": d.get("aliases") or [], "class_id": d["class_id"], "class": c.label if c else None,
                "class_path": [{"id": a, "label": lab(a)} for a in [*reversed(o.ancestors(d["class_id"])), d["class_id"]]] if c else [],
                "status": d["status"], "review": d["review"], "reviewed_by": v.get("reviewed_by"), "reviewed_at": v.get("reviewed_at"),
                "locked": d["locked"], "origin": d["origin"], "created_at": v["created_at"], "facts": facts,
                "documents": v.get("docs") or [], "possible_duplicates": self.duplicates(d, o),
                "history": [{"seq": x["seq"], "text": describe_op(x["op"], lab), "author": x["author"], "author_kind": x["author_kind"],
                             "at": x["created_at"]} for x in ops],
                "merged_from": [h["_source"] for h in merged["hits"]["hits"]], "summary": d.get("summary")}

    # ---- facts ---------------------------------------------------------------------------------------
    def facts(self, q: str = "", review: str = "", state: str = "live", property_id: str = "", class_id: str = "", entity_id: str = "",
              doc_id: str = "", flagged: bool | None = None, min_conf: float | None = None, max_conf: float | None = None,
              sort: str = "recent", offset: int = 0, limit: int = 50) -> dict[str, Any]:
        o = self.st.ontology()
        want = sorted({r for r in review.upper().split(",") if r})
        flt: list[dict[str, Any]] = [*self.when().filters()]
        if property_id:
            flt.append({"term": {"property_id": property_id}})
        if entity_id:
            flt.append({"term": {"ends": entity_id}})
        if doc_id:
            flt.append({"term": {"doc_ids": doc_id}})
        if not ("REJECTED" in want and state == "live") and state != "all":
            flt.append({"term": {"live": True}} if state == "live" else {"term": {"state": state}})
        if class_id:
            flt.append({"term": {"classes": class_id}})
        if flagged is not None:
            flt.append({"term": {"flagged": flagged}})
        missing = {"bool": {"must_not": {"exists": {"field": "confidence"}}}}  # a fact with no confidence counts as 0
        if min_conf is not None:
            flt.append({"bool": {"should": [{"range": {"confidence": {"gte": min_conf}}}, *([missing] if min_conf <= 0 else [])], "minimum_should_match": 1}})
        if max_conf is not None:
            flt.append({"bool": {"should": [{"range": {"confidence": {"lte": max_conf}}}, *([missing] if max_conf >= 0 else [])], "minimum_should_match": 1}})
        ql = q.strip()
        if ql:
            flt.append({"bool": {"should": [_wild("subject_name.wc", ql), _wild("object_name.wc", ql), _wild("property_label.wc", ql), _wild("value_norm.wc", ql),
                                            {"match": {"text": {"query": ql, "operator": "and"}}},
                                            {"match_phrase_prefix": {"text": {"query": ql}}}], "minimum_should_match": 1}})
        f_review = {"terms": {"review": want}} if want else {"match_all": {}}
        order = {"recent": [{"created_at": "desc"}], "confidence": [{"confidence": {"order": "asc", "missing": "_first"}}],
                 "-confidence": [{"confidence": {"order": "desc", "missing": "_last"}}], "subject": [{"subject_name.sort": {"order": "asc", "missing": "_first"}}],
                 "property": [{"property_label.sort": "asc"}]}.get(sort, [{"created_at": "desc"}])
        hits, r = self._hits("facts", {
            "query": {"bool": {"filter": flt}}, "post_filter": f_review, "sort": [*order, {"id": "asc"}], "_source": ["view"],
            "aggs": {"review": {"terms": {"field": "review", "size": 10}},
                     "property": {"filter": f_review, "aggs": {"t": {"terms": {"field": "property_id", "size": 500}}}}}}, offset, limit)
        items = []
        for h in hits:
            v = self._fact_view(h["_source"], o)
            v["evidence_count"] = v.get("evidence_count", len(v.get("evidence") or []))
            items.append(v)
        a = r.get("aggregations", {})
        return {"total": r["hits"]["total"]["value"], "items": items,
                "facets": {"review": _buckets(a.get("review", {})),
                           "property": [{"id": k, "label": o.properties[k].label if k in o.properties else k, "n": n}
                                        for k, n in _buckets(a.get("property", {}).get("t", {})).items()]}}

    def facts_by_id(self, ids: list[str]) -> list[dict[str, Any]]:
        self.search.fresh()
        o = self.st.ontology()
        got = self.es.mget("facts", ids, ["view"])
        return [self._fact_view(got[i], o) for i in ids if i in got]

    # ---- documents -----------------------------------------------------------------------------------
    def documents(self, q: str = "", source_type: str = "", offset: int = 0, limit: int = 50) -> dict[str, Any]:
        flt: list[dict[str, Any]] = [{"bool": {"must_not": {"term": {"status": "superseded"}}}}, *self.when().filters()]
        if source_type:
            flt.append({"term": {"source_type": source_type}})
        ql = q.strip()
        body: dict[str, Any] = {"sort": [{"date": {"order": "desc", "missing": "_last"}}, {"title.sort": "desc"}, {"id": "asc"}], "_source": ["view"],
                                "aggs": {"source_type": {"terms": {"field": "source_type", "size": 50}}}}
        if ql:
            flt.append({"bool": {"should": [{"match_phrase_prefix": {"body": {"query": ql}}}, {"match": {"body": {"query": ql, "operator": "and"}}},
                                            _wild("title.wc", ql)], "minimum_should_match": 1}})
            body["highlight"] = {"fields": {"body": {"fragment_size": 180, "number_of_fragments": 1, "pre_tags": [""], "post_tags": [""]}}}
        body["query"] = {"bool": {"filter": flt}}
        if ql:  # highlighting needs the text query outside the filter context too
            body["highlight"]["highlight_query"] = flt[-1]
        hits, r = self._hits("documents", body, offset, limit)
        rows = []
        for h in hits:
            frag = (h.get("highlight", {}).get("body") or [None])[0]
            rows.append({**h["_source"]["view"], "snippet": frag.replace("\n", " ") if frag else None})
        return {"total": r["hits"]["total"]["value"], "items": rows, "facets": {"source_type": _buckets(r.get("aggregations", {}).get("source_type", {}))}}

    # ---- the search box --------------------------------------------------------------------------------
    def box(self, q: str, limit: int = 6) -> dict[str, Any]:
        ql = q.strip()
        if not ql:
            return {"classes": [], "properties": [], "entities": [], "facts": [], "documents": []}
        self.search.fresh()
        o = self.st.ontology()

        def named(extra: list[dict[str, Any]], field: str) -> dict[str, Any]:
            """Names that equal, start with or contain the typed text, in that order, then alphabetically."""
            def one(f: str) -> list[dict[str, Any]]:
                return [{"constant_score": {"filter": {"term": {f"{f}.sort": ql.lower()}}, "boost": 4}},
                        {"constant_score": {"filter": {"prefix": {f"{f}.sort": {"value": ql.lower()}}}, "boost": 2}},
                        {"constant_score": {"filter": _wild(f"{f}.wc", ql), "boost": 1}}]
            return {"size": limit, "_source": ["id", field, "hint", "class_id"], "sort": ["_score", {f"{field}.sort": "asc"}],
                    "query": {"bool": {"filter": extra, "must": {"dis_max": {"queries": [*one(field), *one("aliases")]}}}}}

        rs = self.es.msearch([("schema", named([{"term": {"active": True}}, {"term": {"kind": "class"}}], "label")),
                              ("schema", named([{"term": {"active": True}}, {"term": {"kind": "property"}}], "label")),
                              ("entities", named([{"term": {"status": "active"}}], "name"))])
        cls, prp, ent = ([h["_source"] for h in r["hits"]["hits"]] for r in rs)
        return {"classes": [{"id": c["id"], "label": c["label"], "hint": c.get("hint") or ""} for c in cls],
                "properties": [{"id": p["id"], "label": p["label"], "hint": p.get("hint") or ""} for p in prp],
                "entities": [{"id": e["id"], "label": e["name"], "hint": o.classes[e["class_id"]].label if e["class_id"] in o.classes else ""} for e in ent],
                "facts": self.facts(q=q, limit=limit, sort="-confidence")["items"],
                "documents": self.documents(q=q, limit=limit)["items"]}

    # ---- counts ----------------------------------------------------------------------------------------
    def counts(self) -> dict[str, Any]:
        """Per-class instance counts, per-property live fact counts, review tags and fact states, in one round trip."""
        self.search.fresh()
        rs = self.es.msearch([
            ("entities", {"size": 0, "track_total_hits": True, "query": {"term": {"status": "active"}},
                          "aggs": {"class": {"terms": {"field": "class_id", "size": 2000}}}}),
            ("entities", {"size": 0, "query": {"bool": {"must_not": {"term": {"status": "merged"}}}}, "aggs": {"review": {"terms": {"field": "review"}}}}),
            ("facts", {"size": 0, "aggs": {"state": {"terms": {"field": "state", "size": 20}},
                                           "live": {"filter": {"term": {"live": True}}, "aggs": {"property": {"terms": {"field": "property_id", "size": 5000}},
                                                                                              "review": {"terms": {"field": "review"}}}},
                                           "shown": {"filter": {"bool": {"should": [{"term": {"live": True}}, {"term": {"state": "rejected"}}]}},
                                                     "aggs": {"review": {"terms": {"field": "review"}}}},
                                           "kept": {"filter": {"bool": {"must_not": {"term": {"state": "retracted"}}}}, "aggs": {"review": {"terms": {"field": "review"}}}}}}),
            ("documents", {"size": 0, "track_total_hits": True, "query": {"match_all": {}}})])
        ea, er, fa, da = (r.get("aggregations", {}) for r in rs)
        return {"instances": _buckets(ea["class"]), "entities": rs[0]["hits"]["total"]["value"], "entity_review": _buckets(er["review"]),
                "fact_states": _buckets(fa["state"]), "facts_by_property": _buckets(fa["live"]["property"]),
                "fact_review_live": _buckets(fa["live"]["review"]), "fact_review_shown": _buckets(fa["shown"]["review"]),
                "fact_review_kept": _buckets(fa["kept"]["review"]), "documents": rs[3]["hits"]["total"]["value"]}

    # ---- instance graph --------------------------------------------------------------------------------
    def graph(self, focus: str = "", depth: int = 1, class_id: str = "", property_id: str = "", review: str = "", min_conf: float = 0.0,
              flagged: bool = False, hide: str = "", limit: int = 150) -> dict[str, Any]:
        """Neighbourhoods read from fact documents (each is an edge with both end ids). Degrees and totals are aggregations,
        so no request loads the graph; the answer is a bounded slice exactly as before."""
        self.search.fresh()
        o = self.st.ontology()
        limit = max(2, min(800, limit))
        depth = 2 if depth >= 2 else 1
        props, want, hidden = _csv(property_id), [r.upper() for r in _csv(review)], _csv(hide)
        classes = sorted({x for c in _csv(class_id) for x in (c, *o.descendants(c))}) if class_id else None
        focus_ids: list[str] = []
        for f in _csv(focus):
            d = self._entity_doc(f)
            if d is not None and d["id"] not in focus_ids:
                focus_ids.append(d["id"])
        flt: list[dict[str, Any]] = [{"term": {"live": True}}, {"term": {"link": True}}, *self.when().filters()]
        if want:
            flt.append({"terms": {"review": want}})
        if min_conf > 0:
            flt.append({"bool": {"should": [{"range": {"confidence": {"gte": min_conf}}}, {"bool": {"must_not": {"exists": {"field": "confidence"}}}}],
                                 "minimum_should_match": 1}})
        if flagged:
            flt.append({"term": {"flagged_open": True}})
        for side in ("subject", "object"):  # a node passes when it is focused, or not hidden and of a wanted class
            ok: list[dict[str, Any]] = []
            if hidden:
                ok.append({"bool": {"must_not": {"terms": {f"{side}_id": hidden}}}})
            if classes is not None:
                ok.append({"terms": {f"{side}_class": classes}})
            if ok:
                flt.append({"bool": {"should": [{"terms": {f"{side}_id": focus_ids}}, {"bool": {"filter": ok}}], "minimum_should_match": 1}})
        f_prop = {"terms": {"property_id": props}} if props else {"match_all": {}}
        deg = {"deg": {"cardinality": {"field": "ends", "precision_threshold": 3000}}}

        def top(extra: list[dict[str, Any]], size: int, include: list[str] | None = None) -> tuple[dict[str, int], dict[str, Any]]:
            terms: dict[str, Any] = {"field": "ends", "size": max(1, size), "order": [{"deg": "desc"}, {"_key": "asc"}]}
            if include is not None:
                terms["include"] = include
            r = self.es.search("facts", {"size": 0, "track_total_hits": True, "query": {"bool": {"filter": [*flt, *extra]}}, "aggs": {
                "prop": {"terms": {"field": "property_id", "size": 500}},
                "p": {"filter": f_prop, "aggs": {"nodes": {"cardinality": {"field": "ends", "precision_threshold": 40000}},
                                                 "edges": {"cardinality": {"field": "edge_key", "precision_threshold": 40000}},
                                                 "top": {"terms": terms, "aggs": deg}}}}})
            a = r["aggregations"]
            return {b["key"]: max(0, b["deg"]["value"] - 1) for b in a["p"]["top"]["buckets"]}, a

        degree, a = top([], 1)
        total = {"nodes": a["p"]["nodes"]["value"], "edges": a["p"]["edges"]["value"], "facts": a["p"]["doc_count"]}
        by_prop_all = _buckets(a["prop"])
        # A graph of a few thousand nodes is ranked exactly (degree, then name). Beyond that the top slice comes from the
        # aggregation alone, and ties at the cut are broken by id.
        small = total["nodes"] <= 3000
        degree, _ = top([], 3000 if small else limit * 2)
        names: dict[str, dict[str, Any]] = {}

        def rank(ids: Any) -> list[str]:
            ids = list(ids)
            miss = [i for i in ids if i not in names]
            if miss:
                names.update(self.es.mget("entities", miss, ["id", "name", "class_id", "review"]))
            return sorted(ids, key=lambda n: (-degree.get(n, 0), (names.get(n) or {}).get("name", "").lower()))

        if focus_ids:
            chosen, seen, ring = list(focus_ids), set(focus_ids), list(focus_ids)
            reach = 0
            for _ in range(depth):
                if not ring:
                    break
                cap = 3000 if small else limit + len(seen)
                near, ra = top([{"terms": {"ends": ring}}], cap)
                nxt_set = [n for n in near if n not in seen]
                if not small:
                    more_deg, _ = top([], len(nxt_set), nxt_set) if nxt_set else ({}, None)
                    degree.update(more_deg)
                nxt = rank(nxt_set)
                if len(near) >= cap:  # the page of neighbours was cut; the cardinality says how many there are in all
                    reach = max(reach, len(seen) + max(0, ra["p"]["nodes"]["value"] - len(ring)))
                seen.update(nxt)
                chosen += nxt
                ring = nxt
            chosen = chosen[:max(limit, len(focus_ids))]
            seen_n = max(reach, len(seen))
        else:
            chosen = rank(degree)[:limit]
            seen_n = total["nodes"]
        shown = set(chosen)
        if chosen and not small:
            exact, _ = top([], len(chosen), chosen)
            degree.update(exact)
        er = self.es.search("facts", {"size": MAX_WINDOW, "sort": [{"id": "asc"}],
                                      "_source": ["id", "subject_id", "object_id", "property_id", "confidence", "review", "flagged_open", "stance"],
                                      "query": {"bool": {"filter": [*flt, f_prop, {"terms": {"subject_id": chosen}}, {"terms": {"object_id": chosen}}]}}}) if chosen else {"hits": {"hits": []}}
        edges: dict[str, dict[str, Any]] = {}
        for h in er["hits"]["hits"]:
            s = h["_source"]
            k = f"{s['subject_id']}|{s['property_id']}|{s['object_id']}"
            e = edges.get(k)
            if e is None:
                p = o.properties.get(s["property_id"])
                e = edges[k] = {"id": k, "source": s["subject_id"], "target": s["object_id"], "property_id": s["property_id"],
                                "label": p.label if p else s["property_id"], "facts": [], "confidence": 0.0, "review": "ACCEPTED", "flagged": False,
                                "stance": s["stance"]}
            conf = s["confidence"] if s["confidence"] is not None else 1.0
            e["facts"].append(s["id"])
            e["confidence"] = max(e["confidence"], round(conf, 2))
            e["flagged"] = e["flagged"] or bool(s["flagged_open"])
            if ORDER[s["review"]] < ORDER[e["review"]]:
                e["review"] = s["review"]
            if s["stance"] == "asserted":
                e["stance"] = "asserted"
        adj: dict[str, set[str]] = defaultdict(set)
        for e in edges.values():
            e["count"] = len(e["facts"])
            e["facts"] = e["facts"][:25]
            adj[e["source"]].add(e["target"])
            adj[e["target"]].add(e["source"])
        rank(chosen)
        docs = names
        by_class: Counter[str] = Counter()
        nodes = []
        for n in chosen:
            d = docs.get(n)
            if d is None:
                continue
            c = o.classes.get(d["class_id"])
            by_class[d["class_id"]] += 1
            dg = max(degree.get(n, 0), len(adj.get(n, ())))
            nodes.append({"id": n, "name": d["name"], "class_id": d["class_id"], "class": c.label if c else None, "review": d["review"],
                          "degree": dg, "more": max(0, dg - len(adj.get(n, ()))), "focus": n in focus_ids})
        if small:
            rank(degree)
            class_all = dict(Counter(names[n]["class_id"] for n in degree if n in names))
        else:
            # Too many nodes to list: class counts come from the entity documents (entities with at least one link)
            # and do not narrow with the edge filters.
            cf: list[dict[str, Any]] = [{"term": {"status": "active"}}, {"range": {"degree": {"gt": 0}}}]
            if classes is not None:
                cf.append({"terms": {"class_id": classes}})
            ca = self.es.search("entities", {"size": 0, "query": {"bool": {"filter": cf, "must_not": [{"ids": {"values": hidden}}] if hidden else []}},
                                             "aggs": {"c": {"terms": {"field": "class_id", "size": 500}}}})
            class_all = _buckets(ca["aggregations"]["c"])
            for k, n in by_class.items():
                class_all[k] = max(class_all.get(k, 0), n)
        return {"nodes": nodes, "edges": sorted(edges.values(), key=lambda e: e["id"]), "total": total,
                "truncated": len(shown) < seen_n, "reachable": seen_n,
                "focus": [{"id": f, "name": docs[f]["name"]} for f in focus_ids if f in docs],
                "facets": {"class": [{"id": k, "label": o.classes[k].label if k in o.classes else k, "n": n, "shown": by_class.get(k, 0)}
                                     for k, n in sorted(class_all.items(), key=lambda x: -x[1])],
                           "property": [{"id": k, "label": o.properties[k].label if k in o.properties else k, "n": n} for k, n in by_prop_all.items()]}}

    # ---- quality numbers -------------------------------------------------------------------------------
    def quality(self) -> dict[str, Any]:
        """Everything the quality page counts over facts, entities and sources, as aggregations."""
        self.search.fresh()
        agent = [{"term": {"origin": "agent"}}, {"bool": {"must_not": {"terms": {"state": ["superseded", "retracted"]}}}}]
        rv = {"terms": {"field": "review", "size": 10}}
        rs = self.es.msearch([
            ("facts", {"size": 0, "aggs": {
                "live": {"filter": {"term": {"live": True}}, "aggs": {
                    "review": rv, "by_class": {"terms": {"field": "subject_class", "size": 2000}, "aggs": {"review": rv}},
                    "props": {"terms": {"field": "property_id", "size": 5000}},
                    "no_source": {"filter": {"bool": {"filter": [{"term": {"origin": "agent"}}, {"term": {"has_source": False}}]}}},
                    "agent": {"filter": {"bool": {"filter": [{"term": {"origin": "agent"}}, {"exists": {"field": "confidence"}}]}},
                              "aggs": {"median": {"percentiles": {"field": "confidence", "percents": [50]}}}}}},
                "agent": {"filter": {"bool": {"filter": agent}}, "aggs": {
                    "bands": {"range": {"field": "confidence", "missing": 0.5, "ranges": [{"to": 0.4}, *({"from": x / 10, "to": (x + 1) / 10} for x in range(4, 9)), {"from": 0.9}]},
                              "aggs": {"review": rv}},
                    "props": {"terms": {"field": "property_id", "size": 5000}, "aggs": {"review": rv}}}}}}),
            ("entities", {"size": 0, "query": {"term": {"status": "active"}}, "track_total_hits": True, "aggs": {
                "review": rv, "by_class": {"terms": {"field": "class_id", "size": 2000}, "aggs": {"review": rv}},
                "path": {"terms": {"field": "class_path", "size": 2000}},
                "no_facts": {"filter": {"term": {"facts": 0}}, "aggs": {"top": {"top_hits": {"size": 40, "_source": ["id", "name"], "sort": [{"name.sort": "asc"}]}}}}}}),
            ("documents", {"size": 0, "query": {"bool": {"must_not": {"term": {"status": "superseded"}}}}, "aggs": {
                "no_facts": {"filter": {"term": {"facts": 0}}, "aggs": {"top": {"top_hits": {"size": 40, "_source": ["id", "title"], "sort": [{"title.sort": "asc"}]}}}}}})])
        fa, ea, da = (r["aggregations"] for r in rs)

        def outcome(b: dict[str, Any]) -> dict[str, int]:
            t = _buckets(b["review"])
            return {"total": b["doc_count"], "kept": t.get("ACCEPTED", 0), "wrong": t.get("REJECTED", 0),
                    "unreviewed": b["doc_count"] - t.get("ACCEPTED", 0) - t.get("REJECTED", 0)}

        bands = [{"lo": lo / 10, "hi": (lo + 1) / 10, **outcome(b)} for lo, b in zip(range(3, 10), fa["agent"]["bands"]["buckets"])]
        med = fa["live"]["agent"]["median"]["values"].get("50.0")
        return {"live": fa["live"]["doc_count"], "live_review": _buckets(fa["live"]["review"]),
                "facts_by_class": {b["key"]: _buckets(b["review"]) for b in fa["live"]["by_class"]["buckets"]},
                "used_props": set(_buckets(fa["live"]["props"])), "no_source": fa["live"]["no_source"]["doc_count"],
                "median_confidence": round(med, 4) if med is not None else None, "bands": bands,
                "by_prop": {b["key"]: outcome(b) for b in fa["agent"]["props"]["buckets"]},
                "entities": rs[1]["hits"]["total"]["value"], "entity_review": _buckets(ea["review"]),
                "entities_by_class": {b["key"]: _buckets(b["review"]) for b in ea["by_class"]["buckets"]}, "instances_by_path": _buckets(ea["path"]),
                "entity_no_facts": {"n": ea["no_facts"]["doc_count"], "items": [{"id": h["_source"]["id"], "label": h["_source"]["name"]} for h in ea["no_facts"]["top"]["hits"]["hits"]]},
                "source_no_facts": {"n": da["no_facts"]["doc_count"], "items": [{"id": h["_source"]["id"], "label": h["_source"]["title"]} for h in da["no_facts"]["top"]["hits"]["hits"]]}}

    # ---- time travel -----------------------------------------------------------------------------------
    def as_of(self, kind: str, when: When, q: str = "", filters: dict[str, Any] | None = None, offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """Beliefs of one kind (assertions, entities, ...) as they stood: `when` picks a point or a period on each axis.
        With no transaction time given, the current belief is used. Facts come back with the entity names of that moment."""
        self.search.fresh()
        flt: list[dict[str, Any]] = [{"term": {"kind": kind}}, *when.filters()]
        if not when.travels:
            flt.append({"term": {"current": True}})
        for k, v in (filters or {}).items():
            flt.append({"terms": {k: v if isinstance(v, list) else [v]}})
        must: Any = Search.lexical_query("versions", q.strip()) if q.strip() else {"match_all": {}}
        r = self.es.search("versions", {"from": offset, "size": min(limit, 1000), "track_total_hits": True, "_source": True,
                                        "query": {"bool": {"must": must, "filter": flt}},
                                        "sort": ["_score", {"tx_from": "desc"}, {"vid": "asc"}] if q.strip() else [{"tx_from": "desc"}, {"vid": "asc"}]})
        rows = [h["_source"] for h in r["hits"]["hits"]]
        if kind == "assertions":
            ids = sorted({x for d in rows for x in (d.get("subject_id"), d.get("object_id")) if x})
            names: dict[str, str] = {}
            if ids:
                # the entity as it was believed at the same transaction time (any valid time: names are not period-bound)
                ew = When(tx_at=when.tx_at, tx_from=when.tx_from, tx_to=when.tx_to)
                ef: list[dict[str, Any]] = [{"term": {"kind": "entities"}}, {"terms": {"logical_id": ids}}, *ew.filters()]
                if not when.travels:
                    ef.append({"term": {"current": True}})
                er = self.es.search("versions", {"size": 10000, "query": {"bool": {"filter": ef}}, "_source": ["logical_id", "name", "tx_from"],
                                                 "sort": [{"tx_from": "asc"}]})
                names = {h["_source"]["logical_id"]: h["_source"]["name"] for h in er["hits"]["hits"]}
            o = self.st.ontology()
            for d in rows:
                p = o.properties.get(d.get("property_id") or "")
                d["subject"], d["object"] = names.get(d.get("subject_id") or ""), names.get(d.get("object_id") or "")
                d["property"] = p.label if p else d.get("property_id")
        return {"total": r["hits"]["total"]["value"], "items": rows, "when": {k: v for k, v in vars(when).items() if v}}
