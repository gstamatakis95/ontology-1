"""The instance graph: entities as nodes, the facts that link two entities as edges.

Read-only. The whole graph can be far larger than a screen, so every answer is a bounded slice:
with no focus, the most connected entities that pass the filters; with a focus, the neighbourhood
of the focused entities. Each node says how many of its neighbours were left out, so the screen
can offer to bring them in. Facts between the same two entities under the same property are one edge.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from fastapi import APIRouter, HTTPException

from . import store as S
from .explore import LIVE_FACT_STATES, Explorer
from .service import Service

MAX_NODES = 800
ORDER = {"REJECTED": 0, "UNREVIEWED": 1, "REVIEWED": 2, "ACCEPTED": 3}


def _csv(v: str) -> list[str]:
    return [x for x in (v or "").split(",") if x]


class GraphView:
    def __init__(self, svc: Service):
        self.svc = svc
        self.st = svc.store
        self.ex = Explorer(svc)

    def graph(self, focus: str = "", depth: int = 1, class_id: str = "", property_id: str = "", review: str = "",
              min_conf: float = 0.0, flagged: bool = False, hide: str = "", limit: int = 150) -> dict[str, Any]:
        if (v := self.ex._es()) is not None:
            return v.graph(focus, depth, class_id, property_id, review, min_conf, flagged, hide, limit)
        st, ctx = self.st, self.ex._ctx()
        o, ents, tags = ctx["o"], ctx["ents"], ctx["tags"]
        limit = max(2, min(MAX_NODES, limit))
        depth = 2 if depth >= 2 else 1
        props = set(_csv(property_id))
        want = {r.upper() for r in _csv(review)}
        hidden = set(_csv(hide))
        classes: set[str] | None = None
        if class_id:
            classes = set()
            for c in _csv(class_id):
                classes.update([c, *o.descendants(c)])
        focus_ids = []
        for f in _csv(focus):
            e = self.ex._resolve(ents, f)
            if e is not None and e["id"] not in focus_ids:
                focus_ids.append(e["id"])
        keep = set(focus_ids)

        def ok_node(eid: str) -> bool:
            if eid in keep:
                return True
            return eid not in hidden and (classes is None or ents[eid]["class_id"] in classes)

        # Every live fact that links two entities, after the edge filters, folded into one edge per (subject, property, object).
        edges: dict[tuple[str, str, str], dict[str, Any]] = {}
        by_prop_all: Counter[str] = Counter()
        for a in st.rows(S.assertions, S.assertions.c.status.in_(LIVE_FACT_STATES)):
            if not a["object_id"]:
                continue
            s, ob = self.ex._resolve(ents, a["subject_id"]), self.ex._resolve(ents, a["object_id"])
            if s is None or ob is None or s["id"] == ob["id"]:
                continue
            feats = a.get("features") or {}
            tag = st.tag_of(a, tags)
            conf = a["confidence"] if a["confidence"] is not None else 1.0
            is_flagged = bool(feats.get("flagged")) and tag == "UNREVIEWED"
            if (want and tag not in want) or conf < min_conf or (flagged and not is_flagged):
                continue
            if not (ok_node(s["id"]) and ok_node(ob["id"])):
                continue
            by_prop_all[a["property_id"]] += 1
            if props and a["property_id"] not in props:
                continue
            k = (s["id"], a["property_id"], ob["id"])
            e = edges.get(k)
            if e is None:
                p = o.properties.get(a["property_id"])
                e = edges[k] = {"id": "|".join(k), "source": s["id"], "target": ob["id"], "property_id": a["property_id"],
                                "label": p.label if p else a["property_id"], "facts": [], "confidence": 0.0, "review": "ACCEPTED",
                                "flagged": False, "stance": a["assertion_status"]}
            e["facts"].append(a["id"])
            e["confidence"] = max(e["confidence"], round(conf, 2))
            e["flagged"] = e["flagged"] or is_flagged
            if ORDER[tag] < ORDER[e["review"]]:
                e["review"] = tag
            if a["assertion_status"] == "asserted":
                e["stance"] = "asserted"

        adj: dict[str, set[str]] = defaultdict(set)
        for e in edges.values():
            adj[e["source"]].add(e["target"])
            adj[e["target"]].add(e["source"])
        degree = {n: len(v) for n, v in adj.items()}

        def rank(ids: Any) -> list[str]:
            return sorted(ids, key=lambda n: (-degree.get(n, 0), ents[n]["name"].lower()))

        if focus_ids:
            chosen: list[str] = list(focus_ids)
            seen = set(chosen)
            ring = list(focus_ids)
            for _ in range(depth):
                nxt: list[str] = []
                for n in ring:  # each focused node gets a fair share before the cap bites
                    for m in rank(adj.get(n, ())):
                        if m not in seen:
                            seen.add(m)
                            nxt.append(m)
                chosen.extend(nxt)
                ring = nxt
            chosen = chosen[:max(limit, len(focus_ids))]
        else:
            seen = set()
            chosen = rank(degree)[:limit]
        shown = set(chosen)

        nfacts = sum(len(e["facts"]) for e in edges.values())
        seen_n = len(seen) if focus_ids else len(degree)
        out_edges = [e for e in edges.values() if e["source"] in shown and e["target"] in shown]
        for e in out_edges:
            e["count"] = len(e["facts"])
            e["facts"] = e["facts"][:25]
        by_class: Counter[str] = Counter()
        nodes = []
        depth_of = {f: 0 for f in focus_ids}
        for n in chosen:
            e = ents[n]
            c = o.classes.get(e["class_id"])
            by_class[e["class_id"]] += 1
            nodes.append({"id": n, "name": e["name"], "class_id": e["class_id"], "class": c.label if c else None,
                          "review": st.tag_of(e, tags), "degree": degree.get(n, 0),
                          "more": len(adj.get(n, set()) - shown), "focus": n in depth_of})
        class_all = Counter(ents[n]["class_id"] for n in degree)
        return {
            "nodes": nodes, "edges": sorted(out_edges, key=lambda e: e["id"]),
            "total": {"nodes": len(degree), "edges": len(edges), "facts": nfacts},
            "truncated": len(shown) < seen_n, "reachable": seen_n,
            "focus": [{"id": f, "name": ents[f]["name"]} for f in focus_ids],
            "facets": {
                "class": [{"id": k, "label": o.classes[k].label if k in o.classes else k, "n": n, "shown": by_class.get(k, 0)}
                          for k, n in class_all.most_common()],
                "property": [{"id": k, "label": o.properties[k].label if k in o.properties else k, "n": n}
                             for k, n in by_prop_all.most_common()]},
        }

    def facts(self, ids: str) -> list[dict[str, Any]]:
        want = _csv(ids)[:25]
        if (v := self.ex._es()) is not None:
            return v.facts_by_id(want)
        ctx = self.ex._ctx()
        ev = self.ex._evidence_index(want)
        out = []
        for fid in want:
            a = self.st.get(S.assertions, fid)
            if a is not None:
                f = self.ex._fact(a, ctx, ev[fid])
                out.append(f)
        return out


def build_router(svc: Service, dep: list[Any]) -> APIRouter:
    gv = GraphView(svc)
    r = APIRouter(prefix="/ui/instances", dependencies=dep, tags=["workbench"])

    @r.get("/graph")
    def graph(focus: str = "", depth: int = 1, class_id: str = "", property_id: str = "", review: str = "", min_conf: float = 0.0,
              flagged: bool = False, hide: str = "", limit: int = 150) -> dict[str, Any]:
        try:
            return gv.graph(focus, depth, class_id, property_id, review, min_conf, flagged, hide, limit)
        except KeyError as e:
            raise HTTPException(404, f"not found: {e}") from e

    @r.get("/facts")
    def facts(ids: str = "") -> list[dict[str, Any]]:
        return gv.facts(ids)

    return r
