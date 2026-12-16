"""How stable is the consensus schema as a function of the number of readings K? Replays saved readings.

The lab (scripts/stab_lab.py) saves the independent readings of each run. All readings of one corpus are
exchangeable samples, so any K of them form a possible consensus run. This script draws many pairs of disjoint
K-subsets, merges each subset with consensus.merge and reports the mean class and edge Jaccard between the two
schemas. No model call. With nine readings it averages over far more pairs than the three-run gate can.

Usage: python scripts/consensus_resample.py <domain> <out.json> <tag> [<tag> ...]
"""
import itertools, json, pickle, random, sys
from types import SimpleNamespace
from ontosvc import consensus
from ontosvc.backends.heuristic import pred_key
from ontosvc.text import norm_label

dom, out_path, tags = sys.argv[1], sys.argv[2], sys.argv[3:]
import os
if os.environ.get('CLEAR'): consensus.CLEAR_SHARE = float(os.environ['CLEAR'])
if os.environ.get('NOISE'): consensus.NOISE_SHARE = float(os.environ['NOISE'])
views = [SimpleNamespace(**v) for t in tags for v in pickle.load(open(f"runs/stab/{dom}-{t}.views.pkl", "rb"))]

def sets_of(m):
    cl, lab = m["cl"], {k: norm_label(c["label"]) for k, c in m["cl"].items()}
    edges = {("isa", lab[k], lab[p]) for k, p in m["parent"].items()}
    for p in m["props"]:
        if p["domain"] in cl and (p["kind"] == "data" or p["range"] in cl):
            edges.add(("prop", lab[p["domain"]], pred_key(p["label"]), lab[p["range"]] if p["kind"] == "object" else p["datatype"]))
    return set(lab.values()), edges

def single(v):
    return sets_of({"cl": v.cl, "parent": v.parent, "props": [p for p in v.props], "surface": {}})

jac = lambda a, b: len(a & b) / len(a | b) if a | b else 1.0
rng = random.Random(13)
n = len(views)
res = {"domain": dom, "readings": n, "by_k": {}}
cache = {}
def schema(idx):
    if idx not in cache:
        cache[idx] = single(views[idx[0]]) if len(idx) == 1 else sets_of(consensus.merge([views[i] for i in idx]))
    return cache[idx]
for k in range(1, n // 2 + 1):
    pairs = set()
    combos = list(itertools.combinations(range(n), k))
    for a in combos:
        for b in combos:
            if a < b and not set(a) & set(b):
                pairs.add((a, b))
    pairs = sorted(pairs)
    if len(pairs) > 400:
        pairs = rng.sample(pairs, 400)
    cj = [jac(schema(a)[0], schema(b)[0]) for a, b in pairs]
    ej = [jac(schema(a)[1], schema(b)[1]) for a, b in pairs]
    srt = sorted(ej)
    res["by_k"][k] = {"pairs": len(pairs), "class_jaccard": round(sum(cj) / len(cj), 4), "edge_jaccard": round(sum(ej) / len(ej), 4),
                      "edge_p10": round(srt[len(srt) // 10], 4), "edge_p90": round(srt[9 * len(srt) // 10], 4), "edge_min": round(srt[0], 4)}
    print(dom, "K", k, res["by_k"][k])
json.dump(res, open(out_path, "w"), indent=1)
