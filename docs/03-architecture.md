# Human-in-the-loop ontology service: architecture

> **Change of 15 December 2026 (after this snapshot).** This doc says every schema change is reviewed before it applies and that only confident facts auto-commit. That is no longer the default. Schema changes and facts are available at once, tagged UNREVIEWED, and people fix, modify, resolve and update afterwards; their edits are locked against later agent runs. The gated flow is still available as a setting. See [04-implementation.md](04-implementation.md).

Dec 15, 2026 · @George Stamatakis

## Summary

Build a Python service where agents turn transcripts and Confluence pages into a typed, versioned ontology plus instance graph, and every schema change the agents make is a reviewable proposal that a human accepts, edits or rejects, while instance facts commit on their own only above a calibrated confidence. The core algorithm is a bottom-up, evidence-grounded loop (extract, canonicalize, induce hierarchy, constrain, populate) in the style of [EDC](https://aclanthology.org/2024.emnlp-main.548/), [SCION](https://arxiv.org/pdf/2607.21610) and [AutoOntic](https://arxiv.org/pdf/2611.15467), wrapped in a change-set model so that human corrections become both the source of truth and the training and evaluation signal.

**Goals**

- Discover classes, relations, attributes and a class hierarchy from raw sources with no seed schema, and also accept a seed or partial ontology.
- Extract instances (entities, relation assertions, attribute values) against the current ontology version, each with a pointer to the exact source span.
- Let a human correct, guide (pin, forbid, rename, merge, split) and approve changes, and have the agents respect those decisions on every later run.
- Version everything so any extraction can be traced to the ontology version, model, prompt and source revision that produced it.
- Score every release against hard, reproducible metrics before it ships.

**Non-goals for v1**

- Full OWL DL reasoning. The internal model is a constrained subset that exports to OWL and SHACL.
- Audio processing. Transcripts arrive as text with speakers and timestamps.
- Multi-tenant SaaS hardening. The design keeps a tenant id on every row so it can be added later.

**Status of the repo.** [gstamatakis95/ontology-1](https://github.com/gstamatakis95/ontology-1) holds only a README and a license as of today, so this design starts from scratch. Sections mark guesses with **Guess:** and questions with **Open question:**.

```mermaid
flowchart LR
  SRC["Sources<br/>transcripts, Confluence"] --> ING["Ingestion<br/>normalize, redact, chunk"]
  ING --> DISC["Discovery loop (TBox)<br/>extract, define, canonicalize,<br/>hierarchy, constraints"]
  ING --> POP["Population loop (ABox)<br/>closed extraction, ground,<br/>resolve, validate"]
  DISC -- "change set (every TBox op)" --> REV["Human review<br/>queue, UI, Curator agent"]
  POP -- "uncertain facts, violations" --> REV
  POP -- "facts above calibrated threshold" --> STORE[("Postgres<br/>change log, TBox, ABox,<br/>evidence, pgvector")]
  REV -- "accepted ops" --> STORE
  REV -- "rules: pin, forbid, must-merge" --> DISC
  REV -- "rules and few-shot examples" --> POP
  STORE -- "accepted ontology version" --> POP
  STORE --> EVAL["Evals<br/>CI gates on frozen gold"]
```

Confident instance facts commit directly, uncertain ones and every schema change wait for a reviewer, and each review decision returns to both loops as a rule.

## Ontology model

The service stores two layers that never mix: a TBox (the schema) and an ABox (the instances), both as typed records in Postgres, with OWL 2 and SHACL as export formats rather than the internal store.

| Element | Layer | Key fields | Notes |
| --- | --- | --- | --- |
| Class | TBox | id, label, definition, aliases, parent (single), status | Single-parent is-a hierarchy in v1, like AutoOntic's single-parent forest. Multi-parent later. |
| ObjectProperty | TBox | id, label, definition, domain class, range class, cardinality, inverse | Domain and range are the lowest common ancestor of observed types. |
| DataProperty | TBox | id, label, domain class, datatype (string, number, date, enum, money), unit | Enums carry their allowed values as child records. |
| Constraint | TBox | target, SHACL shape, confidence, origin (induced or human) | Human constraints are hard. Induced ones are soft until approved. |
| Entity | ABox | id, class, canonical name, aliases, embedding | Resolved across documents. |
| Assertion | ABox | subject, property, object or literal, confidence, qualifiers (time, speaker, polarity) | Polarity matters for calls: "we do not use Salesforce" is a negative fact. Each assertion is dated by its source, so a later statement supersedes an earlier one instead of contradicting it. |
| Evidence | both | source id, source revision, char span, speaker, timestamp, quote | Every TBox and ABox element needs at least one. |

Every element carries `status` (proposed, accepted, rejected, deprecated), `origin` (agent, human, seed), and the id of the change set that last touched it. Ids are stable opaque ULIDs. Labels can change without breaking references.

**Guess:** a single-parent hierarchy plus typed properties is enough for customer-call domains (products, features, pain points, competitors, people, accounts, commitments). **Open question:** do you need to import an existing ontology (schema.org, FIBO, an internal taxonomy) as a seed?

## Ingestion

Ingestion turns every source into immutable, revisioned `Document` records split into speaker- and section-aware chunks, so that every extracted fact can point back to a stable character span.

1. **Connectors** implement one interface: `list_changed(since) -> [SourceRef]` and `fetch(ref) -> RawDoc`. v1 ships Confluence (REST v2, page version as revision, storage-format HTML to Markdown), transcript files (VTT, SRT, JSON with speaker and timestamp) and a generic upload endpoint.
2. **Normalize** to a canonical Markdown body plus a segment list. Transcripts keep one segment per speaker turn with `speaker`, `role` (customer or internal, from a participant list or a classifier) and `t_start`. Confluence keeps heading paths and tables.
3. **Redact PII** before any LLM call with a pluggable step ([Presidio](https://github.com/microsoft/presidio) by default), keeping a reversible token map in a separate table.
4. **Chunk** by structure: whole speaker turns grouped to about 1,200 tokens (the size SCION uses) with one turn of overlap, or one Confluence section per chunk. Store chunk embeddings in pgvector.
5. **Version.** A changed page creates a new revision. Facts whose evidence spans the old revision are re-validated, not deleted.
6. **Schedule** with a durable job queue. Each document moves through `fetched → normalized → chunked → extracted → resolved`, and each step is idempotent on `(document_id, revision, pipeline_version)`.

**Guess:** transcripts already exist as text with speaker labels from your call platform. **Open question:** which call platform (Gong, Zoom, Chorus, in-house), and roughly how many calls and pages per month?

## Agent pipeline

The pipeline is a deterministic workflow of narrow LLM steps with typed inputs and outputs, not free-roaming agents: each step emits strict JSON with evidence pointers, deterministic code validates it, and only validated output becomes a proposal. This is the pattern behind the strongest published results: SCION's contract-constrained LLM calls beat a GPT-5.2 LLM-only baseline on literal schema F1, 0.75 against 0.68, at about $0.12 per benchmark source (a whole dataset, not one document) in its induction-only configuration ([SCOPE and SCION](https://arxiv.org/pdf/2607.21610)).

**Stage 0: scope with competency questions.** A human writes, or an agent drafts and a human approves, 10 to 30 competency questions such as "Which competitors does an account mention, and in what context?". They decide relevance, drive the evaluation and stop the ontology from absorbing every noun in a transcript.

**Discovery loop (TBox).** Runs on a sample, then on a schedule.

1. **Schema-aware open extraction.** For each chunk, retrieve the top-k relevant accepted classes and properties by embedding, and ask the model to reuse them where they fit and to propose new free-text types and predicates only where none fits. Output: mentions, typed triples, attributes, polarity, speaker and the exact quote. This is EDC's extract step combined with its schema retriever, which EDC itself applies in a later refinement pass ([EDC](https://aclanthology.org/2024.emnlp-main.548/)).
2. **Define.** Write a one-sentence definition for every new type and predicate, from its usages.
3. **Canonicalize.** Cluster new labels and definitions with existing ones by embedding, then have the model confirm each merge. A "kind of" test keeps hyponyms apart ("enterprise plan" stays under "plan"). Human must-merge and cannot-merge decisions override the model.
4. **Induce the hierarchy.** Order types by a generality score (Weeds precision over relation-argument profiles), insert each top-down with an LLM parent check and child check, and group large sibling sets under new parents, as AutoOntic does ([AutoOntic](https://arxiv.org/pdf/2611.15467)).
5. **Induce constraints.** Set domain and range to the lowest common ancestor of observed argument types, derive cardinality from counts, and emit SHACL shapes with a confidence score.
6. **Propose.** Package the diff against the current accepted version as one change set, ranked by support (distinct documents and accounts) and confidence.

**Population loop (ABox).** Runs on every new or changed document against the latest accepted ontology version.

1. **Closed extraction.** Generate a JSON Schema from the ontology version and use it as the structured output contract, so the model can only emit known classes and properties. Unknown-but-relevant material goes to an `unmapped` list that feeds the discovery loop.
2. **Ground.** Reject any item whose quote does not appear in the cited span after normalization. This removes most hallucinated facts at zero model cost.
3. **Resolve entities.** Block candidates by normalized name, alias table and embedding nearest neighbours, score pairs with a small classifier or a cheap model (or use in-context set clustering, which the survey reports at 12 to 108 times fewer LLM calls than pairwise matching), then cluster with must-link and cannot-link constraints from past human decisions.
4. **Validate.** Run SHACL ([pySHACL](https://github.com/RDFLib/pySHACL)) and type checks. Violations become review items, not silent drops.
5. **Commit or queue.** Confidence does not come from the model's own stated score. A small calibrator, fit on the review log, combines agreement across three sampled extractions, an independent verifier's verdict, and how many documents support the fact. Facts above the threshold in accepted classes auto-commit. Everything else goes to the review queue.

**Cold start.** With no accepted ontology, population cannot run. The first discovery run works on a sample of about 50 documents and yields version 0.1 as one large change set. Until a reviewer accepts it, nothing is committed, and the calibrator falls back to a strict fixed threshold until the review log holds a few hundred decisions.

**How human input steers the agents.** Every review decision is stored as a typed rule (pin a label, forbid a merge, block a type, force a parent, correct an assertion). Rules are applied as hard filters after each step and are also retrieved as few-shot examples for similar chunks. Accumulated corrections become the gold set that tunes prompts (for example with [DSPy](https://github.com/stanfordnlp/dspy)) and, later, can fine-tune a small model: SCION-RL's 8B model reached 0.80 literal F1, ahead of every frontier-model pipeline in that paper, although it was trained by offline reinforcement learning on automatic signals, not on human corrections.

**Curator agent.** A conversational agent lets a reviewer say "split Customer into Prospect and Account and re-type last month's calls". It turns that into change-set operations plus a re-extraction job, and shows the diff before anything commits.

**Guess:** a frontier model for TBox steps (few calls, high stakes), a mid-tier model for per-chunk extraction, and a small model for verification and entity-resolution pairs. The model is a config value per step, and every output records which model and prompt version produced it.

## Storage and versioning

Postgres is the single source of truth, and the ontology is event-sourced: the state of any version is the fold of an append-only log of change sets, so history, diff, rollback and audit come from one mechanism.

| Store | Holds | Why |
| --- | --- | --- |
| Postgres tables | Documents, chunks, TBox and ABox elements, evidence, rules, review items | Transactions across schema and instances, familiar ops, row-level tenant id |
| Postgres `change_set` + `change_op` | Append-only log of typed operations | Versioning, audit, replay |
| pgvector | Chunk, label, definition and entity embeddings | Schema retrieval, canonicalization, entity blocking without another service |
| Object storage (S3 or compatible) | Raw source payloads, exported OWL and SHACL snapshots | Cheap, immutable, re-processable |
| Optional graph read model | Instance graph for traversal queries | Added only if Postgres recursive queries are too slow |

**Change operations.** A change set is an ordered list of ops: `add_class`, `rename`, `set_parent`, `merge(a, b)`, `split(a, [b, c], rule)`, `deprecate`, `add_property`, `set_domain_range`, `add_constraint`, plus ABox ops `assert`, `retract`, `merge_entities`, `retype_entity`. Each op stores its inputs, author (agent run id or user id), evidence ids and rationale. Ops are invertible so a change set can be reverted.

**Versions and branches.**

- `main` is the accepted ontology. Each accepted change set bumps a version: major for a breaking change (merge, split, deprecate, domain or range narrowing), minor for additive change, patch for labels and definitions.
- An agent run writes to its own proposal branch off a pinned base version. Review merges the accepted ops onto `main` and rebases on conflict. A conflict is two ops touching the same element id.
- Every ABox assertion records the ontology version it was extracted under. A major bump triggers a migration job: deterministic ops (rename, merge) are rewritten in SQL, and semantic ones (split) re-run extraction only on affected evidence.

**Why not a triple store or TerminusDB as primary.** They give native RDF and versioning, but the review queue, job state, embeddings and auth all want a relational store anyway, and two sources of truth is the bigger risk. **Guess:** your team is comfortable running Postgres. If you already run Neo4j or a triple store, it can be the read model fed from the change log.

## Human review workflow

Reviewers work a ranked queue of change sets, never raw model output: each item shows the proposed op, its diff against `main`, the supporting quotes with speaker and link, its confidence and how many documents it affects.

**What goes to review.**

- Every TBox op, always, in v1. Schema changes are rare and costly to undo, so they never auto-commit.
- ABox facts below the auto-commit threshold, SHACL violations, entity merges with low pair scores, and facts that contradict an accepted fact.
- A random 2% sample of auto-committed facts, which keeps the precision estimate honest (see Evaluation).

**Reviewer actions.** Accept, reject with a reason code (wrong type, not relevant, hallucinated, duplicate, wrong span), edit then accept, or defer. Bulk actions apply to every item from the same cluster. Each action writes a change op and a rule, so the same mistake is filtered on the next run.

**Guidance actions, outside the queue.** Pin a class so agents cannot rename or merge it. Forbid a type or term. Add or edit competency questions. Seed a class with a definition and three examples, which the extraction prompt then uses. Request a re-run of discovery over a scope (a Confluence space or a date range of calls).

**Ranking.** Order by expected value: affected documents times uncertainty, with TBox ops first because they gate ABox population. **Guess:** one or two domain experts review, not a crowd, so the workflow does not need inter-annotator adjudication in v1. **Open question:** who reviews, and how many minutes a day can they spend? That sets the auto-commit threshold.

**Interface.** A thin web UI over the review API: the queue, a class tree with instance counts, an evidence viewer that highlights the quote in its transcript or page, and a diff view per ontology version. A chat panel hosts the Curator agent.

## APIs and service layout

Write v1 entirely in Python as one repo with three deployables (API, workers, UI), because the ontology, validation, evaluation and LLM tooling (Pydantic, rdflib, pySHACL, DSPy, the model SDKs) is all Python-first. Use [Temporal](https://temporal.io/) for workflows: it has first-class Python and Go SDKs, so a later Go service (connectors or a high-throughput read API) can join the same workflows without a rewrite.

**Components.**

- `api`: FastAPI, REST plus an OpenAPI spec, OIDC auth, tenant id from the token.
- `workers`: Temporal workers for ingestion, discovery, population, migration and evaluation workflows. LLM calls are activities with retries, timeouts, a per-tenant budget and a response cache keyed on (prompt version, model, input hash).
- `ui`: the review app, talking only to `api`.
- `evals`: a CLI and CI job that runs the benchmark suite against a pinned ontology version and pipeline version.

**Public API (v1).**

| Resource | Main endpoints | Purpose |
| --- | --- | --- |
| Sources | `POST /sources`, `POST /sources/{id}/sync`, `POST /documents` | Register a Confluence space or upload transcripts |
| Ontology | `GET /ontology?version=`, `GET /ontology/diff?from=&to=`, `GET /ontology/export?format=owl\|shacl\|jsonschema` | Read, diff, export any version |
| Change sets | `GET /changesets?status=`, `POST /changesets/{id}/decisions`, `POST /changesets/{id}/revert` | Review queue and history |
| Guidance | `POST /rules`, `POST /competency-questions`, `POST /classes/{id}/pin` | Human steering |
| Instances | `GET /entities?class=`, `GET /entities/{id}`, `GET /assertions?subject=&property=` | Query the instance graph with evidence |
| Runs | `POST /runs/discovery`, `POST /runs/extraction`, `GET /runs/{id}` | Start and track agent runs |
| Curator | `POST /curator/messages` | Natural-language edits that return a draft change set |
| Webhooks | `changeset.proposed`, `version.released` | Integrate with Slack or downstream consumers |

**Also expose the ontology as an MCP server** (read the schema, query instances, propose a change set), so other agents in your company can use and extend it with the same review rules. **Open question:** is Python-only acceptable for v1, or must the service surface be Go?

## Evaluation

A pipeline version ships only if it passes every gate below on a frozen test split, run in CI by the `evals` job. The metric definitions are fixed. The target numbers are **guesses** to be recalibrated after the first baseline run.

Two companion docs go deeper: [Ontology extraction: formal evaluation criteria](https://claude.ai/artifact/AfTpZnqvtcjXtPfkyFdvry) is the authority on metrics and tiers where it differs from the table below, and the [research survey](https://claude.ai/artifact/Sp3aVWZMKSLCFPeVzVeB3A) covers the algorithm choices behind the pipeline.

**Gold data.** Three sets, each split 60/20/20 by document into dev, test and a locked holdout that is scored only at release time, with only dev shown to prompt tuning:

- **Public benchmarks** for comparability: [SCOPE](https://arxiv.org/pdf/2607.21610) for schema induction, Text2KGBench for ontology-guided extraction, and the [LLMs4OL](https://www.tib-op.org/ojs/index.php/ocp/article/view/2913) tasks for term typing and taxonomy discovery.
- **Domain gold set**: 50 to 100 transcripts and 30 to 50 pages per domain, double-annotated against a hand-built reference ontology. Report inter-annotator agreement as pairwise F1, and admit a document to gold only at entity F1 of at least 0.85 and triple F1 of at least 0.7. Cohen's kappa is not defined for span and triple annotation, which has no fixed set of items, so use it only for categorical labels such as polarity.
- **Live review log**: every accept, edit and reject, plus the 2% audit sample.

| Area | Metric | Definition | Gate (guess) |
| --- | --- | --- | --- |
| Schema | Literal edge F1 | Exact match on (domain class, property, range class) after label normalization | ≥ 0.70 on SCOPE |
| Schema | Continuous edge F1 | Hungarian matching on embedding similarity of edges; soft TP over predicted and gold counts | ≥ 0.85 on SCOPE, ≥ 0.75 on domain gold |
| Taxonomy | Taxonomic F1 | Dellschaft-Staab: precision and recall over the common semantic cotopy (ancestors and descendants) of matched classes | ≥ 0.60 on domain gold |
| Schema | Competency coverage | Share of competency questions answerable by a query over the ontology, judged on a fixed rubric | ≥ 0.80 |
| Schema | Logical consistency | Count of reasoner or SHACL contradictions in the TBox | 0 |
| Instances | Entity F1 | Span and type exact match, micro-averaged | ≥ 0.85 |
| Instances | Assertion precision and recall | Exact match on (subject cluster, property, object) | P ≥ 0.90, R ≥ 0.70 |
| Instances | Grounding rate | Share of assertions whose quote is found in the cited span. This is a necessary check only; whether the span entails the fact is provenance precision (≥ 0.95) in the evaluation criteria doc | 1.00 for committed facts |
| Instances | Constraint conformance | Share of committed assertions passing SHACL | 1.00 (violations go to review and never commit) |
| Resolution | B-cubed F1 | Per-mention precision and recall of entity clusters | ≥ 0.90 |
| Calibration | Expected calibration error | Gap between confidence and observed accuracy over 10 bins | ≤ 0.05 |
| Stability | Run-to-run schema Jaccard | Overlap of accepted-eligible edges across 3 runs with different seeds and document order | ≥ 0.85 |
| Human loop | Acceptance rate, edit rate | Share of proposals accepted as is, and accepted after edit | Accept ≥ 0.70, trend upward |
| Human loop | Regression on rules | Share of past human decisions violated by a new run | 0 |
| Human loop | Auto-commit precision | Accuracy on the 2% audit sample, lower bound of a 95% Wilson interval | ≥ 0.95 |
| Cost | Dollars and seconds per document | Total model spend and wall time per ingested document | Budget to be set |

Two rules keep the numbers honest. LLM-judged metrics are reported but never gate a release, except competency coverage, which uses a fixed rubric and a human-checked sample. And every reported number comes with a bootstrap 95% confidence interval over documents, and a floor is checked on the point estimate of the worst of 3 runs, as the evaluation criteria doc specifies; only auto-commit precision is gated on an interval's lower bound.

**Ablations to run once.** Open versus schema-aware extraction, with and without the grounding filter, with and without human rules, and single-model versus tiered models. These show which parts earn their cost.

## Phased plan

Build the evaluation harness before the pipeline, so every later choice is measured.

1. **Baseline and harness.** Data model and migrations, the `evals` CLI with SCOPE and Text2KGBench loaders, and a naive single-prompt baseline. Exit: baseline numbers for every metric in the table.
2. **Population on a fixed ontology.** Transcript and Confluence ingestion, closed extraction, grounding, SHACL validation, evidence store. Exit: instance gates pass on a hand-written seed ontology.
3. **Discovery.** Open extraction, define, canonicalize, hierarchy and constraint induction, change sets. Exit: schema gates pass on SCOPE.
4. **Human loop.** Review API and UI, rules, versioning with migration, audit sampling. Exit: zero rule regressions, and a reviewer can run a full accept, split and revert cycle.
5. **Curator and optimization.** Curator agent, MCP server, prompt tuning from the review log, model tiering. Exit: cost per document halves with no gate regression.

## Risks

- **Schema drift and churn.** Agents keep proposing near-duplicates. Mitigation: the stability gate, cannot-merge and pin rules, and a minimum support threshold before anything is proposed.
- **Transcript noise.** Disfluent speech, ASR errors and hedged statements produce false facts. Mitigation: polarity and speaker qualifiers, the grounding filter, and treating internal-speaker claims differently from customer claims.
- **Reviewer fatigue.** A long queue gets rubber-stamped. Mitigation: clustered bulk actions, ranking by impact, and a calibrated auto-commit threshold checked by the audit sample.
- **Benchmark mismatch.** Public sets are news and Wikipedia text, not sales calls. Mitigation: the domain gold set gates releases, and public sets only track comparability.
- **Privacy.** Calls contain personal data. Mitigation: redaction before model calls, per-tenant storage, and a delete path that retracts facts by evidence.

* **Instructions hidden in sources.** A page or transcript can contain text that tries to steer the model. Mitigation: extraction steps have no tools and can only emit schema-validated JSON, and the Curator agent, the only one with write tools, can only draft change sets that a human approves.

## Open questions

- [ ] Is Python-only acceptable for v1, with Go reserved for later services?
- [ ] Which call platform supplies transcripts, and what are the monthly volumes of calls and pages?
- [ ] Is there an existing ontology or taxonomy to seed from?
- [ ] Who reviews, and for how long per day?
- [ ] Which model providers are allowed, and can customer text leave your cloud?
- [ ] Is this single-tenant for your own company first, or multi-tenant from day one?
- [ ] What do downstream consumers need: a query API, a graph export, or retrieval for other agents?

## Sources

- [SCOPE and SCION: A Benchmark and an Auditable Reference Pipeline for Schema Induction and Fusion from Text](https://arxiv.org/pdf/2607.21610) (ICML 2026)
- [AutoOntic: Automatic Ontology Induction from Text for Knowledge Graph Construction](https://arxiv.org/pdf/2611.15467)
- [Extract, Define, Canonicalize: An LLM-based Framework for Knowledge Graph Construction](https://aclanthology.org/2024.emnlp-main.548/) (EMNLP 2024, abstract only)
- [LLM-empowered knowledge graph construction: A survey](https://arxiv.org/html/2510.20345v1)
- [LLMs4OL 2025 Overview](https://www.tib-op.org/ojs/index.php/ocp/article/view/2913)

Text2KGBench, Presidio, pySHACL, DSPy and Temporal are named from prior knowledge and were not re-checked for this draft.
