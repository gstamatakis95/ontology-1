"""Compare saved lab runs: pairwise class and edge Jaccard, and every element that is not in all runs."""
import json, sys, itertools
from ontosvc.evals import metrics as M
dom, tags = sys.argv[1], sys.argv[2:]
rs = [json.load(open(f"runs/stab/{dom}-{t}.json")) for t in tags]
C = [set(r["classes"]) for r in rs]; E = [set(map(tuple, r["edges"])) for r in rs]
print("class", M.jaccard_sets(C), "edge", M.jaccard_sets(E), "sizes", [len(e) for e in E])
for name, S in (("C", C), ("E", E)):
    for x in sorted(set().union(*S), key=str):
        m = "".join("x" if x in s else "." for s in S)
        if "." in m: print(" ", name, m, x)
