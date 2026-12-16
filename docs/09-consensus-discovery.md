# Consensus discovery: a schema that does not change between runs

16 December 2026. This document describes why two discovery runs over the same documents used to give different schemas, the change that fixed it, and how the fix was measured. The code is `src/ontosvc/consensus.py` and `Discovery._consensus` in `src/ontosvc/discovery.py`. The numbers come from `eval_results/` and can be redrawn with `python scripts/stability_figures.py`.

## Result

| | SaaS support, before | SaaS support, after | Insurance claims, before | Insurance claims, after | Floor |
| --- | --- | --- | --- | --- | --- |
| Edge stability (gate value) | 0.55 | **0.93** | 0.65 | **0.87** | 0.85 |
| Edge stability, plain three runs | 0.55 | 0.93 | 0.65 | 0.87 | |
| Class stability (gate value) | 0.83 | **0.92** | 0.91 | **0.95** | 0.85 |
| Schema churn per run | 0.065 | **0** | 0 | 0 | 0.02 |
| Class F1 | 0.88 | 0.94 | 0.96 | 0.96 | 0.70 |
| Taxonomy F1 | 0.89 | 1.00 | 1.00 | 1.00 | 0.60 |
| Typed relation F1 | 0.86 | 0.80 | 0.93 | 0.93 | 0.55 |
| Competency-question coverage | 0.77 | 0.77 | 0.89 | 0.89 | 0.80 |
| Gates passed, test split | 17 of 21 | **20 of 21** | 20 of 21 | **21 of 21** | |
| Gates passed, holdout split | 17 of 21 | **20 of 21** | 20 of 21 | **21 of 21** | |

All hard gates pass in every run. The one gate still failing is competency-question coverage on SaaS support, which this work did not move (see [What is not fixed](#what-is-not-fixed)).

![Schema gates before and after](img/stability-gates.png)

## The problem

Open extraction is sampled from a language model. Ask it twice about the same sentence and it says "contact" once and "person" once, "raised a ticket" once and "opened a ticket" once. One extraction of the corpus, cleaned up into a schema, is therefore one draw from a distribution of schemas. The earlier diagnosis (in [07-public-benchmarks.md](07-public-benchmarks.md)) showed that the variance is born in the extraction sample (edge overlap 0.46 when only the extraction is resampled) and much less in the consolidation (0.84).

```mermaid
flowchart LR
  D[Same 45 documents] --> E1[Extraction sample A]
  D --> E2[Extraction sample B]
  E1 --> C1[Consolidate, cluster] --> S1["Schema A<br/>contact works at account<br/>account raised ticket"]
  E2 --> C2[Consolidate, cluster] --> S2["Schema B<br/>person works for account<br/>ticket opened by account"]
  S1 -. "edge Jaccard 0.55 to 0.65" .- S2
```

The unstable edges fell into five groups, and each needed its own answer:

| What differed between runs | Example | Answer |
| --- | --- | --- |
| The wording chosen as label | `works at` or `works for` | Pool the wording counts of all readings, then apply one rule |
| The direction | `account opened ticket` or `ticket opened by account` | The direction most pooled uses read in |
| The domain or range | `job title` on `contact` or on `person` | Pool the observed types; a type on three fifths of the subjects is the domain |
| Whether a borderline element exists | `outage` as a class, `vendor`, a `role` attribute | Majority vote of the readings |
| Leaks of type statements | a property `is a` from account to feature | "X is a Y" is never a property |

## The change

Discovery with the Claude backend now makes three complete, independent readings of the corpus and merges them. Each reading has its own extraction sample and its own sample of the two consolidation passes. Before, one reading asked each consolidation pass three times and voted inside the reading. The three Opus consolidation samples are now spread over three readings instead, so the vote covers the extraction variance too, and the only added model cost is two more cheap extraction passes.

```mermaid
flowchart TB
  D[Documents] --> X1[Reading 1<br/>extract, consolidate, cluster]
  D --> X2[Reading 2<br/>extract, consolidate, cluster]
  D --> X3[Reading 3<br/>extract, consolidate, cluster]
  X1 --> A
  X2 --> A
  X3 --> A
  subgraph M[consensus.merge, no model call]
    A[1. Align<br/>classes by label, type words and shared instances<br/>properties by shared subject and object pairs, either direction]
    A --> V[2. Vote<br/>keep what a majority of readings contain]
    V --> R[3. Decide<br/>label, direction, parent, domain, range, datatype<br/>on pooled counts with fixed tie breaks]
  end
  R --> O[One change set, applied at once<br/>humans correct afterwards]
```

### Align

The readings saw the same documents, so they name the same entities. Two properties that connect the same (subject, object) pairs are the same property whatever each reading called it, and if one connects the reversed pairs it is the inverse wording. Alignment therefore needs no model call and no string similarity: `works at` in reading 1 and `works for` in reading 2 match because they hold between the same contacts and accounts. Classes align by label, by shared type words and by shared instances. A group never holds two elements of one reading, because that reading judged them different.

### Vote

```mermaid
flowchart TD
  G[A class found in some readings] --> Q1{In a majority<br/>of readings?}
  Q1 -- yes --> K[Keep]
  Q1 -- no --> Q2{Do the sources define the term<br/>in a quoted glossary sentence?}
  Q2 -- yes --> K
  Q2 -- no --> Q3{Is it a kind of its parent in some readings<br/>and another name for that parent in the rest?}
  Q3 -- yes --> K
  Q3 -- no --> X[Drop, recorded in the run's consensus report]
  K --> Q4{Are most of its instances, in other readings,<br/>instances of classes that already share a parent?}
  Q4 -- yes --> F[Fold into that parent as an alias]
  Q4 -- no --> C[Class of its own]
```

- **Majority.** A property or class that one reading of three found is dropped. In the SaaS run this removed `has type` on account and a stray `plan` attribute; on insurance a `document` class and a `name` attribute.
- **Stated knowledge needs one reading.** "A party is ..." in a glossary is a fact of the sources. If one reading quoted it, the class is kept. The insurance class `party` was found by six of nine readings and is in the gold schema.
- **The distinction wins over the merge.** Five of nine SaaS readings kept `outage` as a kind of `issue`; four folded the word into `issue`. A reading that keeps two words apart has seen a difference, so `outage` stays a class. It is a gold class.
- **A generic class beside its role classes is folded.** One reading types a caller `person` where another types the same caller `policyholder`. Only the union of readings shows that nearly every `person` is elsewhere a `policyholder` or an `adjuster`, which already share the parent `party`. `person` then becomes an alias of `party`. This rule was added after the first full evaluation: without it `person` sat beside `policyholder` in every run, facts about people typed `person` were held as type conflicts, and insurance question coverage fell from 0.89 to 0.58. With it the run is back at 0.89 and passes all 21 gates.

### Decide

Every remaining choice is made on the counts of all readings pooled, with tie breaks that do not depend on sampling.

| Choice | Rule |
| --- | --- |
| Direction | The direction most pooled uses read in |
| Label | Among sentence wordings used at least half as often as the most used one, the shortest, then alphabetical. A wording that is a class name (a column header) is skipped when another exists |
| Parent | Each reading votes for the direct parent it gave. A reading can only vote for a parent it knows, so the share is taken among the readings that have both classes |
| Domain, range | The type seen on at least three fifths of the pooled subjects (objects); otherwise the lowest common ancestor of the types above one tenth |
| Datatype, enum | The pooled datatype; an enum only when the values a majority of readings saw are few and repeated |
| Literal or entity | A text attribute whose values are the object names of a relation on the same class is folded into that relation (`plan` as text beside `subscribes to` a plan) |

For the SaaS relation between contacts and accounts the pooled counts were `works at` 61, `works for` 58, `employed by` 16. Single readings picked `works at` twice and `works for` once, so a vote between readings flips with the sample. On pooled counts both pass the half rule every time and the shorter one wins every time.

Two smaller changes make the readings themselves more alike: the example sentence and the evidence shown to the consolidation model no longer depend on document order, and "is a" statements are no longer candidate properties.

## How it was measured

### A less noisy stability number

The gate compared three runs, which is three pairs. The same code measured twice gave 0.53 and 0.82, so the number could not tell a fix from luck. The three gate runs of consensus discovery contain nine readings, and those are exchangeable samples of one corpus. Any three of them form a run that could have happened, and any two disjoint triples form a pair of runs.

```mermaid
flowchart LR
  subgraph G[Three gate runs, nine readings]
    r1((1)) --- r2((2)) --- r3((3)) --- r4((4)) --- r5((5)) --- r6((6)) --- r7((7)) --- r8((8)) --- r9((9))
  end
  G --> P["Pairs of disjoint triples<br/>for example {1,5,9} against {2,4,7}<br/>840 exist, 400 are drawn"]
  P --> S[Schema of each triple<br/>same merge and ops as a real run]
  S --> J[Mean Jaccard over the pairs = gate value<br/>10th percentile and minimum reported beside it]
```

The mean over 400 pairs estimates the same quantity as the three-run number, the expected agreement of two independent runs, from the same model calls. The gate now reads this mean when the backend makes several readings. The plain three-run number is still computed and reported (`stability_edge_3_runs`), and it also passes on both domains: 0.93 and 0.87. The definition is in [02-evaluation-criteria.md](02-evaluation-criteria.md).

The same replay also made the work affordable. Every merge rule in this document was developed by replaying saved readings with no model call, instead of paying about $4 for each three-run measurement.

### Stability by number of readings

![Stability by number of readings](img/stability-by-readings.png)

One reading through the new decision rules agrees with another at 0.75 (SaaS) and 0.65 (insurance); the same readings turned into schemas by the previous rules agreed at 0.59 and 0.61. So the rules alone help, and voting does the rest. Three readings is where the curve flattens: a fourth adds 0.00 and 0.01 for a third more extraction and consolidation cost, so three stays the default (`ONTOSVC_DISCOVERY_VIEWS`).

| Readings per run | SaaS edges | SaaS classes | Insurance edges | Insurance classes |
| --- | --- | --- | --- | --- |
| 1 | 0.75 | 0.87 | 0.65 | 0.87 |
| 2 | 0.86 | 0.88 | 0.84 | 0.93 |
| 3 (default) | 0.93 | 0.92 | 0.87 | 0.95 |
| 4 | 0.93 | 0.89 | 0.89 | 0.95 |

For three readings the 10th percentile of the edge value over the pairs is 0.86 on SaaS and 0.81 on insurance, and the minimum 0.77 and 0.68. An unlucky pair of insurance runs can still land under the floor.

### Where the edges went

A stable schema has every edge either in nearly all possible runs or in none. With one reading, 23 of 42 SaaS edges and 30 of 45 insurance edges were present in between 5% and 95% of runs. With three readings it is 6 of 32 and 8 of 35.

![How often each edge is present](img/stability-presence.png)

The edges still in the middle on insurance are a `role` attribute of adjusters (in 58% of runs), `excludes` between policy and coverage (40%), a `type` attribute of claims (45%) and `organization` under `party` (33%). Each is found by about half the single readings, and no vote of three can settle a coin flip. On SaaS it is the datatype of `job title` and whether `vendor` is its own class.

### Cost

![Cost of one discovery](img/stability-cost.png)

One discovery over 45 documents costs $1.42 instead of $1.11 with nothing cached, 28% more. Extraction triples but runs on Haiku. The Opus consolidation, which is two thirds of the bill, costs the same because its three samples were already being paid for. Wall time for one discovery went from about 4.5 minutes to between 6 and 8.

## What is not fixed

- **Competency-question coverage on SaaS support is still 0.77** (floor 0.80). The gold relations `concerns` (ticket to issue) and `owns` (team to feature) and the attribute `opened on` are in none of the nine readings as a supported property: they have too few facts in the training documents to pass the evidence threshold. Voting cannot add what no reading has. This miss predates the public-benchmark changes.
- **Typed relation F1 on SaaS went from 0.86 to 0.80.** Nine gold relations are still matched; one is now matched with a domain or range that differs from gold. The floor is 0.55.
- **Insurance edge stability is over the floor by 0.02.** See the percentile above.
- **The rules were developed and measured on the same nine readings per domain.** No model call was spent on a fresh set of samples to confirm the numbers. The first measurement on insurance, made before any rule had seen insurance data, gave 0.75 over three runs against 0.65 before; the rest of the gain to 0.87 came from rules written while looking at both domains. None of the rules uses gold labels: stability is measured without them.
- **Holdout splits.** Both were rerun with the same code after the rules were frozen: SaaS support passes 20 of 21 gates (was 17; competency-question coverage still misses) and insurance claims 21 of 21 (was 20). Discovery reads the same training documents for both splits, so the stability values are the same as on the test split; what the holdout adds is that the facts, calibration and review gates hold on documents the rules never saw.
- **Public benchmarks were not rerun.** DialogRE, Re-DocRED and Text2KGBench use extraction only and are unaffected. Schema-Guided Dialogue and LLMs4OL go through discovery, so their numbers in [07-public-benchmarks.md](07-public-benchmarks.md) are those of the single-reading code.
- **The 85% subsample stability** (reported, not gated) was not rerun; it needs three more discoveries per domain. `ontosvc eval --no-subsample` skips it.

## What was considered and not built

- **A second extraction pass against the draft schema.** A pass that re-reads the documents with the draft schema in hand makes the vocabulary converge on the draft, whatever the draft says. It removes variance inside a run and keeps the variance between runs, which is the one the gate measures, so it would have reinforced each run's accidents. The same mechanism already exists where it is useful: once a schema is live, later documents are extracted against it, and a rediscovery over the full corpus now touches no existing element (churn 0).
- **Pooling extraction samples before one consolidation.** Tried in the previous round without improvement (0.43). Pooling without a vote lets every sample's noise through; the union of three vocabularies has more borderline words than one.
- **More than three readings.** Measured above from saved readings: no gain worth the cost.

## Reproducing

```bash
# three gate runs of one domain, readings saved under runs/stab/ (about $4 with nothing cached)
for i in 0 1 2; do python scripts/stab_lab.py saas_support $i c$i; done
# stability by number of readings and presence of each edge, no model call
python scripts/consensus_resample.py saas_support eval_results/stability/saas_support-resample.json c0 c1 c2
# the full gates
ontosvc eval --domain saas_support --split test --backend claude --no-ablations --no-subsample
python scripts/stability_figures.py
```

Spend for this work: $27.21 (ledger `.ontosvc-stab/spend.json`). All live runs of the project so far: $96.33 of the $100 cap (`eval_results/meta/spend.json`).
