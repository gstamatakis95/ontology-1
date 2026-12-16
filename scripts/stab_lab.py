"""Stability lab: one discovery over the train corpus exactly as run i of the stability gate does it
(document order seed+i, sample salt "seed<i>"), saved with its label-level sets, consensus record and cost.

Usage: python scripts/stab_lab.py <domain> <run index> [tag]     (live Claude backend)
Writes runs/stab/<domain>-<tag or run index>.json. Answers are cached, so the gate later replays them for free.
"""
import json, random, sys, time
from ontosvc.evals import gold as G, harness as H
from ontosvc.backends.claude import ClaudeBackend
from ontosvc.discovery import Discovery
from ontosvc.review import Review
from ontosvc.store import Store

dom, i = sys.argv[1], int(sys.argv[2])
tag = sys.argv[3] if len(sys.argv) > 3 else str(i)
g = H.Gold(G.generate(dom)); docs = list(g.docs("train")); random.Random(H.EvalConfig().seed + i).shuffle(docs)
store = Store(); loc = H.ingest_gold(store, g, docs); be = ClaudeBackend()
be.cfg.cache_salt = f"seed{i}" if i else ""
t = time.time()
d = Discovery(store, be)
r = d.run([loc[x["id"]]["doc_id"] for x in docs])
if r["changeset_id"]: Review(store, be).decide_changeset(r["changeset_id"], [], "eval", accept_rest=True)
o = store.ontology()
c, e = H._class_keys(o)
lab = lambda x: o.classes[x].label if x in o.classes else x
views = [{"classes": sorted(v.cl), "props": sorted((v.cl[p["domain"]]["label"], p["label"], v.cl[p["range"]]["label"] if p["kind"] == "object" else p["datatype"]) for p in v.props if p["domain"] in v.cl and (p["kind"] == "data" or p["range"] in v.cl))}
         for v in getattr(d, "views", [])]
out = {"classes": sorted(c), "edges": sorted(map(list, e)), "cost": be.step_cost, "calls": be.usage.calls, "hits": be.usage.cache_hits,
       "secs": round(time.time() - t), "stats": {k: v for k, v in r.items() if k != "changeset_id"}, "views": views,
       "props": [{"label": p.label, "aliases": p.aliases, "domain": lab(p.domain), "range": lab(p.range), "kind": p.kind} for p in o.active_properties()],
       "cls": [{"label": x.label, "aliases": x.aliases, "parent": lab(x.parent) if x.parent else None} for x in o.active_classes()]}
json.dump(out, open(f"runs/stab/{dom}-{tag}.json", "w"), indent=1, default=str)
if getattr(d, "views", None):  # the readings themselves, so that consensus rules can be replayed without a model call
    import pickle
    pickle.dump([{"cl": v.cl, "parent": v.parent, "props": v.props, "surface": dict(v.surface)} for v in d.views],
                open(f"runs/stab/{dom}-{tag}.views.pkl", "wb"))
print(tag, len(c), len(e), out["cost"], "total", round(sum(be.step_cost.values()), 3), out["secs"], "s")
