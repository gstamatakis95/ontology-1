# Active learning for review

Reviewers have minutes, the agents produce thousands of facts. This change decides which unchecked fact a person sees next, and makes every accept, reject and edit change how sure the service is about the facts nobody has looked at yet. Nothing waits for it: facts are live the moment they are extracted, as before.

No model is called anywhere in this feature. Everything below was measured offline with a simulated reviewer on synthetic data, so read the numbers as "the mechanism works where there is something to learn", not as an accuracy claim about real transcripts.

## What changed for a reviewer

| Before | Now |
|---|---|
| The queue used a fixed formula: one minus the agents' confidence, impact, known trouble. A verdict removed one item and changed nothing else. | Each verdict re-scores every unchecked fact. Three rejections of one wording push the other facts with that wording to the top and lower their confidence everywhere in the workbench. |
| Confidence was whatever the pipeline said at extraction time. | Confidence on unchecked agent facts is recalculated from the review log. Reviewed facts keep the reviewer's verdict. |
| No way to see whether reviewing helps. | A Learning screen: how often the service foresaw the verdict, a trend against the untrained confidence, what it learned, how many wrong facts it thinks are left. |
| A fact card had no accept or reject button (it was two clicks in a menu). | Accept and Reject on every fact card. |

![The review queue after 15 verdicts](img/active/03-queue.png)

The first cards are facts worded "excludes". The demo team rejected ten of them, so the service now gives the remaining ones a 90% chance of being wrong (it started at 15%) and says why on the card.

![The Learning screen](img/active/01-learning.png)

## How it works

```mermaid
flowchart LR
  subgraph People
    V["Accept / Reject / Edit<br/>(any screen)"]
  end
  subgraph Service
    T[("review tags<br/>+ op log")]
    S["sync<br/>on the next read"]
    E[("learn_events<br/>what was believed<br/>before each verdict")]
    L["Learner<br/>Bayesian logistic model"]
    C[("assertions.confidence<br/>unchecked agent facts only")]
    Q["Review order<br/>fix + learn + known trouble<br/>+ spot checks"]
  end
  V --> T --> S
  S -- "1. score the new verdicts<br/>with the old model" --> E
  S -- "2. refit" --> L
  L -- "3. rewrite what moved by 0.02 or more" --> C
  L --> Q
  C --> Q
  Q -- "next facts to check" --> V
  E --> P["Learning screen"]
  L --> P
```

### The learner

A logistic model of "would a reviewer keep this fact", with a Gaussian prior, fitted by Newton steps (`active.py`, `Learner`). Its inputs:

- the pipeline signals the old calibrator used (stated confidence, verifier verdict, number of sources, pronoun, inferred type, table);
- whether the fact is hedged or denied, breaks an ontology rule, or conflicts with another fact;
- one effect per **property**, per **wording of a property** and per **class**, shrunk towards zero.

Before any verdict the model returns the out-of-the-box confidence exactly (the stated confidence has weight one, everything else zero). The group effects are what make it learn fast: the prior lets a single property or wording move a long way on a few verdicts, while the global terms are held tight, so three rejections of "excludes" sink "excludes" and leave "carries" alone.

The Laplace approximation gives the model's own doubt about each prediction. That doubt is used to order the queue, not to soften the confidence shown: the displayed number is the plain estimate, which measured better calibrated on the dev worlds.

### The review order

For each unchecked fact (`acquisition`):

| Part | Weight | What it is |
|---|---|---|
| Fix | 70% | chance the fact is wrong × how much hangs on it (facts about the same entity, log scale, with a floor of one half) |
| Learn | 20% | how much one verdict here is expected to shrink the model's uncertainty about the *other* unchecked facts |
| Known trouble | 10% | the same risk flags as before: a conflict, a broken rule, a single source |

The first 40 places are picked greedily, each pick treated as already answered, so the first page is not fifteen copies of one question. Entities, classes and properties keep the fixed formula; a property whose facts people keep rejecting gets extra risk and says so.

```mermaid
flowchart TB
  A["Unchecked fact"] --> B{"Every 5th place?"}
  B -- yes --> SC["Spot check:<br/>next fact in a fixed random order"]
  B -- no --> SCORE["score = 0.7 fix + 0.2 learn + 0.1 trouble"]
  SCORE --> G["take the best,<br/>update the model's uncertainty<br/>as if it were answered"]
  G --> B
```

### Spot checks, and why they are needed

A queue that only shows suspects only ever sees suspects. On the dev worlds the first version found many wrong facts and then became far too pessimistic about everything else: after reviewing 20% it overestimated the number of wrong facts left by about 20 per corpus, and its calibration error on unchecked facts was 0.10 against 0.04 for the untrained confidence.

Two things fixed it:

1. **Every fifth place in the queue is a fact drawn at random.** All agent facts sit in one fixed random order (a hash of the id). Spot checks work through it from the front.
2. **Facts picked because they looked suspicious get their own offset in the model.** The front of the random order, as far as every fact in it has a verdict, is a fair sample of everything. Verdicts outside that sample carry a "picked" term that predictions for unchecked facts do not carry, so the baseline is set by the fair sample and not by the suspects.

### What a verdict does

```mermaid
sequenceDiagram
  participant R as Reviewer
  participant API as Review API
  participant A as Active.sync
  participant DB as Store
  R->>API: Reject "HP-9399 excludes Liability"
  API->>DB: fact rejected, tag, block rule, example
  Note over API,DB: Returns at once. Nothing else waits.
  R->>API: next page of the queue
  API->>A: anything new?
  A->>DB: record what the model believed about this fact before the verdict
  A->>A: refit on all verdicts
  A->>DB: rewrite confidence of unchecked agent facts that moved by 0.02 or more
  API-->>R: re-ordered queue, "re-scored 15 unchecked facts"
```

- The refit happens on the next read of the queue or the Learning screen, not inside the write. It is skipped when nothing changed and while a request looks at a past point in time.
- Only unchecked, unlocked agent facts are re-scored. A reviewed fact is never touched.
- Confidence changes go through `Store.update`, so each is a version in the bitemporal log under the author `active-learning`.
- An edit counts as "the agents' version was wrong" for the learner, and the corrected fact is the person's.
- When many verdicts arrive at once they are taken in five at a time, each group scored by the model that had not seen it.

### What else a correction changes

Rejections and edits already left rules for the agents (blocked facts, corrected readings of a wording, examples for the extractor). One thing changed there: the examples shown to the extractor used to be the newest twenty, which after a review session are all about the same property. They are now taken round-robin over the properties people corrected (`pick_examples`, twelve at most). This only matters for the Claude backend and was not measured live.

## The Learning screen

![Top of the Learning screen after one more rejection](img/active/05-latest-verdict.png)

| Element | What it shows | How it is computed |
|---|---|---|
| Latest | the last verdict and which facts it moved | the last sync that took in a verdict |
| Verdicts the service saw coming | how often the confidence was on the right side of one half | each fact scored with the model *before* its verdict; the same facts with the untrained confidence for comparison |
| Wrong facts still unchecked | sum of (1 − confidence) over unchecked agent facts | an estimate, shown with the untrained estimate |
| Spot checks kept | the fair sample | the front of the random order |
| Trend | Brier score over the last 20 verdicts, learned against out of the box | from `learn_events`; hover for values, or open it as a table |
| Reliability | per confidence band, what was said against the share people kept | same events |
| What the reviews taught it | properties and wordings whose confidence moved, with the verdicts behind it | group effects of the model; "Look at them" opens the unchecked facts, and a wording with three or more rejections and no accept offers to reject the rest in one step |
| Passed on to the agents | rules created by review | the rules table |

The trend is honest about its limits on the page: the facts in it are the ones people chose to look at, mostly the queue's suspects, so they are harder than the average fact.

`ontosvc demo` now lets two of the demo team review the first 15 facts of the queue with the known answers of the synthetic corpus, so the screen opens with a history. The insurance corpus (`--domain insurance_claims`) shows the most, because the rule-based extractor misreads a few wordings there.

## Offline evaluation

`ontosvc eval-active` (results in `eval_results/active-test.json`). A world is one synthetic corpus read by the agents; the gold answers say which facts a careful reviewer would keep. A simulated reviewer answers ten facts at a time.

- **Natural worlds:** the rule-based extractor as it is. Mistakes are few (about 5% of facts) and systematic: a wording it always misreads.
- **Noisy worlds:** the same extractor behind a wrapper that corrupts facts on purpose (wrong object, wrong value, wrong status), nine times more often for a fifth of the wordings, while its stated confidence barely changes. This imitates a model that is confidently wrong in patches. **The pattern is planted by the benchmark**, so these worlds show that the learner finds structure when it exists, not how much structure real data has.

Settings were tuned on seeds 7 to 9. The gates below were written down before the test seeds (11 to 15) were run, and the test seeds were not used to change anything.

![Wrong facts found against share of facts reviewed](img/active/errors-found.png)

| After reviewing 20% of the facts | Natural (10 corpora, 151 wrong of 3,346) | Noisy (10 corpora, 661 wrong of 3,337) |
|---|---|---|
| Random | 20% found | 20% |
| Least confident first | 49% | 46% |
| Fixed queue (before) | 50% | 47% |
| **Active (this change)** | **88%** | **61%** |
| Active without the learn part | 86% | 61% |
| Learned confidence only | 84% | 60% |

![Confidence on unchecked facts after learning](img/active/confidence-after-learning.png)

| Gate | Value | Threshold | |
|---|---|---|---|
| A1 natural: wrong facts found at 20%, active over fixed queue | 1.77× | ≥ 1.5× | pass |
| A2 noisy: the same ratio | 1.29× | ≥ 1.1× | pass |
| A3 noisy: active minus least-confident-first, share found at 20% | +0.15 | ≥ 0 | pass |
| A4 noisy: calibration error (ECE) on facts still unchecked at 20% | 0.036 | ≤ 0.05 | pass |
| A5 noisy: that ECE is no worse than out of the box | 0.037 better | ≥ 0 | pass |
| A6 noisy: Brier score on unchecked facts, fixed queue minus active | 0.044 | > 0 | pass |
| A7 noisy: same random 20% reviewed, Brier of the other 80%, untrained minus learned | 0.064 | > 0 | pass |
| A8 noisy: error of the estimated count of wrong facts left, out of the box minus learned | 10.7 fewer | ≥ 0 | pass |

What the ablations say, plainly:

- Most of the gain comes from the **learned confidence**. Ranking by it alone finds almost as many wrong facts as the full score.
- The **learn part adds little** on these worlds (88% against 86%, 61% against 61%). It is kept at a small weight because it costs nothing and steers towards unexplored wordings, but this benchmark does not prove it earns its place.
- **Spot checks cost** about five points of wrong facts found on the dev worlds and are what keeps the confidence honest (see above).
- The numbers move by a point or two between runs: ids are random, and the spot-check order depends on them.

## Limits

- Evaluated on synthetic data with a simulated reviewer who is always right. Real reviewers disagree and make mistakes; nothing here models that.
- The learner knows properties, wordings and classes. A mistake pattern along another line (one speaker, one document, one kind of value) is invisible to it.
- One rejection moves a wording a long way (from 0.85 to about 0.45). That is what the dev worlds rewarded, and accepts move it back, but it is tuned on worlds where mistakes are patchy.
- The prior strengths and score weights are six numbers tuned on six dev corpora.
- The refit reads every agent fact on each change. Fine for thousands of facts, not for millions. The Learning routes read the database directly, not Elasticsearch.
- New facts get the old calibrator's confidence at extraction and the learned one at the next look at the queue or the Learning screen.
- With "Mine" or "Not assigned" selected, the learn part only considers the facts in that selection.
- The example selection for the Claude extractor was not tested live.

## Where things are

| | |
|---|---|
| `src/ontosvc/active.py` | learner, review order, sync, Learning overview, `GET /ui/learn`, demo seed |
| `src/ontosvc/team.py` | `work_queue(order="active" \| "classic")` calls the learner; `GET /ui/team/queue?order=` |
| `src/ontosvc/evals/active.py` | noisy extractor, worlds, simulated sessions, gates |
| `src/ontosvc/static/app/js/learn.js` | Learning screen, score and chips for the queue |
| `tests/test_active.py` | 9 tests, in pytest |
| `tests/ui/learning.js` | 28 browser checks (one depends on the state of the corpus), also takes the screenshots: `ontosvc demo --db sqlite:///learn.db --domain insurance_claims --port 8767`, then `NODE_PATH=$(npm root -g) node tests/ui/learning.js http://127.0.0.1:8767 shots` |
| `scripts/active_charts.py` | the two charts above |
| Tables | `learn_events`, `learn_state` (not versioned: one is a log, the other can be rebuilt) |
