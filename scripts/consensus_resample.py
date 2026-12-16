"""How stable is the consensus schema as a function of the number of readings K? Replays saved readings.

scripts/stab_lab.py saves the independent readings of each run. All readings of one corpus are exchangeable
samples, so any K of them form a possible discovery run. For each K this script takes pairs of disjoint K-subsets,
builds the schema of each subset (consensus.merge, then the usual ops) and reports the mean class and edge Jaccard
between the two. No model call. It also lists how often each class and edge is present at K=1 and at the default K.

Usage: python scripts/consensus_resample.py <domain> <out.json> <tag> [<tag> ...]
"""
import itertools, json, pickle, sys
from collections import Counter
from types import SimpleNamespace
from ontosvc.discovery import schema_of_views
from ontosvc.evals import harness as H

dom, out_path, tags = sys.argv[1], sys.argv[2], sys.argv[3:]
views = [SimpleNamespace(**v) for t in tags for v in pickle.load(open(f"runs/stab/{dom}-{t}.views.pkl", "rb"))]
res = {"domain": dom, "readings": len(views), "by_k": {}, "presence": {}}
for k in range(1, len(views) // 2 + 1):
    r = H.resample_stability(views, k, by_k=False)
    res["by_k"][k] = {x: r[x] for x in ("pairs", "class_jaccard", "edge_jaccard", "edge_p10", "edge_p90", "edge_min")}
    print(dom, "K", k, res["by_k"][k])
for k in (1, 3):  # share of the possible runs that contain each element
    combos = list(itertools.combinations(range(len(views)), k))
    cc, ec = Counter(), Counter()
    for idx in combos:
        c, e = H._class_keys(schema_of_views([views[i] for i in idx]))
        cc.update(c); ec.update(e)
    res["presence"][k] = {"classes": {x: round(n / len(combos), 3) for x, n in sorted(cc.items())},
                          "edges": [[list(x), round(n / len(combos), 3)] for x, n in sorted(ec.items(), key=lambda kv: (-kv[1], kv[0]))]}
json.dump(res, open(out_path, "w"), indent=1)
