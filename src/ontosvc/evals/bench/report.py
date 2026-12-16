"""Public benchmark report: Markdown with tables, charts and diagrams, generated from the result files.

Inputs, all under the results directory (default eval_results/bench):
- <benchmark>-<setting>-<split>-claude.json   scores written by `ontosvc bench run`
- <benchmark>-<setting>-<split>-audit.json    judge audit written by `ontosvc bench audit`
- weakness-fixes.json                         before/after measurements of the two fixes that shipped with the benchmarks
- notes.md                                    the hand-written reading of the results, included verbatim
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..report import BLUE, GRID, INK, MUTE, ORANGE, _style

GREY = "#9a9a9a"

# Published numbers, each read from the cited paper. `same` says whether the protocol matches ours closely enough to compare.
REFERENCES: dict[str, list[dict[str, Any]]] = {
    "dialogre:standard": [
        {"system": "Fine-tuned LLaMA-7B (Landre)", "f1": 0.790, "kind": "supervised", "src": "li2024"},
        {"system": "HiDialog", "f1": 0.771, "kind": "supervised", "src": "li2024"},
        {"system": "TUCORE-GCN", "f1": 0.731, "kind": "supervised", "src": "li2024"},
        {"system": "GPT-3.5 zero-shot, restrictive prompt", "f1": 0.749, "kind": "zero-shot", "src": "li2024"},
        {"system": "GPT-3.5 zero-shot, open-ended prompt", "f1": 0.673, "kind": "zero-shot", "src": "li2024"},
        {"system": "GPT-3.5 zero-shot, vanilla prompt", "f1": 0.589, "kind": "zero-shot", "src": "li2024"},
        {"system": "BERT", "f1": 0.579, "kind": "supervised", "src": "li2024"},
    ],
    "redocred:entities_given": [
        {"system": "DREEAM", "f1": 0.802, "kind": "supervised", "src": "glidre"},
        {"system": "KD-DocRE", "f1": 0.783, "kind": "supervised", "src": "glidre"},
        {"system": "ATLOP", "f1": 0.778, "kind": "supervised", "src": "glidre"},
        {"system": "Mistral-Large zero-shot", "f1": 0.186, "kind": "zero-shot", "src": "glidre"},
        {"system": "Qwen2.5-72B zero-shot", "f1": 0.180, "kind": "zero-shot", "src": "glidre"},
        {"system": "GLiDRE zero-shot", "f1": 0.173, "kind": "zero-shot", "src": "glidre"},
        {"system": "Llama3.3-70B zero-shot", "f1": 0.158, "kind": "zero-shot", "src": "glidre"},
        {"system": "GPT-3.5 zero-shot", "f1": 0.067, "kind": "zero-shot", "src": "glidre"},
    ],
    "text2kg:ontology_given": [
        {"system": "Vicuna-13B, few-shot", "f1": 0.30, "kind": "few-shot", "src": "text2kg"},
        {"system": "Alpaca-LoRA-13B, few-shot", "f1": 0.25, "kind": "few-shot", "src": "text2kg"},
    ],
    "llms4ol:schemaorg": [{"system": "Challenge winner (SBU-NLP),\nhidden test set", "f1": 0.6567, "kind": "challenge", "src": "llms4ol"}],
    "llms4ol:matonto": [{"system": "Challenge winner (SBU-NLP),\nhidden test set", "f1": 0.6621, "kind": "challenge", "src": "llms4ol"}],
    "sgd:slot": [
        {"system": "GenDSI", "f1": 0.845, "kind": "transfer", "src": "gendsi"},
        {"system": "USI", "f1": 0.770, "kind": "unsupervised", "src": "gendsi"},
    ],
    "sgd:value": [
        {"system": "GenDSI", "f1": 0.488, "kind": "transfer", "src": "gendsi"},
        {"system": "USI", "f1": 0.475, "kind": "unsupervised", "src": "gendsi"},
        {"system": "DSI", "f1": 0.462, "kind": "unsupervised", "src": "gendsi"},
    ],
}

SOURCES = {
    "dialogre": "Yu, Sun, Cardie, Yu. *Dialogue-Based Relation Extraction.* ACL 2020. <https://arxiv.org/abs/2004.08056>. Data: <https://github.com/nlpdata/dialogre> (v2).",
    "li2024": "Li et al. *Empirical Analysis of Dialogue Relation Extraction with Large Language Models.* IJCAI 2024, Table 2 (DialogRE v2 test). <https://arxiv.org/abs/2404.17802>.",
    "redocred": "Tan, Xu, Bing, Ng, Aljunied. *Revisiting DocRED: Addressing the False Negative Problem in Relation Extraction.* EMNLP 2022. <https://arxiv.org/abs/2205.12696>. Data: <https://github.com/tonytan48/Re-DocRED>.",
    "glidre": "Armingaud, Besançon. *GLiDRE: Generalist Lightweight model for Document-level Relation Extraction.* 2025, Tables 1 and 3 (Re-DocRED test; the GPT-3.5 row is quoted there from Xue et al. 2024). <https://arxiv.org/abs/2508.00757>.",
    "genrdk": "Sun et al. *Consistency Guided Knowledge Retrieval and Denoising in LLMs for Zero-shot Document-level Relation Triplet Extraction.* WWW 2024. <https://arxiv.org/abs/2401.13598>.",
    "text2kg": "Mihindukulasooriya, Tiwari, Enguix, Lata. *Text2KGBench: A Benchmark for Ontology-Driven Knowledge Graph Generation from Text.* ISWC 2023, Table 3 (DBpedia-WebNLG). <https://arxiv.org/abs/2308.02357>.",
    "llms4ol": "Babaei Giglou, D'Souza, et al. *LLMs4OL 2025 Overview: The 2nd Large Language Models for Ontology Learning Challenge.* Open Conference Proceedings 6, Table 3 (Task C). <https://doi.org/10.52825/ocp.v6i.2913>. Data: <https://github.com/sciknoworg/LLMs4OL-Challenge>.",
    "sgd": "Rastogi, Zang, Sunkara, Gupta, Khaitan. *Towards Scalable Multi-Domain Conversational Agents: The Schema-Guided Dialogue Dataset.* AAAI 2020. <https://arxiv.org/abs/1909.05855>.",
    "gendsi": "Finch, Zhao, Choi. *Transforming Slot Schema Induction with Generative Dialogue State Inference.* SIGDIAL 2024, Table 2 (SGD validation split, all services; DSI and USI rows quoted there from Yu et al. 2022). <https://arxiv.org/abs/2408.01638>.",
}

LICENCES = [
    ("DialogRE v2", "\"for non-commercial research purpose only\" (repository README)", "Evaluation only. Not usable inside a commercial product or for training a commercial model."),
    ("Re-DocRED", "MIT", "No restriction that matters here."),
    ("Text2KGBench, DBpedia-WebNLG half", "CC BY 4.0 for the benchmark; the WebNLG sentences it builds on are CC BY-NC-SA 4.0", "Evaluation only, same caution as DialogRE."),
    ("LLMs4OL 2025 challenge data", "MIT (challenge repository); the ontologies keep their own licences (schema.org CC BY-SA 3.0)", "No restriction that matters here."),
    ("Schema-Guided Dialogue", "CC BY-SA 4.0", "Usable commercially with attribution; derived data must keep the licence."),
]

TITLES = {"dialogre": "DialogRE", "redocred": "Re-DocRED", "text2kg": "Text2KGBench", "llms4ol": "LLMs4OL 2025 Task C", "sgd": "Schema-Guided Dialogue"}


def _f(v: Any, nd: int = 3) -> str:
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return f"{v:.{nd}f}"
    return str(v)


def load_results(d: Path) -> dict[str, Any]:
    runs, audits = {}, {}
    for f in sorted(d.glob("*.json")):
        if f.name == "weakness-fixes.json":
            continue
        r = json.loads(f.read_text(encoding="utf-8"))
        if f.stem.endswith("-audit"):
            audits[(r["benchmark"], r.get("setting", ""), r["split"])] = r
        elif "benchmark" in r and "headline" in r:
            runs[(r["benchmark"], r["setting"], r["split"])] = r
    fixes = json.loads((d / "weakness-fixes.json").read_text(encoding="utf-8")) if (d / "weakness-fixes.json").exists() else None
    notes = (d / "notes.md").read_text(encoding="utf-8").strip() if (d / "notes.md").exists() else ""
    return {"runs": runs, "audits": audits, "fixes": fixes, "notes": notes}


def headline_rows(runs: dict[tuple[str, str, str], Any], split: str) -> list[dict[str, Any]]:
    """One row per reported number: benchmark, setting, metric, P/R/F1, sample size, and the key into REFERENCES."""
    rows: list[dict[str, Any]] = []
    for (name, setting, sp), r in runs.items():
        if sp != split:
            continue
        h, s = r["headline"], r["scores"]
        if name in ("dialogre", "redocred"):
            rows.append({"bench": name, "setting": setting, "what": "relation triples", "p": h["p"], "r": h["r"], "f1": h["f1"],
                         "ci": s.get("f1_ci95"), "n": f"{h['docs']} {'dialogues' if name == 'dialogre' else 'documents'}", "ref": f"{name}:{setting}"})
        elif name == "text2kg":
            rows.append({"bench": name, "setting": setting, "what": "triples, macro over sentences", "p": h["p"], "r": h["r"], "f1": h["f1"], "ci": None,
                         "n": f"{h['sentences']} sentences, {len(s)} ontologies", "ref": "text2kg:ontology_given"})
        elif name == "llms4ol":
            for ont, v in h.items():
                rows.append({"bench": name, "setting": ont, "what": "is-a pairs", "p": v["p"], "r": v["r"], "f1": v["f1"], "ci": None,
                             "n": f"{s[ont]['types']} types, {s[ont]['n_gold']} gold pairs", "ref": f"llms4ol:{ont}"})
        elif name == "sgd":
            n = sum(v["dialogues"] for v in s.values())
            rows.append({"bench": name, "setting": "induced slots", "what": "slots", "p": h["slot_p"], "r": h["slot_r"], "f1": h["slot_f1"], "ci": None,
                         "n": f"{n} dialogues, {len(s)} services", "ref": "sgd:slot"})
            vp = sum(v["value"]["p"] for v in s.values()) / len(s)
            vr = sum(v["value"]["r"] for v in s.values()) / len(s)
            rows.append({"bench": name, "setting": "slot values", "what": "values", "p": round(vp, 4), "r": round(vr, 4), "f1": h["value_f1"], "ci": None,
                         "n": f"{n} dialogues, {len(s)} services", "ref": "sgd:value"})
    order = list(TITLES)
    return sorted(rows, key=lambda x: (order.index(x["bench"]), x["setting"] != "standard", x["setting"]))


def charts(data: dict[str, Any], img: Path) -> dict[str, str]:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return {}
    img.mkdir(parents=True, exist_ok=True)
    plt.rcParams.update({"font.size": 10, "text.color": INK, "axes.labelcolor": MUTE, "figure.facecolor": "white",
                         "xtick.color": MUTE, "ytick.color": INK, "font.family": "DejaVu Sans"})
    runs, out = data["runs"], {}
    test = headline_rows(runs, "test")
    dev = {(r["bench"], r["setting"]): r for r in headline_rows(runs, "dev")}

    # 1. ours against published numbers, one panel per comparable task
    panels = [r for r in test if REFERENCES.get(r["ref"])]
    if panels:
        cols = 2
        nrow = (len(panels) + cols - 1) // cols
        heights = [max(len(REFERENCES[r["ref"]]) + 1 for r in panels[i * cols:(i + 1) * cols]) for i in range(nrow)]
        fig, axes = plt.subplots(nrow, cols, figsize=(11.5, 0.36 * sum(heights) + 1.1 * nrow + 0.4), squeeze=False,
                                 gridspec_kw={"height_ratios": heights})
        for ax in axes.flat[len(panels):]:
            ax.axis("off")
        for ax, r in zip(axes.flat, panels):
            items = [("This service (zero-shot)", r["f1"], BLUE)] + [(x["system"], x["f1"], GREY if x["kind"] == "supervised" else ORANGE)
                                                                      for x in sorted(REFERENCES[r["ref"]], key=lambda x: -x["f1"])]
            items = sorted(items, key=lambda x: x[1])
            ax.barh([i[0] for i in items], [i[1] for i in items], color=[i[2] for i in items], height=0.62)
            for y, it in enumerate(items):
                ax.text(it[1] + 0.012, y, f"{it[1]:.2f}", va="center", fontsize=9, color=INK, fontweight="bold" if it[2] == BLUE else "normal")
            ax.set_xlim(0, 1.08)
            ax.set_title(f"{TITLES[r['bench']].replace(' 2025 Task C', '').replace('Schema-Guided Dialogue', 'SGD')}: {r['setting'].replace('_', ' ')} (F1)", loc="left", fontsize=10.5, fontweight="bold")
            _style(ax)
        fig.text(0.01, 0.005, "Blue: this service on the test sample. Grey: supervised, trained on the benchmark. Orange: published zero-shot, few-shot,\n"
                              "unsupervised or challenge systems. Protocol differences are listed per benchmark in the text.", fontsize=8.5, color=MUTE)
        fig.tight_layout(rect=(0, 0.04, 1, 1))
        fig.savefig(img / "bench-vs-published.png", dpi=160)
        plt.close(fig)
        out["published"] = "img/bench-vs-published.png"

    # 2. precision and recall on test, with the dev F1 as a marker
    if test:
        labels = [f"{TITLES[r['bench']]}\n{r['setting'].replace('_', ' ')}" for r in test]
        fig, ax = plt.subplots(figsize=(11.5, 0.62 * len(test) + 1.3))
        ys = range(len(test))
        ax.barh([y + 0.2 for y in ys], [r["p"] for r in test], height=0.36, color=BLUE, label="Precision (test)")
        ax.barh([y - 0.2 for y in ys], [r["r"] for r in test], height=0.36, color=ORANGE, label="Recall (test)")
        ax.scatter([r["f1"] for r in test], list(ys), marker="D", color=INK, zorder=3, s=28, label="F1 (test)")
        dv = [(dev[(r["bench"], r["setting"])]["f1"], y) for y, r in enumerate(test) if (r["bench"], r["setting"]) in dev]
        if dv:
            ax.scatter([d[0] for d in dv], [d[1] for d in dv], marker="D", facecolors="white", edgecolors=INK, zorder=3, s=28, label="F1 (dev, used for tuning)")
        for y, r in enumerate(test):
            if r["ci"]:
                ax.plot(r["ci"], [y, y], color=INK, lw=1.2, zorder=2)
        ax.set_yticks(list(ys))
        ax.set_yticklabels(labels, fontsize=9)
        ax.invert_yaxis()
        ax.set_xlim(0, 1.05)
        ax.legend(frameon=False, ncol=4, loc="upper center", bbox_to_anchor=(0.5, -0.06), fontsize=9)
        ax.set_title("Precision, recall and F1 per benchmark (line: 95% bootstrap interval of the test F1)", loc="left", fontsize=10.5, fontweight="bold")
        _style(ax)
        fig.tight_layout()
        fig.savefig(img / "bench-precision-recall.png", dpi=160)
        plt.close(fig)
        out["pr"] = "img/bench-precision-recall.png"

    # 3. DialogRE per relation
    dr = runs.get(("dialogre", "standard", "test")) or runs.get(("dialogre", "standard", "dev"))
    if dr:
        rel = sorted(((k, v) for k, v in dr["scores"]["per_relation"].items() if v["n_gold"] >= 5), key=lambda kv: kv[1]["f1"])
        fig, ax = plt.subplots(figsize=(11.5, 0.3 * len(rel) + 1.2))
        ax.barh([f"{k}  (n={v['n_gold']})" for k, v in rel], [v["f1"] for k, v in rel], color=BLUE, height=0.62)
        ax.scatter([v["p"] for k, v in rel], range(len(rel)), marker="|", color=INK, s=80, zorder=3, label="precision")
        ax.scatter([v["r"] for k, v in rel], range(len(rel)), marker="|", color=ORANGE, s=80, zorder=3, label="recall")
        ax.set_xlim(0, 1.05)
        ax.legend(frameon=False, loc="lower right", fontsize=9)
        ax.set_title(f"DialogRE {dr['split']}: F1 per relation with at least 5 gold instances", loc="left", fontsize=10.5, fontweight="bold")
        _style(ax)
        fig.tight_layout()
        fig.savefig(img / "bench-dialogre-relations.png", dpi=160)
        plt.close(fig)
        out["dialogre"] = "img/bench-dialogre-relations.png"

    # 4. Text2KGBench per ontology
    tk = runs.get(("text2kg", "ontology_given", "test")) or runs.get(("text2kg", "ontology_given", "dev"))
    if tk:
        per = sorted(tk["scores"].items(), key=lambda kv: kv[1]["strict"]["f1"])
        fig, ax = plt.subplots(figsize=(11.5, 0.3 * len(per) + 1.2))
        ax.barh([k.split("_", 1)[1] for k, v in per], [v["strict"]["f1"] for k, v in per], color=BLUE, height=0.62)
        ax.axvline(0.30, color=ORANGE, lw=1.4, ls="--")
        ax.text(0.305, -0.75, "Vicuna-13B average, 0.30", color=ORANGE, fontsize=9, va="top")
        ax.set_xlim(0, 1.05)
        ax.set_title(f"Text2KGBench DBpedia-WebNLG {tk['split']}: F1 per ontology", loc="left", fontsize=10.5, fontweight="bold")
        _style(ax)
        fig.tight_layout()
        fig.savefig(img / "bench-text2kg-ontologies.png", dpi=160)
        plt.close(fig)
        out["text2kg"] = "img/bench-text2kg-ontologies.png"

    # 5. judge audit
    if data["audits"]:
        au = sorted(data["audits"].items())
        fig, axes = plt.subplots(1, 2, figsize=(11.5, 0.55 * len(au) + 1.7), sharey=True)
        names = [f"{TITLES[k[0]]}\n{k[1].replace('_', ' ')}" for k, _ in au]
        for ax, key, sub, title in ((axes[0], "false_positives", "supported_by_source", "Counted wrong by the benchmark,\nbut supported by the source (judge)"),
                                    (axes[1], "evidence", "entailed_by_cited_evidence", "Predictions entailed by the cited\nevidence alone (judge)")):
            vals = [a[key][sub] / max(1, a[key]["judged"]) for _, a in au]
            ax.barh(names, vals, color=ORANGE if key == "false_positives" else BLUE, height=0.5)
            for y, (v, (_, a)) in enumerate(zip(vals, au)):
                ax.text(v + 0.015, y, f"{a[key][sub]} of {a[key]['judged']}", va="center", fontsize=9)
            ax.set_xlim(0, 1.15)
            ax.set_title(title, loc="left", fontsize=10, fontweight="bold")
            _style(ax)
        axes[0].invert_yaxis()
        fig.tight_layout()
        fig.savefig(img / "bench-audit.png", dpi=160)
        plt.close(fig)
        out["audit"] = "img/bench-audit.png"

    # 6. cost per run
    rs = [r for (_, _, sp), r in sorted(runs.items()) if sp == "test"]
    if rs:
        fig, ax = plt.subplots(figsize=(11.5, 0.42 * len(rs) + 1.1))
        labels = [f"{TITLES[r['benchmark']]} {r['setting'].replace('_', ' ')}" for r in rs]
        ax.barh(labels, [r["usage"]["cost_usd"] for r in rs], color=BLUE, height=0.6)
        for y, r in enumerate(rs):
            ax.text(r["usage"]["cost_usd"], y, f"  ${r['usage']['cost_usd']:.2f}, {r['usage']['calls']} calls, {r['seconds'] / 60:.0f} min", va="center", fontsize=9)
        ax.set_xlim(0, max(r["usage"]["cost_usd"] for r in rs) * 1.6 + 0.01)
        ax.invert_yaxis()
        ax.set_title("Cost of each test run (new model calls only; cached calls are free)", loc="left", fontsize=10.5, fontweight="bold")
        _style(ax)
        fig.tight_layout()
        fig.savefig(img / "bench-cost.png", dpi=160)
        plt.close(fig)
        out["cost"] = "img/bench-cost.png"

    # 7. before/after of the two fixes
    fx = data["fixes"]
    if fx and fx.get("stability"):
        st = fx["stability"]
        fig, axes = plt.subplots(1, 2, figsize=(11.5, 0.5 * len(st) + 1.8))
        names = [s["label"] for s in st]
        ys = range(len(st))
        for ax, key, title in ((axes[0], "edge", "Edge stability across seeds (Jaccard)"), (axes[1], "class", "Class stability across seeds (Jaccard)")):
            ax.barh([y - 0.2 for y in ys], [s["before"][key] for s in st], height=0.36, color=GREY, label="before")
            ax.barh([y + 0.2 for y in ys], [s["after"][key] for s in st], height=0.36, color=BLUE, label="after")
            ax.axvline(0.85, color=ORANGE, lw=1.4, ls="--")
            ax.set_yticks(list(ys))
            ax.set_yticklabels(names if ax is axes[0] else [])
            ax.set_xlim(0, 1.05)
            ax.invert_yaxis()
            ax.set_title(title, loc="left", fontsize=10, fontweight="bold")
            _style(ax)
        axes[0].legend(frameon=False, fontsize=9, loc="lower left")
        fig.text(0.01, 0.01, "Dashed line: the 0.85 gate.", fontsize=8.5, color=MUTE)
        fig.tight_layout(rect=(0, 0.03, 1, 1))
        fig.savefig(img / "bench-stability-fix.png", dpi=160)
        plt.close(fig)
        out["stability"] = "img/bench-stability-fix.png"
    return out


MAPPING = """```mermaid
flowchart LR
  subgraph Inputs
    T[Call transcripts]
    D[Documents]
  end
  subgraph Pipeline
    DISC[Discovery<br/>induce classes and properties]
    TAX[Taxonomy<br/>place types under parents]
    POP[Population<br/>closed-schema extraction]
    GR[Grounding and evidence<br/>quote plus cited context]
    ER[Entity resolution]
  end
  T --> DISC
  D --> DISC
  DISC --> TAX --> POP --> GR --> ER
  SGD([Schema-Guided Dialogue<br/>slot schema induction]) -. measures .-> DISC
  SGD -. measures .-> POP
  L4([LLMs4OL Task C<br/>is-a pairs]) -. measures .-> TAX
  DRE([DialogRE<br/>relations in dialogue]) -. measures .-> POP
  RED([Re-DocRED<br/>relations in documents]) -. measures .-> POP
  RED -. measures .-> ER
  T2K([Text2KGBench<br/>ontology-driven triples]) -. measures .-> POP
  AUD([Fable audit<br/>on DialogRE and Re-DocRED]) -. measures .-> GR
```"""

PROTOCOL = """```mermaid
flowchart TD
  A[Pick benchmarks, verify licence and download source] --> B[Loaders and metric adapters]
  B --> C[Dev split: small fixed sample]
  C --> D{Weak result?}
  D -- yes --> E[Change prompts or algorithm] --> C
  D -- no --> F[Freeze configuration<br/>commit b833d36, code hash in every result file]
  F --> G[Test split, run once]
  G --> H[Fable audit of a sample]
  G --> I[Compare with published numbers]
  H --> J[This report]
  I --> J
```"""

EVIDENCE = """```mermaid
flowchart LR
  Q["quote: 'It was approved on Monday.'"] --> J1{Judge, quote only}
  J1 -- "who? what?" --> X[not entailed]
  C1["speaker: Agent (Dana Lee)"] --> E2
  C2["earlier: 'Your claim CL-204 for the roof...'"] --> E2
  C3["table header: Claim | Status | Date"] --> E2
  Q --> E2[cited evidence = context lines + quote]
  E2 --> J2{Judge, cited evidence}
  J2 --> OK[entailed]
```"""


def _refs_table(key: str, ours: dict[str, Any], label: str) -> list[str]:
    rows = [(label, ours["f1"], "zero-shot, no training on the benchmark", "this run")]
    rows += [(x["system"].replace("\n", " "), x["f1"], x["kind"], f"[{x['src']}]") for x in REFERENCES.get(key, [])]
    out = ["| System | F1 | Training | Source |", "| --- | --- | --- | --- |"]
    for n, f1, kind, src in sorted(rows, key=lambda r: -r[1]):
        b = "**" if src == "this run" else ""
        out.append(f"| {b}{n}{b} | {b}{f1:.3f}{b} | {kind} | {src} |")
    return out


def write_report(results: Path, out: Path) -> Path:
    data = load_results(results)
    runs = data["runs"]
    img = charts(data, out.parent / "img")
    test, dev = headline_rows(runs, "test"), headline_rows(runs, "dev")
    devk = {(r["bench"], r["setting"]): r for r in dev}
    any_run = next(iter(runs.values()))
    cfg = any_run["config"]
    L: list[str] = ["# Public benchmark evaluation", "",
                    "Generated by `ontosvc bench report` from the result files in `eval_results/bench/`. Do not edit by hand; edit "
                    "`eval_results/bench/notes.md` for the reading of the results and rerun the command.", "",
                    "No real customer data is available for this project, so the service is measured on public benchmarks with published "
                    "numbers from other systems, next to the synthetic known-answer set of [05-evaluation-report.md](05-evaluation-report.md). "
                    "Every number here comes from the same pipeline the service runs (`Discovery`, `Population`, grounding, verification, "
                    "entity resolution); the benchmark code only loads data, seeds a schema where the task gives one, and scores.", ""]
    L += ["## Results at a glance", "", "| Benchmark | Setting | Scored on | Precision | Recall | F1 (95% CI) | Dev F1 | Best published comparable | Sample |",
          "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in test:
        refs = REFERENCES.get(r["ref"], [])
        comp = [x for x in refs if x["kind"] != "supervised"] or refs
        best = max(comp, key=lambda x: x["f1"]) if comp else None
        ci = f" ({r['ci'][0]:.2f} to {r['ci'][1]:.2f})" if r["ci"] else ""
        d = devk.get((r["bench"], r["setting"]))
        L.append(f"| {TITLES[r['bench']]} | {r['setting'].replace('_', ' ')} | {r['what']} | {_f(r['p'])} | {_f(r['r'])} | **{_f(r['f1'])}**{ci} | "
                 f"{_f(d['f1']) if d else 'n/a'} | {f'{best_f1(best)} {best_name(best)}' if best else 'none verified'} | {r['n']} |")
    L += ["", "\"Best published comparable\" is the best published system that, like this service, was not trained on the benchmark's training set "
              "(zero-shot, few-shot, unsupervised or challenge entry). Supervised state of the art is shown in the charts and per-benchmark tables. "
              "Protocols differ in ways listed under each benchmark, so read the comparison as an order of magnitude, not a leaderboard rank.", ""]
    if "published" in img:
        L += [f"![This service against published numbers]({img['published']})", ""]
    if "pr" in img:
        L += [f"![Precision and recall per benchmark]({img['pr']})", ""]
    if data["notes"]:
        L += ["## Reading of the results", "", data["notes"], ""]

    L += ["## What each benchmark measures", "", MAPPING, "",
          "| Benchmark | Input | What the service is given | What is scored | Why it fits |", "| --- | --- | --- | --- | --- |",
          "| DialogRE | Multi-party dialogue transcripts (TV series) | The 36 relation types as a seeded ontology; in the standard setting also the argument pairs to classify | Relation triples between speakers and mentioned entities | Relations stated in conversation, with speakers, pronouns and nicknames. The closest public proxy for call transcripts. |",
          "| Re-DocRED | Wikipedia abstracts | 96 Wikidata relation types as a seeded ontology; optionally the entity list | Document-level relation triples | Facts spread over several sentences of a document, the Confluence-page case. |",
          "| Text2KGBench | Single sentences with a small ontology each | The ontology (classes and relations) | Triples that conform to the ontology, plus hallucination rates | Ontology-driven extraction is exactly the Population contract. |",
          "| LLMs4OL Task C | A flat list of type names | Nothing else | Parent-child (is-a) pairs | The taxonomy step of Discovery in isolation. |",
          "| Schema-Guided Dialogue | Customer and agent task dialogues | Nothing: no schema | Induced slots and their values against the hidden service schema | The whole job end to end: read conversations, induce a schema, fill it. |", "",
          "Not run: MultiWOZ (same task as Schema-Guided Dialogue, smaller schema), the OLLM Wikipedia and arXiv taxonomies (the taxonomy step is "
          "already covered by LLMs4OL, and they need thousands of types per run), and the TekGen half of Text2KGBench (its gold comes from distant "
          "supervision and misses facts that are plainly in the sentence, which punishes a correct extractor).", ""]

    L += ["## Protocol", "", PROTOCOL, "",
          f"- **Models.** Extraction and verification `{cfg['models']['extract']}` at effort `{cfg['effort']['extract']}` with {cfg['gleanings']} "
          f"gleaning pass; schema consolidation and taxonomy `{cfg['models']['taxonomy']}`; audit judge `{cfg['models']['judge']}`. No fine-tuning and no "
          "in-context examples from any benchmark.",
          "- **Dev and test.** All tuning used small fixed samples of each benchmark's dev split (for Schema-Guided Dialogue a dev service, for LLMs4OL "
          "one half of the public pairs). The test samples were run once, after the configuration was frozen in commit `b833d36`; each result file "
          "records the hash of the source tree it ran on.",
          "- **Samples.** To stay inside the budget some test sets are subsampled with a fixed seed (13). The sample size is in every table, and the "
          "F1 interval is a 1000-draw bootstrap over documents. A subsample is not the full leaderboard test set.",
          "- **Matching.** A predicted argument matches a gold entity when their normalised names are equal or one is an alias the benchmark lists. "
          "Inverse and symmetric relations are closed on both sides before counting, since the service stores one direction.",
          "- **Reproduce.** `ontosvc bench list`, then `ontosvc bench run <name> --split test --setting <setting>`, `ontosvc bench audit <result file>` and "
          "`ontosvc bench report`. Data is downloaded on first use into `~/.cache/ontosvc/bench` (or `ONTOSVC_BENCH_CACHE`) and is never committed.", ""]

    L += ["## Results per benchmark", ""]

    def get(name: str, setting: str) -> Any:
        return runs.get((name, setting, "test")) or runs.get((name, setting, "dev"))

    # DialogRE
    a, b = get("dialogre", "standard"), get("dialogre", "end_to_end")
    if a:
        L += ["### DialogRE", "",
              f"Standard setting (argument pairs given, as in the published protocol), {a['split']} split, {a['headline']['docs']} dialogues, "
              f"{a['scores']['n_gold']} gold relation instances.", ""]
        L += _refs_table("dialogre:standard", a["headline"], "This service")
        L += ["", "Differences from the published protocol: the published F1 scores each (pair, relation) decision including the `unanswerable` "
                  "class handling of the original scripts; here a pair without a predicted relation simply contributes no prediction. The GPT-3.5 rows "
                  "of [li2024] were measured on 100 sampled test dialogues.", ""]
        if b:
            L += [f"End-to-end setting (no pairs given; the service has to find the arguments itself): P {_f(b['headline']['p'])}, R {_f(b['headline']['r'])}, "
                  f"**F1 {_f(b['headline']['f1'])}** on {b['headline']['docs']} dialogues. No published number uses this setting. It is the one that matches "
                  "production, where nobody hands the service the pairs.", ""]
        if "dialogre" in img:
            L += [f"![DialogRE per relation]({img['dialogre']})", ""]
        errs = a["scores"].get("errors_sample", [])[:8]
        if errs:
            L += ["Sample of disagreements with the gold:", "", "| Dialogue | Pair | Gold | Predicted |", "| --- | --- | --- | --- |"]
            L += [f"| {e['doc']} | {e['x']} / {e['y']} | {', '.join(e['gold']) or 'none'} | {', '.join(e['pred']) or 'none'} |" for e in errs]
            L.append("")

    a, b = get("redocred", "entities_given"), get("redocred", "end_to_end")
    if a or b:
        L += ["### Re-DocRED", ""]
        if a:
            L += [f"Entities given (the published zero-shot protocol marks the entities in the text), {a['split']} split, {a['headline']['docs']} documents, "
                  f"{a['scores']['n_gold']} gold triples: P {_f(a['headline']['p'])}, R {_f(a['headline']['r'])}.", ""]
            L += _refs_table("redocred:entities_given", a["headline"], "This service")
            L.append("")
        if b:
            L += [f"End to end (raw text only): P {_f(b['headline']['p'])}, R {_f(b['headline']['r'])}, **F1 {_f(b['headline']['f1'])}** on {b['headline']['docs']} "
                  "documents. The nearest published end-to-end zero-shot numbers use a different protocol (5 unseen relation types, [genrdk]): ChatGPT 0.118 "
                  "and GenRDK 0.131 F1.", ""]
        r0 = a or b
        top = list(r0["scores"]["recall_per_relation"].items())[:12]
        L += ["Recall on the most frequent relations of the sample:", "", "| Relation | " + " | ".join(k for k, _ in top) + " |",
              "| --- | " + " | ".join("---" for _ in top) + " |", "| Recall | " + " | ".join(_f(v, 2) for _, v in top) + " |", "",
              "The gap to supervised systems is recall, and it is by design of the task rather than a defect that tuning would remove: Re-DocRED gold "
              "is the closure of everything that can be inferred (a village in a district is also annotated as in the province, the country, and "
              "with every inverse), while this service only records facts the text states and can quote. Supervised models learn that annotation "
              "convention from 3,000 training documents; every zero-shot system lands under 0.2.", ""]

    t = get("text2kg", "ontology_given")
    if t:
        h = t["headline"]
        L += ["### Text2KGBench (DBpedia-WebNLG)", "",
              f"{h['sentences']} test sentences over {len(t['scores'])} ontologies, {t['split']} split. The benchmark's own metrics:", "",
              "| System | Precision | Recall | F1 | Ontology conformance | Subject halluc. | Relation halluc. | Object halluc. |", "| --- | --- | --- | --- | --- | --- | --- | --- |",
              f"| **This service** | **{_f(h['p'], 2)}** | **{_f(h['r'], 2)}** | **{_f(h['f1'], 2)}** | {_f(h['ontology_conformance'], 2)} | {_f(h['subject_hallucination'], 2)} | "
              f"{_f(1 - h['ontology_conformance'], 2)} | {_f(h['object_hallucination'], 2)} |",
              "| Vicuna-13B, few-shot [text2kg] | 0.34 | 0.27 | 0.30 | 0.93 | 0.12 | 0.07 | 0.28 |",
              "| Alpaca-LoRA-13B, few-shot [text2kg] | 0.32 | 0.23 | 0.25 | 0.91 | 0.18 | 0.09 | 0.38 |", "",
              "The published baselines are small 2023 open models with retrieved in-context examples, so they are a floor, not state of the art; "
              "no stronger number on this exact split was verified. The hallucination columns are the part that carries over: every subject, "
              "relation and object the service emitted is in the sentence and the ontology, because grounding drops anything it cannot quote.", ""]
        if "text2kg" in img:
            L += [f"![Text2KGBench per ontology]({img['text2kg']})", ""]

    l4 = get("llms4ol", "types_given")
    if l4:
        L += ["### LLMs4OL 2025 Task C (taxonomy discovery)", "",
              "| Ontology | Types | Gold pairs | Precision | Recall | F1 | Agreement of the 3 samples | Challenge winner F1 (hidden test) |", "| --- | --- | --- | --- | --- | --- | --- | --- |"]
        for ont, v in l4["scores"].items():
            ref = REFERENCES[f"llms4ol:{ont}"][0]["f1"]
            L.append(f"| {ont} | {v['types']} | {v['n_gold']} | {_f(v['p'])} | {_f(v['r'])} | **{_f(v['f1'])}** | {_f(v.get('agreement'))} | {ref:.3f} [llms4ol] |")
        L += ["", "Two caveats, both important. First, the official test pairs are hidden on the challenge platform, so the public training pairs were "
                  "split in two by a hash of the child type: one half for tuning, the other half reported here. The types are therefore different from "
                  "the official test types and the numbers are not leaderboard entries. Second, schema.org is public and almost certainly in the "
                  "training data of every large model, so its score mostly shows recall of a known hierarchy; MatOnto is the more honest of the two.", ""]

    sg = get("sgd", "schema_induction")
    if sg:
        L += ["### Schema-Guided Dialogue (slot schema induction)", "",
              "Open-schema run: Discovery over the dialogues of one service with every proposal applied without review, then Population. "
              "An induced slot is a discovered property or class; it is aligned to the gold slot that most of its values belong to.", "",
              "| Service | Dialogues | Induced slots | Correct | Gold slots | Gold found | Slot P | Slot R | Slot F1 | Value P | Value R | Value F1 |",
              "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
        for svc, v in sg["scores"].items():
            s, val = v["slot"], v["value"]
            L.append(f"| {svc} | {v['dialogues']} | {s['induced']} | {s['correct']} | {s['gold']} | {s['gold_covered']} | {_f(s['p'])} | {_f(s['r'])} | **{_f(s['f1'])}** | "
                     f"{_f(val['p'])} | {_f(val['r'])} | **{_f(val['f1'])}** |")
        L += ["", "Published reference [gendsi], SGD validation split, all services at once, slots matched by embedding centroids: slot F1 0.845 "
                  "(GenDSI), 0.770 (USI), 0.922 (DSI, with 11,992 induced clusters for 82 gold slots); value F1 0.488, 0.475 and 0.462. That protocol "
                  "tolerates hundreds of redundant clusters, while this service induces about as many slots as the gold schema has, so the slot "
                  "numbers are not like for like. The value F1 is the more comparable figure.", ""]
        for svc, v in sg["scores"].items():
            L += [f"<details><summary>{svc}: induced ontology and mapping</summary>", "",
                  "Classes: " + ", ".join(f"{c['label']}" + (f" (under {c['parent']})" if c["parent"] else "") for c in v["ontology"]["classes"]) + ".", "",
                  "| Induced slot | Mapped to gold slot | Values | Matched |", "| --- | --- | --- | --- |"]
            L += [f"| {k} | {m['gold'] or 'none'} | {m['values']} | {m['matched']} |" for k, m in v["mapping"].items()]
            L += ["", "Gold slots not found: " + (", ".join(v["gold_missed"]) or "none") + ".", "", "</details>", ""]

    if data["audits"]:
        L += ["## Fable audit", "",
              f"A stronger model (`{next(iter(data['audits'].values()))['judge_model']}`) checked a fixed random sample of each relation benchmark's "
              "predictions, with two questions: is a prediction that the benchmark counted as wrong actually supported by the source, and is a "
              "prediction entailed by the evidence the service cited for it, reading nothing else.", ""]
        if "audit" in img:
            L += [f"![Judge audit]({img['audit']})", ""]
        L += ["| Benchmark | Counted wrong, judged supported by the source | Entailed by cited evidence alone |", "| --- | --- | --- |"]
        for (name, setting, split), a in sorted(data["audits"].items()):
            fp, ev = a["false_positives"], a["evidence"]
            L.append(f"| {TITLES[name]} {setting.replace('_', ' ')} ({split}) | {fp['supported_by_source']} of {fp['judged']} sampled "
                     f"(from {fp['population']} such predictions) | {ev['entailed_by_cited_evidence']} of {ev['judged']} sampled |")
        L += ["", "The first column bounds how much of the precision gap is annotation convention rather than invention: those predictions are in the "
                  "text but not in the gold. Samples are small, so treat the shares as rough.", ""]
        for (name, setting, split), a in sorted(data["audits"].items()):
            rows = [r for r in a["false_positives"]["rows"] if r["supported_by_source"]][:4]
            if rows:
                L += [f"Examples from {TITLES[name]} that the gold does not contain and the judge found supported:", ""]
                L += [f"- {r['fact'][0]} / {r['fact'][1]} / {r['fact'][2]}: {r['reason']}" for r in rows]
                L.append("")

    fx = data["fixes"]
    if fx:
        L += ["## The two known weaknesses", "", "Both were open from the previous live evaluation. Evidence that stands on its own is fixed; edge stability is not.", ""]
        if fx.get("stability"):
            L += ["### Edge stability across seeds", "",
                  "Discovery is run several times on the same corpus with different sampling seeds; the gate asks that the sets of classes and of "
                  "edges (property with domain and range, and is-a) overlap by at least 0.85 (Jaccard). Before, relation labels drifted between runs "
                  "(\"evaluating\" against \"is evaluating\", \"work at\" against \"work for\"). Two changes: the label of a consolidated property is now "
                  "chosen by a rule that does not depend on sampling order (among the wordings used at least half as often as the most frequent one: "
                  "fewest words, then shortest, then alphabetical), and edges are compared on the normalised predicate key that the rest of the "
                  "system already uses to decide that two labels are the same property.", ""]
            if "stability" in img:
                L += [f"![Stability before and after]({img['stability']})", ""]
            L += ["| Corpus | Edge before | Edge after | Class before | Class after | Gate |", "| --- | --- | --- | --- | --- | --- |"]
            for s in fx["stability"]:
                ok = "pass" if s["after"]["edge"] >= 0.85 else "**FAIL**"
                L.append(f"| {s['label']} | {_f(s['before']['edge'])} | {_f(s['after']['edge'])} | {_f(s['before']['class'])} | {_f(s['after']['class'])} | {ok} |")
            L += ["", fx.get("stability_note", ""), ""]
        if fx.get("evidence"):
            L += ["### Evidence that stands on its own", "",
                  "The judge reads only what a fact cites. A quote such as \"It was approved on Monday\" does not say who or what, and a table cell "
                  "does not carry its column header, so correct facts were being marked as not entailed. Each evidence record now stores context "
                  "lines next to the quote: the table header for table rows, the resolved speaker for transcript turns, and the nearest sentence "
                  "that names an argument the quote only refers to by pronoun. The workbench shows the context above the quote.", "", EVIDENCE, "",
                  "| Corpus | Judge acceptance before | After | Sample |", "| --- | --- | --- | --- |"]
            L += [f"| {e['label']} | {_f(e['before'])} | {_f(e['after'])} | {e.get('n', 'n/a')} |" for e in fx["evidence"]]
            L += ["", fx.get("evidence_note", ""), ""]

    L += ["## What changed in the algorithm because of the benchmarks", "",
          "| Change | Found on | Effect on dev |", "| --- | --- | --- |",
          "| Extraction effort raised from low to medium | DialogRE | F1 0.44 to 0.55 end to end; high gave no further gain |",
          "| Gleaning: a second pass that asks for facts the first pass missed, deduplicated | DialogRE, Re-DocRED | recall up 3 to 5 points at about 1.6 times the extraction cost |",
          "| Targeted extraction: a caller can pass entities or pairs of interest with a document | DialogRE standard | F1 0.55 to 0.69 when pairs are known |",
          "| Transcript rules: speaker labels, I and you, nicknames resolve to the participant | DialogRE | fewer facts dropped by grounding |",
          "| An unnamed case (a booking, an order, a claim) is an entity with its own properties | Schema-Guided Dialogue | slots such as date and party size attach to the reservation instead of being lost |",
          "| Grounding accepts an object that the quote refers to by pronoun or speaker label when the chunk names it | DialogRE | recall, with the name kept as cited context |",
          "| Taxonomy step: parents proposed for all types at once, 3-sample majority vote | LLMs4OL | first measurement of the step in isolation |",
          "| Request concurrency cap and more retries | all | no more 429 failures when several documents run in parallel |", ""]

    L += ["## Licences", "", "| Dataset | Licence | Consequence |", "| --- | --- | --- |"]
    L += [f"| {a} | {b} | {c} |" for a, b, c in LICENCES]
    L += ["", "No benchmark data is stored in the repository. Result files contain scores and short error samples only; full predictions stay in the "
              "untracked `runs/` directory.", ""]

    if "cost" in img:
        total = sum(r["usage"]["cost_usd"] for (_, _, sp), r in runs.items() if sp == "test")
        L += ["## Cost", "", f"![Cost per test run]({img['cost']})", "",
              f"The test runs cost ${total:.2f} in new model calls." + (f" {fx['spend_note']}" if fx and fx.get("spend_note") else ""), ""]

    L += ["## Limits", "",
          "- Test sets are subsampled where the full set would not fit the budget; intervals are wide for the smaller samples.",
          "- One run per benchmark. Run-to-run variance of the models is not measured here.",
          "- LLMs4OL numbers are on a held-out half of the public pairs, not the hidden official test set.",
          "- Public benchmarks may be in the training data of the models. DialogRE (a well-known TV series) and schema.org are the most exposed; "
          "Schema-Guided Dialogue and MatOnto the least.",
          "- None of these is customer support or insurance data. They show how the algorithm compares with published systems on neutral ground; "
          "the synthetic set remains the only place where the full five-tier gate list runs.", "",
          "## Sources", ""]
    L += [f"- [{k}] {v}" for k, v in SOURCES.items()]
    out.write_text("\n".join(L) + "\n", encoding="utf-8")
    return out


def best_f1(x: dict[str, Any]) -> str:
    return f"{x['f1']:.3f}"


def best_name(x: dict[str, Any]) -> str:
    return f"({x['system']}) [{x['src']}]".replace("\n", " ")
