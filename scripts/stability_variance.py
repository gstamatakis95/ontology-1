"""Where does the run-to-run variance of discovery come from: the extraction samples or the consolidation samples?

Usage: python scripts/stability_variance.py <domain> <out.json>   (live Claude backend; a few dollars)
"""
import json, random, sys
from ontosvc.evals import gold as G, harness as H, metrics as M
from ontosvc.backends.claude import ClaudeBackend
from ontosvc.discovery import Discovery
from ontosvc.review import Review
from ontosvc.store import Store
dom = sys.argv[1]
g = H.Gold(G.generate(dom)); train = g.docs("train")
docs = list(train); random.Random(H.EvalConfig().seed).shuffle(docs)
EXTRACT = ("extract", "verify")
def one(salt, steps):
    store = Store(); loc = H.ingest_gold(store, g, docs); be = ClaudeBackend()
    be.cfg.cache_salt = salt; be.cfg.cache_salt_steps = steps
    r = Discovery(store, be).run([loc[d["id"]]["doc_id"] for d in docs])
    if r["changeset_id"]: Review(store, be).decide_changeset(r["changeset_id"], [], "eval", accept_rest=True)
    return H._class_keys(store.ontology())
allsteps = tuple(ClaudeBackend().cfg.models)
other = tuple(s for s in allsteps if s not in EXTRACT)
base = one("", ())
runs = {"base": base, "consolidation_resampled": one("vA", other), "extraction_resampled": one("vB", EXTRACT)}
out = {k: {"class_vs_base": M.jaccard_sets([base[0], v[0]]), "edge_vs_base": M.jaccard_sets([base[1], v[1]]),
           "edges_only_here": sorted(map(list, v[1] - base[1])), "edges_only_base": sorted(map(list, base[1] - v[1]))} for k, v in runs.items() if k != "base"}
json.dump(out, open(sys.argv[2], "w"), indent=1)
for k, v in out.items(): print(k, v["class_vs_base"], v["edge_vs_base"])
