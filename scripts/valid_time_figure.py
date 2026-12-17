"""Chart for docs/15: exact valid-time accuracy per reader, from eval_results/valid-time-claude.json."""
import json
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

src = Path(sys.argv[1] if len(sys.argv) > 1 else "eval_results/valid-time-claude.json")
out = Path(sys.argv[2] if len(sys.argv) > 2 else "docs/img/valid-time/readers.png")
res = json.loads(src.read_text())["results"]
READERS = [("rules", "Rules only (before)", "#257de0"), ("model", "Claude (now the default)", "#f47230"),
           ("model_then_rules", "Claude, rules fill every gap", "#00b894")]
TITLES = {"natural": "Calls as people talk", "plain": "The rule reader's own sentences"}
INK, MUTED = "#191919", "#666666"
fig, axes = plt.subplots(1, len(res), figsize=(10, 3.6), sharey=True)
for ax, r in zip(axes, res):
    for i, (key, label, color) in enumerate(READERS):
        v = r["readers"][key]
        ax.barh(i, v["accuracy"] * 100, height=0.56, color=color)
        ax.text(v["accuracy"] * 100 + 1.5, i, f"{v['accuracy']:.0%}  ({v['right']} of {r['scored']})", va="center", fontsize=10, color=INK)
    ax.set_yticks(range(len(READERS)), [lab for _, lab, _ in READERS], fontsize=10, color=INK)
    if ax is axes[0]:
        ax.invert_yaxis()
    ax.set_xlim(0, 128)
    ax.set_xticks([0, 25, 50, 75, 100])
    ax.tick_params(axis="x", colors=MUTED, labelsize=9, length=0)
    ax.tick_params(axis="y", length=0)
    ax.set_xlabel("statements with exactly the right valid time, %", fontsize=9, color=MUTED)
    ax.set_title(f"{TITLES.get(r['set'], r['set'])} ({r['scored']} statements)", fontsize=11, color=INK, loc="left")
    ax.grid(axis="x", color="#e6e6e6", linewidth=0.8)
    ax.set_axisbelow(True)
    for s in ax.spines.values():
        s.set_visible(False)
fig.tight_layout()
out.parent.mkdir(parents=True, exist_ok=True)
fig.savefig(out, dpi=160, facecolor="white")
print(out)
