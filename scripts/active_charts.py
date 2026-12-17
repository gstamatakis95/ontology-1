"""Charts for docs/21-active-learning.md from eval_results/active-test.json.  python scripts/active_charts.py"""
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

res = json.loads(Path("eval_results/active-test.json").read_text())
out = Path("docs/img/active")
INK, INK2, INK3, LINE, SHEET = "#13262c", "#4c5f64", "#7b8b8d", "#dbe2df", "#f7f9f8"
STYLE = {"active": ("#2a3fcb", "-", 2.4, "Active (this change)"), "queue_v1": ("#a8450f", "-", 2.0, "Fixed queue (before)"),
         "confidence": ("#17734d", "-", 2.0, "Least confident first"), "random": (INK3, (0, (5, 4)), 1.5, "Random")}
plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 11, "axes.edgecolor": LINE, "text.color": INK, "axes.labelcolor": INK2,
                     "xtick.color": INK3, "ytick.color": INK3, "figure.facecolor": SHEET, "axes.facecolor": SHEET})

fig, axes = plt.subplots(1, 2, figsize=(12, 4.6), sharey=True)
for ax, part, title in zip(axes, (False, True), ("Natural worlds: the extractor's own mistakes", "Noisy worlds: planted mistakes, confident and patchy")):
    ws = [w for w in res["worlds"] if w["noisy"] == part and w["wrong"]]
    ends = []
    for st, (color, ls, lw, name) in STYLE.items():
        grid = [i / 100 for i in range(0, 31)]
        ys = []
        for g in grid:
            found = sum((w["strategies"][st]["curve"][min(len(w["strategies"][st]["curve"]), max(1, round(g * w["facts"]))) - 1] if g > 0 else 0) for w in ws)
            ys.append(found / sum(w["wrong"] for w in ws))
        ax.plot([100 * g for g in grid], [100 * y for y in ys], color=color, linestyle=ls, linewidth=lw, solid_capstyle="round")
        ends.append([100 * ys[-1], name, color])
    ends.sort()
    prev = None
    for e in ends:  # keep end labels apart
        e.append(e[0] if prev is None else max(e[0], prev + 6.5))
        prev = e[-1]
    for y, name, color, ly in ends:
        ax.plot([30], [y], "o", color=color, markersize=6, markeredgecolor=SHEET, markeredgewidth=1.5, clip_on=False)
        ax.annotate(f"{name}  {y:.0f}%", (30, y), xytext=(31.2, ly), fontsize=10, color=INK, va="center", annotation_clip=False,
                    arrowprops=dict(arrowstyle="-", color=LINE, lw=0.8) if abs(ly - y) > 1 else None)
    ax.set_title(title, loc="left", fontsize=12, color=INK, pad=10)
    ax.set_xlabel("Share of facts reviewed (%)")
    ax.set_xlim(0, 30)
    ax.set_ylim(0, 104)
    ax.set_xticks([0, 10, 20, 30])
    ax.set_yticks([0, 25, 50, 75, 100])
    ax.grid(axis="y", color=LINE, linewidth=0.8)
    ax.spines[["top", "right", "left"]].set_visible(False)
    ax.tick_params(length=0)
axes[0].set_ylabel("Wrong facts found (%)")
fig.subplots_adjust(wspace=0.6, right=0.8, left=0.06, bottom=0.14, top=0.9)
fig.savefig(out / "errors-found.png", dpi=170)

fig, axes = plt.subplots(2, 1, figsize=(9.5, 6.2))
rows = [("random", "Random order, out of the box", INK3), ("queue_v1", "Fixed queue, out of the box", INK3), ("random+learner", "Random order, learned", "#2a3fcb"), ("active", "Active order, learned", "#2a3fcb")]
for ax, key, title in zip(axes, ("brier_left", "count_error"), ("Brier score of the confidence on facts still unchecked (lower is better)",
                                                                  "Error of the estimated count of wrong facts left, per corpus (lower is better)")):
    vals = [res["summary"]["noisy"][st]["0.2"][key] for st, _, _ in rows]
    ax.barh(range(len(rows)), vals, height=0.5, color=[c for _, _, c in rows])
    for i, v in enumerate(vals):
        ax.text(v + max(vals) * 0.015, i, f"{v:.3f}" if key == "brier_left" else f"{v:.1f}", va="center", fontsize=10.5, color=INK)
    ax.set_yticks(range(len(rows)), [n for _, n, _ in rows], color=INK2)
    ax.invert_yaxis()
    ax.set_xlim(0, max(vals) * 1.14)
    ax.set_title(title, loc="left", fontsize=11.5, color=INK, pad=10)
    ax.spines[["top", "right", "bottom"]].set_visible(False)
    ax.set_xticks([])
    ax.tick_params(length=0)
fig.suptitle("Noisy worlds, after reviewing 20% of the facts", x=0.02, ha="left", fontsize=10.5, color=INK2)
fig.subplots_adjust(hspace=0.5, left=0.3, right=0.97, top=0.87, bottom=0.04)
fig.savefig(out / "confidence-after-learning.png", dpi=170)
print("written")
