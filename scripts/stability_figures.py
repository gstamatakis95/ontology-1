"""Figures of docs/09-consensus-discovery.md, drawn from the files in eval_results/.

Usage: python scripts/stability_figures.py [before_dir]    (before_dir: results of the previous code, default eval_results/stability/before)
"""
import json, sys
from pathlib import Path
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

BLUE, ORANGE, AQUA, YELLOW, INK, MUTE, GRID = "#257de0", "#f47230", "#00b894", "#f2a600", "#191919", "#666666", "#e4e4e4"
DOMS = [("saas_support", "SaaS support", BLUE), ("insurance_claims", "Insurance claims", ORANGE)]
R, IMG = Path("eval_results"), Path("docs/img")
before_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else R / "stability" / "before"
plt.rcParams.update({"font.size": 10, "text.color": INK, "axes.labelcolor": MUTE, "figure.facecolor": "white", "axes.facecolor": "white",
                     "font.family": "DejaVu Sans"})


def style(ax, grid="y"):
    for s in ("top", "right", "left"):
        ax.spines[s].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.tick_params(colors=MUTE, length=0, labelsize=9)
    ax.grid(axis=grid, color=GRID, lw=0.8)
    ax.set_axisbelow(True)


def save(fig, name, title):
    fig.suptitle(title, x=0.01, ha="left", fontsize=11, color=MUTE)
    fig.tight_layout(rect=(0, 0, 1, 0.94))
    fig.savefig(IMG / name, dpi=160)
    plt.close(fig)
    print(IMG / name)


res = {d: json.loads((R / "stability" / f"{d}-resample.json").read_text()) for d, _, _ in DOMS}

# 1. stability by number of readings
fig, axes = plt.subplots(1, 2, figsize=(9.6, 3.9), sharey=True)
for ax, key, ttl in ((axes[0], "edge_jaccard", "Edges (hierarchy and properties)"), (axes[1], "class_jaccard", "Classes")):
    for d, lab, col in DOMS:
        ks = sorted(map(int, res[d]["by_k"]))
        ys = [res[d]["by_k"][str(k)][key] for k in ks]
        ax.plot(ks, ys, color=col, lw=2, marker="o", ms=7, mec="white", mew=1.5)
        top = ys[-1] >= max(res[o]["by_k"][str(ks[-1])][key] for o, _, _ in DOMS)
        ax.text(ks[-1] + 0.3, ys[-1] + (0.012 if top else -0.05), lab, color=INK, fontsize=9, va="center")
        if key == "edge_jaccard":
            for k, y in zip(ks, ys):
                ax.text(k, y + (0.03 if col == BLUE else -0.045), f"{y:.2f}", ha="center", fontsize=8.5, color=INK)
    ax.axhline(0.85, color=INK, lw=1, ls=(0, (4, 3)))
    ax.text(0.72, 0.828, "floor 0.85", fontsize=8.5, color=MUTE)
    ax.set_xticks([1, 2, 3, 4], ["1 reading", "2", "3 (default)", "4"])
    ax.set_xlim(0.7, 5.5)
    ax.set_ylim(0.5, 1.0)
    ax.set_title(ttl, fontsize=10, color=INK, loc="left")
    style(ax)
axes[0].set_ylabel("Mean Jaccard between two runs")
save(fig, "stability-by-readings.png", "Agreement between two independent discovery runs, by number of readings merged per run")

# 2. how often each edge is present
fig, axes = plt.subplots(1, 2, figsize=(9.6, 3.6), sharey=True)
bands = [("in under 5% of runs", 0, 0.05), ("5 to 50%", 0.05, 0.5), ("50 to 95%", 0.5, 0.95), ("over 95%", 0.95, 1.01)]
for ax, (d, lab, col) in zip(axes, DOMS):
    for off, k, c, name in ((-0.2, "1", YELLOW, "one reading"), (0.2, "3", BLUE, "three readings")):
        ps = [p for _, p in res[d]["presence"][k]["edges"]]
        counts = [sum(1 for p in ps if lo <= p < hi) for _, lo, hi in bands]
        ax.bar([i + off for i in range(len(bands))], counts, width=0.36, color=c, label=name)
        for i, n in enumerate(counts):
            ax.text(i + off, n + 0.4, str(n), ha="center", fontsize=9, color=INK)
    ax.set_xticks(range(len(bands)), [b[0] for b in bands])
    ax.set_title(lab, fontsize=10, color=INK, loc="left")
    style(ax)
axes[0].legend(frameon=False, fontsize=9, loc="upper left")
axes[0].set_ylabel("Distinct edges seen in any run")
save(fig, "stability-presence.png", "How often an edge appears across possible runs: a stable schema has its edges at the right, noise at the left")

# 3. cost of one discovery
cost = json.loads((R / "stability" / "cost.json").read_text())
steps = [("extract", "Extraction (Haiku)", BLUE), ("canon_preds", "Predicate consolidation (Opus)", ORANGE), ("canon_types", "Type consolidation (Opus)", AQUA),
         ("same_concept", "Pairwise checks and the rest (Opus)", YELLOW)]
fig, ax = plt.subplots(figsize=(8.4, 3.1))
for y, (key, lab) in enumerate((("consensus", "Three readings, voted"), ("single", "One reading (before)"))):
    left = 0.0
    c = dict(cost[key])
    c["same_concept"] += c.pop("choose_parent") + c.pop("define")
    for skey, slab, col in steps:
        ax.barh(y, c[skey] - 0.006, left=left + 0.003, height=0.5, color=col, label=slab if y == 0 else None)
        if c[skey] > 0.1:
            ax.text(left + c[skey] / 2, y, f"${c[skey]:.2f}", ha="center", va="center", fontsize=9, color="white", fontweight="bold")
        left += c[skey]
    ax.text(left + 0.02, y, f"${left:.2f}", va="center", fontsize=10, color=INK)
ax.set_yticks([0, 1], ["Three readings, voted", "One reading (before)"])
ax.set_xlim(0, 1.75)
ax.set_xlabel("USD for one discovery over 45 documents, nothing cached")
ax.legend(frameon=False, fontsize=8.5, ncol=2, loc="upper center", bbox_to_anchor=(0.45, -0.38))
style(ax, "x")
save(fig, "stability-cost.png", "Cost of one discovery run")

# 4. gates before and after
rows = []
for d, lab, _ in DOMS:
    for split in ("test", "holdout"):
        a, b = R / f"{d}-{split}-claude.json", before_dir / f"{d}-{split}-claude.json"
        if a.exists() and b.exists() and json.loads(a.read_text())["stability"].get("resampled"):  # rerun with consensus discovery
            rows.append((f"{lab}, {split}", json.loads(b.read_text()), json.loads(a.read_text())))
metrics = [("stability_edge", "Edge stability", 0.85), ("stability_class", "Class stability", 0.85), ("cq_coverage", "Question coverage", 0.80),
           ("relation_f1_typed", "Typed relation F1", 0.55), ("class_f1_fuzzy", "Class F1", 0.70), ("taxonomic_f1", "Taxonomy F1", 0.60)]
if rows:
    fig, axes = plt.subplots(1, len(rows), figsize=(4.9 * len(rows), 3.9), sharey=True)
    axes = [axes] if len(rows) == 1 else list(axes)
    for ax, (lab, b, a) in zip(axes, rows):
        ys = range(len(metrics))[::-1]
        for y, (key, name, thr) in zip(ys, metrics):
            vb, va = b["gate_inputs"][key], a["gate_inputs"][key]
            ax.barh(y + 0.19, vb, height=0.32, color=YELLOW, label="before" if y == 0 else None)
            ax.barh(y - 0.19, va, height=0.32, color=BLUE, label="after" if y == 0 else None)
            ax.plot([thr, thr], [y - 0.42, y + 0.42], color=INK, lw=2)
            ax.text(1.02, y + 0.19, f"{vb:.2f}", va="center", fontsize=8.5, color=MUTE)
            ax.text(1.02, y - 0.19, f"{va:.2f}", va="center", fontsize=9, color=INK)
        ax.set_yticks(list(ys), [m[1] for m in metrics])
        ax.set_xlim(0, 1.14)
        ax.set_title(lab, fontsize=10, color=INK, loc="left")
        style(ax, "x")
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, frameon=False, fontsize=9, loc="upper right", ncol=2, bbox_to_anchor=(0.99, 1.0))
    save(fig, "stability-gates.png", "Schema gates before and after (black tick: floor)")
