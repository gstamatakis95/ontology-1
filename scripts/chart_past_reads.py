"""Draws docs/img/past/past-read-latency.png from eval_results/search/past-read-latency-100k.json (needs matplotlib)."""
import json, matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
d = json.load(open("eval_results/search/past-read-latency-100k.json"))
rows = d["requests"][::-1]
INK, MUTED, GRID = "#191919", "#666666", "#e6e6e6"
series = [("postgres", "Postgres versions table (before)", "#257de0", "o"),
          ("elasticsearch_while_building", "Elasticsearch, read models still building", "#f47230", "s"),
          ("elasticsearch", "Elasticsearch, read models ready", "#00b894", "D")]
fig, ax = plt.subplots(figsize=(10, 5.6), dpi=200)
for i, r in enumerate(rows):
    xs = [r[k] for k, *_ in series]
    ax.plot([min(xs), max(xs)], [i, i], color=GRID, lw=2, zorder=1, solid_capstyle="round")
    ax.plot([r["postgres"]] * 2, [i, i + 0.17], color=GRID, lw=1.2, zorder=1); ax.plot([r["elasticsearch_while_building"]] * 2, [i, i - 0.17], color=GRID, lw=1.2, zorder=1)
for k, label, color, m in series:
    off = {"postgres": 0.17, "elasticsearch_while_building": -0.17}.get(k, 0)
    ax.scatter([r[k] for r in rows], [i + off for i in range(len(rows))], s=62, color=color, marker=m, edgecolor="white", linewidth=1.5, zorder=3, label=label)
for i, r in enumerate(rows):
    ax.annotate(f"{r['elasticsearch']:,.0f} ms", (r["elasticsearch"], i), xytext=(-9, 0), textcoords="offset points", ha="right", va="center", fontsize=8.5, color=MUTED)
    hi = max(r["postgres"], r["elasticsearch_while_building"])
    ax.annotate(f"{r['postgres']:,.0f} ms", (hi, i), xytext=(11, 0), textcoords="offset points", ha="left", va="center", fontsize=8.5, color=MUTED)
ax.set_xscale("log"); ax.set_xlim(6, 12000)
ax.set_xticks([10, 100, 1000, 10000]); ax.set_xticklabels(["10 ms", "100 ms", "1 s", "10 s"], color=MUTED, fontsize=9)
ax.set_yticks(range(len(rows))); ax.set_yticklabels([r["request"] for r in rows], color=INK, fontsize=10)
ax.grid(axis="x", color=GRID, lw=0.8); ax.set_axisbelow(True); ax.minorticks_off()
for s in ax.spines.values(): s.set_visible(False)
ax.tick_params(length=0)
ax.set_title("Reads at a past point, 100,000 facts: median latency per request (log scale)", loc="left", x=-0.4, fontsize=12, color=INK, pad=38)
ax.legend(loc="lower left", bbox_to_anchor=(-0.42, 1.0), ncol=3, frameon=False, fontsize=8.5, handletextpad=0.3, columnspacing=1.4, labelcolor=INK)
fig.text(0.01, 0.01, "Right label: Postgres. Left label: Elasticsearch with read models ready. scripts/bench_past_reads.py, local containers, one client.", fontsize=7.5, color=MUTED)
fig.tight_layout(rect=(0, 0.03, 1, 1))
fig.savefig("docs/img/past/past-read-latency.png", facecolor="white")
