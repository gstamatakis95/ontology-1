"""Which elements come and go between consensus runs? Inclusion frequency of every class and edge over all K-subsets of the saved readings."""
import itertools, pickle, sys
from collections import Counter
from types import SimpleNamespace
from ontosvc import consensus
sys.path.insert(0, "scripts")
dom, k, tags = sys.argv[1], int(sys.argv[2]), sys.argv[3:]
import importlib.util
views = [SimpleNamespace(**v) for t in tags for v in pickle.load(open(f"runs/stab/{dom}-{t}.views.pkl", "rb"))]
from ontosvc.backends.heuristic import pred_key
from ontosvc.text import norm_label
def sets_of(m):
    cl, lab = m["cl"], {k_: norm_label(c["label"]) for k_, c in m["cl"].items()}
    edges = {("isa", lab[a], lab[p]) for a, p in m["parent"].items()}
    for p in m["props"]:
        if p["domain"] in cl and (p["kind"] == "data" or p["range"] in cl):
            edges.add(("prop", lab[p["domain"]], pred_key(p["label"]), lab[p["range"]] if p["kind"] == "object" else p["datatype"]))
    return set(lab.values()), edges
combos = list(itertools.combinations(range(len(views)), k))
cc, ec = Counter(), Counter()
for idx in combos:
    c, e = sets_of(consensus.merge([views[i] for i in idx]))
    cc.update(c); ec.update(e)
n = len(combos)
for name, cnt in (("C", cc), ("E", ec)):
    for x, v in sorted(cnt.items(), key=lambda kv: -kv[1]):
        if 0.03 < v / n < 0.97: print(name, f"{v / n:.2f}", x)
