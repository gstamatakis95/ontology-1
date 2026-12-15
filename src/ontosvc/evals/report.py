"""Evaluation report: Markdown with tables and charts, generated from results files."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

BLUE, ORANGE, INK, MUTE, GRID = "#257de0", "#f47230", "#191919", "#666666", "#e4e4e4"


def _fmt(v: Any) -> str:
    if v is None:
        return "n/a"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, float):
        return f"{v:.3f}".rstrip("0").rstrip(".") if abs(v) < 10 else f"{v:.1f}"
    return str(v)


def _mark(p: bool | None) -> str:
    return "n/a" if p is None else ("pass" if p else "**FAIL**")


def gates_table(res: dict[str, Any]) -> str:
    rows = ["| Gate | Tier | Type | Value | Threshold | Result |", "| --- | --- | --- | --- | --- | --- |"]
    for g in res["gates"]:
        rows.append(f"| {g['gate']} | {g['tier']} | {g['kind']} | {_fmt(g['value'])} | {g['op']} {_fmt(g['threshold'])} | {_mark(g['passed'])} |")
    return "\n".join(rows)


def summary_markdown(res: dict[str, Any]) -> str:
    s = res["summary"]
    head = (f"### {res['domain']} / {res['split']} / {res['pins']['backend']}\n\n"
            f"{s['gates_passed']} of {s['gates_total']} gates pass; hard gates {'all pass' if s['hard_gates_passed'] else 'FAIL'}."
            + (f" Failing: {', '.join(s['failed'])}." if s["failed"] else ""))
    return head + "\n\n" + gates_table(res)


def _tiers(res: dict[str, Any]) -> str:
    e, g, r = res["end_to_end"], res["gold_schema"], res["review_sim"]
    t1, t2, g2 = e["t1_schema"], e["t2_instances"], g["t2_instances"]
    out = ["**T1 schema (end-to-end, discovered from the train split, applied without review)**", "",
           "| Element | Strict P / R / F1 | Fuzzy P / R / F1 | Typed F1 | Predicted | Gold |", "| --- | --- | --- | --- | --- | --- |"]
    for k in ("class", "relation", "attribute"):
        s, f = t1[k]["strict"], t1[k]["fuzzy"]
        out.append(f"| {k} | {_fmt(s['p'])} / {_fmt(s['r'])} / {_fmt(s['f1'])} | {_fmt(f['p'])} / {_fmt(f['r'])} / {_fmt(f['f1'])} | "
                   f"{_fmt(t1[k].get('typed', {}).get('f1'))} | {f['n_pred']} | {f['n_gold']} |")
    tx = t1["taxonomy"]
    out += ["", f"Taxonomy: TF {_fmt(tx['tf'])}, TF' {_fmt(tx['tf_prime'])}, edge F1 {_fmt(tx['edge']['f1'])}, motif distance "
            f"{_fmt(tx['motif_distance'])}, depth error {_fmt(tx['depth_error'])}. Competency questions: coverage "
            f"{_fmt(e['competency']['coverage'])} over {e['competency']['n_questions']} bound questions, mean answer F1 "
            f"{_fmt(e['competency']['mean_answer_f1'])}, rewritable {_fmt(e['competency']['rewritable'])}. Structure: orphan rate "
            f"{_fmt(t1['structure']['orphan_rate'])}, redundant pairs {t1['structure']['redundant_pairs']}, synonym recall "
            f"{_fmt(t1['structure']['synonym_recall'])}.", "",
            "**T2 instances**", "", "| Setting | Triple P | R | F1 (95% CI) | Macro F1 | Relation F1 | Attribute F1 | Status accuracy |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for name, t in (("End-to-end", t2), ("Gold-schema", g2)):
        a = t["triples"]["all"]
        ci = f" ({_fmt(a['ci95'][0])} to {_fmt(a['ci95'][1])})" if a.get("ci95") else ""
        out.append(f"| {name} | {_fmt(a['p'])} | {_fmt(a['r'])} | {_fmt(a['f1'])}{ci} | {_fmt(a['macro_f1'])} | "
                   f"{_fmt(t['triples']['rel']['f1'])} | {_fmt(t['triples']['attr']['f1'])} | {_fmt(t['assertion_status']['accuracy'])} |")
    er, el, m = t2["entity_resolution"], t2.get("entity_linking", {}), t2["mentions"]
    out += ["", "By source type (end-to-end): " + ", ".join(f"{k} F1 {_fmt(v['all']['f1'])}" for k, v in t2["slices"].items()) + ".",
            f"Mentions: strict typed F1 {_fmt(m['strict_typed']['f1'])}, relaxed typed {_fmt(m['relaxed_typed']['f1'])}. "
            f"Entity resolution: B-cubed {_fmt(er['b_cubed']['f1'])}, MUC {_fmt(er['muc']['f1'])}, CEAF-e {_fmt(er['ceaf_e']['f1'])}, "
            f"CoNLL {_fmt(er['conll_f1'])}; false merges on high-stakes types {_fmt(er['false_merge_rate_high_stakes'])} "
            f"over {er['high_stakes_entities']} entities. Linking new mentions: in-KB F1 {_fmt(el.get('inkb', {}).get('f1'))}, "
            f"NIL precision {_fmt(el.get('nil', {}).get('p'))} (n={el.get('nil', {}).get('n_pred')}).", ""]
    gr, cf = t2["grounding"], t2["confidence"]
    out += [f"**T3 validity**: {e['t3_validity']['total']} violations end-to-end, {g['t3_validity']['total']} in the gold-schema setting "
            f"(native checks, lock replay and pySHACL).", "",
            f"**T4 grounding**: provenance precision {_fmt(gr['provenance_precision'])} over {gr['n_cited_spans']} cited spans; "
            f"hallucination rate {_fmt(gr['hallucination_rate'])} over {gr['n_facts']} facts {gr['hallucination_split'] or ''}; "
            f"{gr['unjudged_facts_unaligned_property']} facts of properties with no gold counterpart are not judged here.", "",
            f"**T5 human effort (oracle reviewer simulation)**: WEC@100 {_fmt(r['headline']['wec_at_100_with_review'])} with review against "
            f"{_fmt(r['headline']['wec_at_100_no_human'])} with no human; schema review cost {_fmt(r['headline']['wec_per_10_schema_ops'])} "
            f"per 10 proposed changes, {_fmt(r['headline']['schema_acceptance_rate'])} accepted unchanged; facts accepted unchanged "
            f"{_fmt(r['headline']['instance_acceptance_rate'])}; learning-curve slope {_fmt(r['headline']['learning_curve_slope'])} per batch; "
            f"repeat-error rate {_fmt(r['headline']['repeat_error_rate'])}; edit durability {_fmt(r['headline']['edit_durability'])}; "
            f"lock override proposals {r['headline']['lock_override_proposals']}, unrequested overrides "
            f"{r['headline']['unrequested_lock_overrides']}; schema churn {_fmt(r['headline']['schema_churn_half_to_full_corpus'])} when the corpus "
            f"doubles, {_fmt(r['headline']['schema_churn_after_review'])} after review. Calibration (ECE): {_fmt(cf['calibration']['ece'])} "
            f"before any review, {_fmt(r['headline']['ece_with_review'])} after the first reviewed batch. Precision of unflagged facts "
            f"{_fmt(cf['auto_commit']['precision'])} (n={cf['auto_commit']['n']}, Wilson lower bound {_fmt(cf['auto_commit']['wilson_lower_95'])}); "
            f"{_fmt(cf['available']['share_of_all_facts'])} of facts available with no human action "
            f"(precision {_fmt(cf['available']['precision'])}); {cf['review_queue']['flagged_but_available']} of those flagged for a look, "
            f"{cf['review_queue']['held']} held for a schema violation or a conflicting value. Seed stability: class Jaccard {_fmt(res['stability']['class_jaccard'])}, "
            f"edge Jaccard {_fmt(res['stability']['edge_jaccard'])}; on 85% subsamples {_fmt(res['stability']['subsample_class_jaccard'])} "
            f"and {_fmt(res['stability']['subsample_edge_jaccard'])} (reported, not gated)."]
    return "\n".join(out)


def _ablations(res: dict[str, Any]) -> str:
    ab = res.get("ablations")
    if not ab:
        return ""
    cols = ["class_f1", "relation_f1_typed", "attribute_f1", "triple_p", "triple_r", "triple_f1", "auto_commit_n", "auto_commit_precision",
            "review_queue_n", "cq_coverage"]
    rows = ["| Variant | " + " | ".join(c.replace("_", " ") for c in cols) + " |", "| --- |" + " --- |" * len(cols)]
    for name in ["baseline"] + [k for k in ab if k != "baseline"]:
        rows.append(f"| {name.replace('_', ' ')} | " + " | ".join(_fmt(ab[name][c]) for c in cols) + " |")
    return "\n".join(rows)


def _errors(res: dict[str, Any], n: int = 5) -> str:
    er = res["end_to_end"]["t2_instances"]["errors"]
    out = []
    for e in er["false_positive"][:n]:
        out.append(f"- extra: `{' | '.join(e['triple'])}` from \"{e['quote']}\" ({e['doc']})")
    for e in er["false_negative"][:n]:
        out.append(f"- missed: `{' | '.join(e['triple'])}` ({e['doc']})")
    return "\n".join(out) or "- none in the sample"


# ---- charts ------------------------------------------------------------------------------------

def _style(ax: Any) -> None:
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(GRID)
    ax.tick_params(colors=MUTE, length=0, labelsize=9)
    ax.set_axisbelow(True)


def charts(results: list[dict[str, Any]], img_dir: Path) -> dict[str, str]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    img_dir.mkdir(parents=True, exist_ok=True)
    plt.rcParams.update({"font.size": 10, "text.color": INK, "axes.labelcolor": MUTE, "figure.facecolor": "white",
                         "axes.titlesize": 11, "axes.titleweight": "bold", "axes.titlelocation": "left"})
    out: dict[str, str] = {}
    tag = lambda r: f"{r['domain'].split('_')[0]} / {r['split']}"  # noqa: E731

    # 1. floor metrics against their thresholds, one panel per results file
    keep = [g for g in results[0]["gates"] if g["kind"] == "floor" and g["op"] == ">=" and g["threshold"] <= 1]
    fig, axes = plt.subplots(1, len(results), figsize=(4.6 * len(results), 0.42 * len(keep) + 1.4), sharey=True, squeeze=False)
    for ax, r in zip(axes[0], results):
        gs = [g for g in r["gates"] if g["kind"] == "floor" and g["op"] == ">=" and g["threshold"] <= 1][::-1]
        ys = range(len(gs))
        vals = [g["value"] or 0 for g in gs]
        ax.barh(list(ys), vals, height=0.55, color=BLUE)
        for y, g, v in zip(ys, gs, vals):
            ax.plot([g["threshold"]] * 2, [y - 0.38, y + 0.38], color=INK, lw=2)
            ax.text(max(min(v, 1.0), g["threshold"]) + 0.02, y, _fmt(g["value"]) + ("" if g["passed"] else "  below floor"), va="center", fontsize=9, color=INK)
        ax.set_yticks(list(ys), [g["gate"].replace(", ", "\n", 1) if len(g["gate"]) > 34 else g["gate"] for g in gs])
        ax.set_xlim(0, 1.32)
        ax.set_xticks([0, 0.5, 1.0])
        ax.xaxis.grid(True, color=GRID)
        ax.set_title(tag(r))
        _style(ax)
    fig.suptitle("Floor gates: measured value (bar) against the threshold (black tick)", x=0.01, ha="left", fontsize=11, color=MUTE)
    fig.tight_layout()
    fig.savefig(img_dir / "eval-floors.png", dpi=160)
    plt.close(fig)
    out["floors"] = "eval-floors.png"

    # 2. triple F1 by setting
    fig, ax = plt.subplots(figsize=(1.9 * len(results) + 2, 3.4))
    xs = range(len(results))
    e2e = [r["end_to_end"]["t2_instances"]["triples"]["all"]["f1"] for r in results]
    gs_ = [r["gold_schema"]["t2_instances"]["triples"]["all"]["f1"] for r in results]
    w = 0.34
    for off, vals, col, lab in ((-w / 2 - 0.01, e2e, BLUE, "End-to-end (discovered schema)"), (w / 2 + 0.01, gs_, ORANGE, "Gold-schema")):
        ax.bar([x + off for x in xs], vals, width=w, color=col, label=lab)
        for x, v in zip(xs, vals):
            ax.text(x + off, v + 0.015, _fmt(v), ha="center", fontsize=9, color=INK)
    ax.set_xticks(list(xs), [tag(r) for r in results])
    ax.set_ylim(0, 1.15)
    ax.set_yticks([0, 0.5, 1.0])
    ax.yaxis.grid(True, color=GRID)
    ax.set_title("Strict triple F1 by setting")
    ax.legend(frameon=False, loc="upper center", bbox_to_anchor=(0.5, -0.12), ncol=2, fontsize=9)
    _style(ax)
    fig.tight_layout()
    fig.savefig(img_dir / "eval-triples.png", dpi=160)
    plt.close(fig)
    out["triples"] = "eval-triples.png"

    # 3. learning curve
    fig, axes = plt.subplots(1, len(results), figsize=(4.2 * len(results), 3.3), squeeze=False, sharey=True)
    for ax, r in zip(axes[0], results):
        for arm, col, lab in (("control", ORANGE, "no human"), ("treated", BLUE, "with review")):
            c = r["review_sim"]["arms"][arm]["curve"]
            ys = [b["wec_at_100"] or 0 for b in c]
            ax.plot(range(1, len(ys) + 1), ys, color=col, lw=2, marker="o", ms=6, mec="white", mew=1.5, label=lab)
            ax.text(len(ys) + 0.12, ys[-1], lab, color=INK, va="center", fontsize=9)
        ax.set_xlim(0.8, len(ys) + 1.6)
        ax.set_xticks(range(1, len(ys) + 1))
        ax.set_xlabel("document batch")
        ax.yaxis.grid(True, color=GRID)
        ax.set_title(tag(r))
        _style(ax)
    axes[0][0].set_ylabel("WEC@100 (lower is better)")
    fig.suptitle("Correction cost per 100 proposed facts, by batch", x=0.01, ha="left", fontsize=11, color=MUTE)
    fig.tight_layout()
    fig.savefig(img_dir / "eval-learning.png", dpi=160)
    plt.close(fig)
    out["learning"] = "eval-learning.png"

    # 4. reliability
    fig, axes = plt.subplots(1, len(results), figsize=(3.4 * len(results), 3.5), squeeze=False, sharey=True)
    for ax, r in zip(axes[0], results):
        ax.plot([0, 1], [0, 1], color=MUTE, lw=1, ls=(0, (4, 3)))
        for key, col, lab in (("control", ORANGE, "before review"), ("treated", BLUE, "after review")):
            bins = [b for b in r["review_sim"]["arms"][key]["calibration_after_first_batch"]["bins"] if b["n"]]
            ax.plot([b["confidence"] for b in bins], [b["accuracy"] for b in bins], color=col, lw=2, marker="o", ms=6, mec="white",
                    mew=1.5, label=lab)
        ax.set_xlim(0.3, 1.02)
        ax.set_ylim(0.3, 1.02)
        ax.set_xlabel("stated confidence")
        ax.grid(True, color=GRID)
        ax.set_title(tag(r))
        _style(ax)
    axes[0][0].set_ylabel("share accepted by the reviewer")
    axes[0][0].legend(frameon=False, fontsize=9, loc="lower right")
    fig.suptitle("Calibration: confidence against acceptance (dashed line is perfect)", x=0.01, ha="left", fontsize=11, color=MUTE)
    fig.tight_layout()
    fig.savefig(img_dir / "eval-calibration.png", dpi=160)
    plt.close(fig)
    out["calibration"] = "eval-calibration.png"
    return out


PREAMBLE = """# Evaluation report

Generated by `ontosvc report` from the files in `eval_results/`. Metric definitions and gate thresholds come from
[02-evaluation-criteria.md](02-evaluation-criteria.md); every threshold there is a starting guess.

## What these numbers are, and are not

- **Backend.** {backends}. The heuristic backend is the offline, rule-based implementation of the model steps. It has no
  domain vocabulary, but it reads English with patterns, so it is a floor for the pipeline, not a measurement of Claude.
  Results for the Claude backend appear here only when a results file for it exists.
- **Gold.** Layer 2 of the gold plan: synthetic known-answer sets, generated from a gold ontology and knowledge base with
  every mention and fact tagged. The text is produced from templates with noise (speaker pronouns, hedges, negated,
  hypothetical and requested statements, ASR-style name variants, outdated pages, small talk). It is far more regular
  than real calls, and the same author wrote the generator and the heuristic patterns. The scores therefore overstate
  what to expect on real data. The evaluation criteria make the real annotated set the release authority; that set does
  not exist yet.
- **Splits.** Both domains' train and test splits were run while iterating. `saas_support` was the development domain;
  `insurance_claims` was added after the first full pass, received no domain-specific patterns, and its failures
  motivated three generic changes (see the iteration log in [04-implementation.md](04-implementation.md)). The `holdout`
  split of both domains was not run until the final numbers reported here.
- **Tier 4** uses the gold spans as the entailment oracle, which is exact on synthetic data. On real data it needs the
  judge model (the Claude backend exposes `judge_entailment`, configured for Claude Fable 5.2).
- **Tier 5** comes from a simulated reviewer that knows the gold answer and uses the real review API. It measures edit
  cost and durability, not minutes of human time.

```mermaid
flowchart LR
  G[Gold set<br/>ontology, KB, tagged documents] --> I[Ingest train and eval documents]
  I --> D[Discovery on train]
  D --> A{{Setting}}
  A -- end-to-end --> AA[Schema applied at once, nobody reviews]
  A -- gold-schema --> GS[Seed the gold ontology]
  A -- review simulation --> OR[First batch populated, then an oracle reviewer<br/>corrects the live schema and the facts]
  AA --> P[Population on train, then eval split]
  GS --> P
  OR --> P
  P --> AL[Alignment<br/>lexical + extensional, Hungarian]
  AL --> T1[T1 schema]
  AL --> T2[T2 instances]
  P --> T3[T3 validity]
  AL --> T4[T4 grounding]
  OR --> T5[T5 effort, durability, churn]
  T1 & T2 & T3 & T4 & T5 --> GT[Release gates]
```

## Headline

{headline}

![Floor gates]({img}/eval-floors.png)

![Triple F1]({img}/eval-triples.png)

![Learning curve]({img}/eval-learning.png)

![Calibration]({img}/eval-calibration.png)
"""


def write_report(results_dir: str | Path, out: str | Path) -> Path:
    results_dir, out = Path(results_dir), Path(out)
    files = sorted(results_dir.glob("*.json"))
    results = [json.loads(p.read_text()) for p in files]
    if not results:
        raise FileNotFoundError(f"no results files in {results_dir}")
    order = {"test": 0, "holdout": 1}
    results.sort(key=lambda r: (r["pins"]["backend"], r["domain"] != "saas_support", order.get(r["split"], 2)))
    primary = [r for r in results if r["pins"]["backend"] == results[0]["pins"]["backend"]]
    img_dir = out.parent / "img"
    charts(primary, img_dir)
    head = ["| Domain | Split | Backend | Gates passed | Hard gates | Failing gates |", "| --- | --- | --- | --- | --- | --- |"]
    for r in results:
        s = r["summary"]
        head.append(f"| {r['domain']} | {r['split']} | {r['pins']['backend']} | {s['gates_passed']} of {s['gates_total']} | "
                    f"{'pass' if s['hard_gates_passed'] else '**FAIL**'} | {', '.join(s['failed']) or 'none'} |")
    parts = [PREAMBLE.format(backends=", ".join(sorted({r["pins"]["backend"] for r in results})), headline="\n".join(head), img="img")]
    for r in results:
        p = r["pins"]
        parts += [f"## {r['domain']}, {r['split']} split, {p['backend']}", "",
                  f"Pins: gold `{p['gold_version']}`, pipeline `{p['pipeline_version']}`, embedder `{p['embedder']}`, alignment "
                  f"θ={p['theta']} α={p['alpha']}, commit threshold {p['commit_threshold']}, seed {p['seed']}, "
                  f"{r['end_to_end']['counts']['train_docs']} train and {r['end_to_end']['counts']['eval_docs']} evaluation documents, "
                  f"runtime {r['summary']['seconds']} s, model spend ${_fmt((r['summary'].get('usage') or {}).get('cost_usd', 0.0))}.", "",
                  gates_table(r), "", _tiers(r), ""]
        if r.get("ablations"):
            parts += ["**Ablations (end-to-end)**", "", _ablations(r), "",
                      "Single pass: discovery reads the corpus once instead of re-reading with the type words it learned. Low "
                      "support: a property is proposed from 2 pairs in 1 document instead of 3 pairs in 2. Commit threshold: the "
                      "confidence above which a fact commits without review.", ""]
        parts += ["**Error sample (end-to-end)**", "", _errors(r), ""]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(parts), encoding="utf-8")
    return out
