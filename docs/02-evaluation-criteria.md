# Ontology extraction: formal evaluation criteria

> **Change of 15 December 2026 (after this snapshot).** Review no longer gates anything: schema changes and facts are available at once and people correct them afterwards. Two gates were added to match, and one was renamed. "Auto-commit precision" is now "precision of unflagged facts" (same threshold). New: at least 95% of facts available with no human action, and precision of all available facts before any review at least 0.90. Both are starting guesses like the rest. See [04-implementation.md](04-implementation.md).

Dec 15, 2026 · @George Stamatakis

## Summary

A release of the extractor is accepted only if it passes five evaluation tiers against a versioned gold set: schema quality, instance quality, logical validity, grounding, and human correction effort. Tiers 1, 2 and 4 are scored as precision, recall and F1 under an explicit alignment; tier 3 is a set of hard invariants that must hold at 100%; tier 5 measures what the product actually sells, which is how little a human has to fix.

| Tier | What it answers | Headline metric | Gate type |
| --- | --- | --- | --- |
| T1 Schema | Did we discover the right classes, relations, attributes and hierarchy? | Aligned class F1, relation F1, taxonomic F1 (Dellschaft-Staab TF) | Regression vs last release and absolute floor |
| T2 Instances | Did we extract the right entities, facts and attribute values? | Strict and relaxed triple F1, entity linking F1 | Regression and floor |
| T3 Validity | Is the output a legal ontology and KB? | Violation counts (OWL reasoner, SHACL) | Hard: zero violations |
| T4 Grounding | Is every fact backed by a source span? | Provenance precision, hallucination rate | Hard floor |
| T5 Human effort | How much does a reviewer have to change? | Edit distance per 100 facts, minutes per document, acceptance rate | Product SLO |

```mermaid
flowchart LR
  P["Pipeline build"] --> H["Eval harness<br/>pinned gold, embedder, judge, seeds"]
  G[("Gold sets<br/>public, synthetic, real")] --> H
  H --> AL["Alignment m<br/>strict, fuzzy, continuous"]
  AL --> T1["T1 Schema<br/>class, relation, taxonomic F1"]
  AL --> T2["T2 Instances<br/>triple F1, B-cubed, linking"]
  H --> T3["T3 Validity<br/>OWL profile, SHACL, locks"]
  H --> T4["T4 Grounding<br/>provenance precision"]
  RL[("Review log")] --> T5["T5 Human effort<br/>WEC@100, ECE, churn"]
  T1 --> GATE{"Release gates"}
  T2 --> GATE
  T3 -- "hard: 0 violations" --> GATE
  T4 -- "hard floor" --> GATE
  T5 --> GATE
  GATE -- "all pass, no significant regression" --> SHIP["Ship"]
  GATE -- "any fail" --> BLOCK["Block release"]
```

Scope: inputs are customer call transcripts (speaker-turned, ASR noise) and Confluence-style pages. Outputs are an OWL 2 / RDFS schema plus an instance graph, each fact carrying provenance. Numbers marked *(guess)* in this doc are starting thresholds to calibrate on the first gold set, not commitments.

## Formal setup

Every metric below is defined on a predicted artefact and a gold artefact after an explicit, logged alignment step, so scores are reproducible and diffable.

**Ontology.** An ontology is a tuple O = (C, R, A, H, Ax, L) where C is the set of classes, R the object properties with domain and range, A the datatype attributes with domain and datatype, H ⊆ C × C the subclass relation (a DAG), Ax the axioms (disjointness, cardinality, functional, inverse), and L a labelling function giving each element a preferred label, synonyms and a definition.

**Knowledge base.** An instance graph K = (E, T, V, P) where E is the set of entities with types τ(e) ⊆ C, T ⊆ E × R × E the relation triples, V ⊆ E × A × Literal the attribute triples, and P maps every triple to a set of provenance spans (document id, character or turn offsets).

**Alignment.** Schema elements of the prediction O' and gold O\* are aligned by a one-to-one map m: C' → C\* ∪ {⊥}. The same construction gives one-to-one maps for relations and attributes, and m denotes all three. Similarity between two elements is

```math
\mathrm{sim}(x, y) = \alpha \cdot \cos(\phi(L(x)), \phi(L(y))) + (1-\alpha) \cdot \mathrm{Jaccard}(\mathrm{ext}(x), \mathrm{ext}(y))
```

where φ is a frozen sentence embedder (pinned version), ext(x) is the set of gold-linked instances typed with x (for a relation, the gold-linked subject and object pairs it connects), with predicted entities linked to gold entities by mention-span overlap alone, independently of their types, and α = 0.5 *(guess)*. The map m is the maximum-weight bipartite matching (Hungarian algorithm) over pairs with sim ≥ θ. Three matching regimes are always reported side by side:

| Regime | Match rule | Purpose |
| --- | --- | --- |
| Strict | Normalised label equality (lowercase, lemma, singular) | Sanity check, catches embedder drift |
| Fuzzy | sim ≥ θ, θ calibrated so that human-judged equivalences on a 200-pair dev set reach 95% precision | Main reported number |
| Continuous | Hungarian matching, each matched pair contributes sim instead of 1 | Rewards near-misses smoothly, used for model selection |

The extensional term in sim matters: two classes called "Account" and "Customer account" with the same instances are the same class, while two classes both called "Plan" with disjoint instances (pricing plan vs project plan) are not. The alignment itself is stored as an artefact, and a 5% sample is human-audited per release *(guess on rate)*.

## T1 Schema quality

Schema quality is scored as aligned precision, recall and F1 per element type, plus taxonomic F1 for the hierarchy and a structural distance, all under the fuzzy alignment m.

**Element-level P/R/F1.** For each element type X ∈ {C, R, A}:

```math
P_X = \frac{|\{x' \in X' : m(x') \neq \bot\}|}{|X'|} \qquad R_X = \frac{|\{x^* \in X^* : m^{-1}(x^*) \neq \bot\}|}{|X^*|} \qquad F_X = \frac{2 P_X R_X}{P_X + R_X}
```

A relation or attribute only counts as matched if its name aligns AND its domain and range align under m (typed match). Report untyped match too, so the gap shows how often we find the right verb but attach it to the wrong classes.

**Taxonomic F1.** Following Dellschaft and Staab, compare the hierarchies through the common semantic cotopy. Let M be the set of matched pairs (c', c\*) with m(c') = c\*. The common semantic cotopy csc(c', H') is the set of matched classes, other than c' itself, that are ancestors or descendants of c' in the transitive closure of H'; csc(c\*, H\*) is defined the same way on the gold side. For a matched pair:

```math
\mathrm{tp}(c', c^*) = \frac{|m(\mathrm{csc}(c', H')) \cap \mathrm{csc}(c^*, H^*)|}{|\mathrm{csc}(c', H')|} \qquad \mathrm{tr}(c', c^*) = \frac{|m(\mathrm{csc}(c', H')) \cap \mathrm{csc}(c^*, H^*)|}{|\mathrm{csc}(c^*, H^*)|}
```

A ratio with an empty denominator is set to 1. TP and TR are the means of tp and tr over M, and TF is their harmonic mean:

```math
TP = \frac{1}{|M|}\sum_{(c',c^*) \in M} \mathrm{tp}(c', c^*) \qquad TR = \frac{1}{|M|}\sum_{(c',c^*) \in M} \mathrm{tr}(c', c^*) \qquad TF = \frac{2\,TP\,TR}{TP + TR}
```

TF only sees matched classes, so a tiny but well-placed hierarchy can score high. Always report it next to class recall, together with their harmonic mean TF' (Dellschaft and Staab's combined measure). Also report edge-level F1 over H after mapping (an edge counts if both endpoints match and the direction is right).

**Structural metrics.** These catch shapes that F1 misses:

| Metric | Definition | Why |
| --- | --- | --- |
| Motif distance | Total variation distance between 3-node motif distributions of H' and H\* (Lo et al. 2024) | Flat vs deep vs tangled hierarchies |
| Depth and branching error | abs(mean depth' − mean depth\*), same for mean branching factor | Over-splitting or over-merging |
| Orphan rate | Share of classes with no superclass other than the root and no instances | Junk classes |
| Redundancy | Share of class pairs with sim ≥ θ inside O' itself | Duplicate concepts ("Customer", "Client") |
| Multi-parent rate | Share of classes with more than one superclass | Usually a sign of confusion in business domains |

**Lexical metrics.** Label quality matters because humans review by label. Report label exact match on matched pairs, synonym recall (gold synonyms captured as altLabels), and definition quality as a judged score: an LLM judge with a fixed rubric (correct, specific, non-circular, 1 to 3 each), calibrated against human ratings on 100 definitions with Cohen's kappa ≥ 0.6 required before the judge is trusted *(guess on threshold)*.

**Competency-question coverage.** For each domain, the gold set holds 30 to 50 competency questions written as SPARQL over O\* *(guess on count)*. Coverage is the share whose query can be rewritten through m and returns the gold answer on K'. This is the most business-meaningful schema metric, since an ontology that cannot answer "which enterprise customers raised a billing complaint after a plan downgrade?" is not useful whatever its F1.

**Open-world caveat.** A predicted class absent from gold is not necessarily wrong: the gold set is incomplete. Every unmatched predicted class enters an adjudication queue; if adjudicators accept it, it is added to gold in the next gold version and scores are recomputed. Precision is therefore always reported with the gold version it was measured against.

## T2 Instance extraction and T4 grounding

Instance quality is scored per document as micro- and macro-averaged F1 over entities, relation triples and attribute triples, under two settings: gold-schema (the extractor is given O\*, isolating instance extraction) and end-to-end (the extractor uses its own O', mapped through m).

**Entities.**

- Mention F1: span match, strict (exact offsets) and relaxed (token overlap ≥ 0.5), with type match under m.
- Entity resolution: mentions are clustered into entities; score with B-cubed and CoNLL F1 (average of MUC, B-cubed, CEAF-e). Transcripts need this badly: "the account", "their Salesforce org" and "Acme" often refer to one entity across 40 turns.
- Entity linking to the existing KB: InKB F1 on mentions whose gold entity already exists, and NIL precision/recall on mentions that should create a new entity. Over-creating duplicates is the main failure in a maintained KB, so NIL precision is gated separately.

**Relation and attribute triples.** A predicted triple (s, r, o) is correct if s and o resolve to the gold entities (after entity matching) and r maps to the gold relation:

| Variant | Rule |
| --- | --- |
| Strict | Entities, relation and direction all match |
| Relaxed relation | Entities match and r is a sub- or super-property of the gold relation |
| Attribute exact | Value equals gold after type normalisation (dates ISO 8601, money in minor units plus ISO 4217, enums canonical) |
| Attribute tolerant | Numeric within 1%, string token F1 ≥ 0.8 *(guess)* |

Also report ontology conformance in two forms: relation-level, as in Text2KGBench (share of predicted triples whose relation exists in the active schema), and typed (the subject and object types also satisfy its domain and range).

**Dialogue specifics.** For transcripts, each triple also carries a speaker attribution and an assertion status: asserted, negated, hypothetical, or requested ("we might move to the annual plan" is not a fact that the customer is on the annual plan). Assertion status accuracy is reported as its own number, because a confident hallucinated fact from a hypothetical is worse than a missed fact. Temporal scope (valid-from, valid-to, or "as of call date") is scored as exact match on triples that have it in gold.

**Grounding (T4).** Every emitted fact must cite at least one source span. Two measures:

- Provenance precision: share of facts whose cited span, shown alone to a judge (human on a sample, NLI model at scale), entails the fact. Target ≥ 0.95 *(guess)*.
- Hallucination rate: share of facts with no entailing span anywhere in the source, split into subject, relation and object hallucination. The split follows Text2KGBench, which only checks that the subject and object strings occur in the source and that the relation is in the ontology; the entailment test here is stricter.

Grounding is computed without gold triples, so it runs on all production traffic, not only the gold set.

## T3 Logical validity

Validity is a hard gate: a release that emits any violation in the classes below on the gold set fails, regardless of F1. These checks also run on every write in production and block the commit.

| Check | Tool | Pass rule |
| --- | --- | --- |
| Schema is valid OWL 2 DL (or the chosen profile, e.g. OWL 2 RL) | OWL API profile checker | No profile violations |
| Consistency | HermiT for OWL 2 DL; for the RL profile a rule engine such as owlrl or RDFox (ELK covers only the EL profile) | Ontology plus KB is consistent |
| Class satisfiability | Reasoner | Zero unsatisfiable classes |
| H is acyclic | Graph check | No cycles, single root per module |
| Domain, range, datatype, cardinality on instances | SHACL shapes generated from O' (pySHACL or TopBraid) | Zero sh:Violation, warnings reported |
| Disjointness | SHACL or reasoner | No entity typed with two disjoint classes |
| Identity | Custom | No two entities share a declared key (e.g. CRM id, email domain) |
| Provenance | Custom | Every triple has ≥ 1 span; every span resolves to a stored document |
| Human locks | Custom | No pipeline write modifies an element a human locked or edited, unless it opens a proposal |

The last row is what makes human-in-the-loop safe: human corrections are axioms the agents must respect. Report the count of proposals that tried to override a lock, which should trend to zero as the agents learn from feedback.

Two soft checks are tracked but not gated: OOPS! pitfall counts (ontology modelling anti-patterns) and the share of relations without an inverse or a definition.

## T5 Human correction effort and stability

Correction effort is measured as the edit distance between what the agents proposed and what the human accepted, logged as typed operations, so it can be computed offline from the review log without new annotation.

**Edit operations.** Every review action is one of a fixed set, each with a cost weight *(guess on weights, calibrate against timed sessions)*:

| Operation | Weight |
| --- | --- |
| Accept as is | 0 |
| Rename or edit definition | 1 |
| Retype entity or re-domain relation | 2 |
| Merge two classes or entities | 2 |
| Split a class or entity | 3 |
| Move in hierarchy | 2 |
| Delete a wrong element or fact | 1 |
| Add a missing element or fact | 3 |

**Metrics.**

- Weighted edit cost per 100 proposed facts (WEC@100), and the same per 10 schema changes. This is the primary product SLO.
- Acceptance rate: share of proposals accepted unchanged, split by schema vs instance and by agent confidence bucket.
- Calibration: expected calibration error of agent confidence against acceptance. Good calibration lets reviewers skip high-confidence items; target ECE ≤ 0.05 *(guess)*.
- Review time: median seconds per document and per proposal, from UI telemetry.
- Effort saved: (minutes to build from scratch − minutes to correct) / minutes to build from scratch, measured once per domain in a timed study with 2 to 3 annotators.

**Learning from feedback.** The defining claim of an HITL system is that the same mistake is not made twice. Measure repeat-error rate: after a human correction of pattern p (e.g. "'seat' is a license unit, not a person"), the share of later documents where the agents make the same error. Plot WEC@100 against cumulative corrections; the slope is the learning curve and should be negative.

**Schema stability.** A maintained ontology must not churn. Between consecutive runs on a growing corpus, report:

- Churn: share of classes and relations renamed, removed or re-parented without a human request.
- Instance re-typing rate: share of existing entities whose type changes.
- Backward compatibility: share of competency-question SPARQL queries from the previous version that still run unchanged.

Target churn is under 2% per run on a stable domain *(guess)*; unrequested changes beyond that become proposals, never silent rewrites.

## Gold sets

No public benchmark covers ontology plus instance extraction from sales or support calls, so the plan is three layers: public benchmarks for comparability, a synthetic known-answer set for scale, and a small real annotated set that is the release authority.

```mermaid
flowchart TB
  L1["Layer 1: public benchmarks<br/>comparability per component"] --> USE["Scores per release"]
  L2["Layer 2: synthetic known-answer set<br/>scale and regression"] --> USE
  L3["Layer 3: real annotated set<br/>release authority"] --> USE
  L3 --> SPLIT["60/20/20: dev, test, locked holdout"]
  PROD["Production corrections"] -- "adjudicated" --> L3
```

**Layer 1: public benchmarks (comparability, per component).**

| Benchmark | Covers | Use |
| --- | --- | --- |
| [Text2KGBench](https://arxiv.org/pdf/2308.02357) (Wikidata-TekGen, 10 ontologies; DBpedia-WebNLG, 19 ontologies) | Ontology-guided triple extraction, conformance, hallucination | T2 gold-schema setting, T4 |
| [OLLM Wikipedia and arXiv taxonomies](https://arxiv.org/pdf/2410.23584v1) (13,886 and 161 concepts) | End-to-end taxonomy induction from documents | T1 taxonomy and structure metrics |
| [LLMs4OL 2025](https://sites.google.com/view/llms4ol2025/challenge-overview) tasks A to D (Text2Onto, term typing, taxonomy discovery, non-taxonomic relations) | Schema components, each task over several domain ontologies | T1 per-component |
| [DialogRE](https://arxiv.org/pdf/2004.08056) | Relation extraction from multi-party dialogue | T2 dialogue setting |
| MultiWOZ and Schema-Guided Dialogue | Task dialogues with a gold slot schema and turn-level values | Schema induction from conversations, attribute F1 |
| Re-DocRED | Document-level relation extraction | T2 on Confluence-like pages |

**Status, 16 December 2026.** No real data will be provided for this project, so Layer 1 carries the comparison with other systems and Layer 3 is not planned. Layer 1 is implemented for DialogRE, Re-DocRED, Text2KGBench (DBpedia-WebNLG half), LLMs4OL 2025 Task C and Schema-Guided Dialogue; the results, the protocol and the published numbers they are compared with are in [07-public-benchmarks.md](07-public-benchmarks.md). MultiWOZ, the OLLM taxonomies and the TekGen half of Text2KGBench were not run; that report says why.

MultiWOZ and SGD are the closest public proxy for our setting: their domain and slot inventory is a small gold ontology and their annotations are instances, all from conversations *(this mapping is my proposal, not an established benchmark)*.

**Layer 2: synthetic known-answer set (scale, regression).** Generate the source from the gold instead of the reverse:

1. Hand-write or adapt a seed ontology O\* for 2 to 3 business domains (e.g. B2B SaaS support, insurance claims, telco billing), 40 to 120 classes each *(guess)*.
2. Sample a gold KB K\* from O\* with realistic distributions (accounts, contacts, plans, tickets, incidents).
3. Have an LLM write call transcripts and Confluence pages that mention a known subset of K\*, with every mention tagged at generation time. Inject realistic noise: ASR errors, disfluencies, crosstalk, coreference across turns, hypotheticals and negations, outdated pages that contradict newer ones.
4. Validate a 10% sample by hand for leakage and plausibility.

This yields thousands of documents with exact gold at near-zero labelling cost. Its known weakness is that generated text is cleaner and more regular than real calls, so it is never the release authority.

**Layer 3: real annotated set (authority).** Built from George's own or design-partner data:

1. Sample 50 to 100 transcripts and 30 to 50 Confluence pages per domain, stratified by call type and length *(guess on sizes)*.
2. Two domain experts draft O\* together from the documents plus competency questions written first; a third adjudicates.
3. Annotate instances with two annotators per document in a span tool (Label Studio or INCEpTION) against O\*. Require inter-annotator agreement of entity F1 ≥ 0.85 and triple F1 ≥ 0.7 before a document enters gold *(guess)*; disagreements are adjudicated.
4. Freeze, version (gold-vN), split 60/20/20 into dev, test and a locked holdout that is only scored at release time.
5. Grow it from production: every human correction in the product is a candidate gold label, sampled into the next gold version after adjudication.

Report inter-annotator agreement alongside every model score: the human ceiling is the meaningful upper bound, and a model at 0.82 F1 against a 0.85 IAA is close to done.

## Harness, statistics and release gates

A candidate ships only if it clears every hard gate and shows no statistically significant regression on any headline metric versus the current release, measured on the locked test split.

**Harness.** One CLI (Python, run in CI) takes a pipeline build, a gold version and a config, and writes a single results file plus the alignment map, per-document scores and error samples. Everything that affects a score is pinned: gold version, embedder version, θ, judge model and prompt, reasoner version, random seeds.

**Statistics.**

- Confidence intervals: 95% bootstrap over documents (1,000 resamples), because errors cluster within a call.
- Regression test: paired bootstrap or approximate randomization between candidate and current release on the same documents; regression = significant drop at p < 0.05 after Holm correction across the headline metrics.
- LLM nondeterminism: run each candidate 3 times and report mean and spread; a gate uses the worst run *(guess, could be mean)*.
- Slices: every metric broken down by source type (call vs page), domain, document length and ASR quality, so a gain on pages cannot hide a loss on calls.

**Release gates** *(all thresholds are starting guesses, to be reset after the first real gold set)*:

| Gate | Metric | Threshold |
| --- | --- | --- |
| Hard | T3 violations on test split | 0 |
| Hard | Provenance precision | ≥ 0.95 |
| Hard | Hallucination rate | ≤ 2% of facts |
| Hard | Unrequested override of a human lock | 0 |
| Floor | Fuzzy class F1 (end-to-end) | ≥ 0.70 |
| Floor | Taxonomic F1 | ≥ 0.60 |
| Floor | Typed relation F1 | ≥ 0.55 |
| Floor | Strict triple F1, gold-schema setting | ≥ 0.65, or within 0.05 of IAA |
| Floor | Entity linking NIL precision | ≥ 0.90 |
| Floor | Competency-question coverage | ≥ 0.80 |
| Product SLO | WEC@100 | ≤ 15, trending down release over release |
| Product SLO | Schema churn per run | ≤ 2% |
| Regression | Every floor and SLO metric | No significant drop vs current release |
| Floor | B-cubed F1 for entity resolution | ≥ 0.90 |
| Floor | False-merge rate on high-stakes entity types (customers, accounts) | < 1% |
| Floor | Seed stability: Jaccard of class and edge sets across 3 runs on the same corpus (see the note on resampling below) | ≥ 0.85 |
| Floor | Expected calibration error of confidence against acceptance (10 bins) | ≤ 0.05 |
| Floor | Auto-commit precision on the audit sample, lower bound of a 95% Wilson interval | ≥ 0.95 |

This table is the single source of gates for the [survey](https://claude.ai/artifact/Sp3aVWZMKSLCFPeVzVeB3A) and the [architecture doc](https://claude.ai/artifact/8Yamxr1exRUpgG9oYx8wAi), which were aligned to it on 15 December 2026. Their names map as follows: faithfulness is provenance precision; hierarchical F1 is taxonomic F1; the architecture's quote-match grounding rate of 1.00 is a pipeline invariant that sits under provenance precision and does not replace it. A floor is checked on the point estimate of the worst of 3 runs, with the confidence interval reported beside it.

**Seed stability, how it is measured (changed 16 December 2026).** Three pairs of runs give a noisy number: the same code measured twice gave 0.53 and 0.82. When discovery merges K independent readings per run, the three runs contain 3K readings that are exchangeable samples of the same corpus, so every pair of disjoint K-subsets is a pair of runs that could have happened. The gate now reads the mean Jaccard over up to 400 such pairs. It estimates the same quantity as before, the expected agreement of two independent runs, from the same model calls and with far less noise. The plain three-run number and the 10th percentile over the pairs are reported beside it. A backend with one reading per run is measured as before. Details and the evidence are in [09-consensus-discovery.md](09-consensus-discovery.md).

The floors for relation F1 sit below entity F1 on purpose: published document-level relation extraction typically scores well below entity extraction, and setting them equal would block every release *(judgement, not measured on our data)*.

## Assumptions and open questions

The criteria above rest on seven assumptions; each open question below changes a threshold or a gold-set step if answered differently.

- [ ] **Target formalism.** Assumed OWL 2 (RL profile) plus SHACL for instances. If you prefer a property graph (Neo4j) or LinkML, T3 becomes LinkML or schema validation and the reasoner rows drop.
- [ ] **Seed ontology.** Assumed agents start from scratch or from a light upper layer. If customers bring an existing ontology (e.g. FIBO, schema.org, an internal data model), T1 should add a "extension" setting that scores only the new elements.
- [ ] **Real data for the gold set.** Is there a design partner or internal corpus of transcripts and Confluence pages we can annotate? If not, Layer 2 synthetic data is the only gold for now and the floors must be treated as provisional.
- [ ] **Annotation budget.** Layer 3 at the sizes above needs roughly 2 annotators for 3 to 4 weeks per domain *(guess)*. Is that available, or should the first gold set be one domain?
- [ ] **Primary SLO.** Assumed human correction effort (WEC@100) is the metric that matters most to buyers. If instead it is downstream answer accuracy (competency questions, or a QA agent on top), that should become the headline.
- [ ] **Transcript format.** Assumed diarised transcripts with speaker roles (agent, customer). Without diarisation, speaker attribution metrics in T2 need to be dropped or estimated.
- [ ] **Privacy.** Real calls contain PII. Annotation and LLM judges must run in an environment approved for that data; this may rule out some hosted judges.

## References

Opened and checked for this doc:

- [End-to-End Ontology Learning with Large Language Models](https://arxiv.org/pdf/2410.23584v1), Lo, Li, Jiang, Jamnik (2024): literal, fuzzy, continuous and graph F1, motif distance; Wikipedia and arXiv taxonomies.
- [Text2KGBench](https://arxiv.org/pdf/2308.02357), Mihindukulasooriya et al. (2023): ontology-driven triple extraction, conformance and hallucination metrics.
- [LLMs4OL 2025 challenge overview](https://sites.google.com/view/llms4ol2025/challenge-overview): tasks A to D and domain ontologies.

Cited from memory, not re-checked today:

- Dellschaft and Staab (2006), On How to Perform a Gold Standard Based Evaluation of Ontology Learning: lexical and taxonomic precision and recall, common semantic cotopy.
- [Dialogue-Based Relation Extraction (DialogRE)](https://arxiv.org/pdf/2004.08056), Yu et al. (ACL 2020).
- MultiWOZ, Schema-Guided Dialogue, Re-DocRED datasets; OOPS! pitfall scanner; W3C SHACL; HermiT and ELK reasoners.
