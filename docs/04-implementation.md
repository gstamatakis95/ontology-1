# Implementation: what was built and how it differs from the design

This is the as-built companion to the three design docs. Scores are in [05-evaluation-report.md](05-evaluation-report.md).

## The service in one picture

```mermaid
flowchart TB
  subgraph Sources
    T[Call transcripts<br/>JSON, VTT, SRT, text]
    C[Confluence pages<br/>storage format, REST v2]
  end
  subgraph Ingestion
    P[Parsers<br/>turns, sections, tables] --> R[PII redaction<br/>stable tokens, reversible map]
    R --> K[Chunks with offsets<br/>idempotent, revisioned]
  end
  subgraph Agents["Agent loops (shared code, pluggable model backend)"]
    D[Discovery loop<br/>proposes schema changes]
    Q[Population loop<br/>extracts facts against the accepted schema]
  end
  subgraph Governance
    CS[Change sets<br/>typed ops with evidence]
    RQ[Review queue<br/>facts, conflicts, re-typing, lock conflicts]
    RL[Rules and locks<br/>learned from every decision]
  end
  subgraph Store["Store (PostgreSQL or SQLite)"]
    OL[(Append-only op log)]
    KB[(Entities, assertions, evidence)]
  end
  T & C --> P
  K --> D & Q
  D --> CS
  Q --> KB
  Q --> RQ
  CS -- "human accepts, edits, rejects" --> OL
  RQ -- "human accepts, edits, rejects" --> KB
  CS & RQ --> RL
  RL --> D & Q
  OL -- "fold = ontology version" --> Q
  OL & KB --> X[Exports<br/>OWL, SHACL, LinkML, JSON Schema, SPARQL]
  subgraph Interfaces
    API[HTTP API] --- UI[Review UI]
    MCP[MCP server] --- CLI[CLI]
  end
  Interfaces --- Governance
  Interfaces --- Store
```

| Module | Role |
| --- | --- |
| `ingest.py` | Parsers for transcripts and Confluence storage format, redaction, chunking, revisions, directory and Confluence connectors |
| `ontology.py` | Classes, properties, typed invertible ops, locks, semantic version bumps, diff |
| `store.py` | Tables, the op log, folding the log into an ontology version, entities, assertions, evidence, rules |
| `backends/` | The model steps behind one protocol: `heuristic.py` (offline rules) and `claude.py` (Claude models) |
| `extraction.py` | Schema view for the extractor, the grounding filter |
| `discovery.py` | Canonicalisation, hierarchy and constraint induction, proposal as a change set |
| `population.py` | Schema mapping, entity resolution, validation, calibrated confidence, commit or queue |
| `review.py` | Change-set decisions, review items, human ops, revert, migration, curator, rules from feedback |
| `validate.py`, `export.py` | Tier 3 checks (native, lock replay, pySHACL); OWL, SHACL, LinkML, JSON Schema, RDF graph |
| `api.py`, `static/`, `mcp_server.py`, `cli.py`, `service.py` | HTTP API, review UI, MCP tools, command line, shared use cases |
| `evals/` | Gold generator, alignment, metrics, harness, reviewer simulation, gates, regression test, report |

## Discovery loop

```mermaid
flowchart LR
  A[Open, schema-aware extraction<br/>mentions, facts, type hints] --> G[Grounding filter<br/>quote must be verbatim]
  G --> O[Observe<br/>type words, predicates, pairs, values]
  O --> CC[Canonicalise classes<br/>synonym hints, shared instances,<br/>embedding neighbours + backend verdict]
  CC --> H[Hierarchy<br/>stated is-a, head nouns,<br/>instance cover, backend choose-parent]
  H --> PP[Canonicalise properties<br/>shared-subject agreement, inverse detection,<br/>functional compatibility, signature fallback]
  PP --> CN[Constraints<br/>domain, range, cardinality, enum, keys, disjointness]
  CN --> F[Filter<br/>rejected signatures, forbidden terms]
  F --> V{Valid on a copy?}
  V -- yes --> CS[Proposed change set<br/>confidence, support, evidence per op]
  V -- "touches a locked element" --> LC[Lock-conflict review item]
  V -- "cycle, duplicate" --> X[Dropped]
```

A discovery run never changes the ontology. It writes a change set; a person (or the eval harness in the no-human setting) decides each op.

## Population loop

```mermaid
flowchart LR
  E[Closed extraction<br/>against the accepted version] --> G[Grounding filter]
  G --> M[Schema mapping<br/>label and alias, inverse wording,<br/>signature, embedding]
  M -- no match --> U[Unmapped log<br/>input to the next discovery run]
  M --> ER[Entity resolution<br/>name blocking, class compatibility,<br/>must-link and cannot-link rules]
  ER --> VA[Validation<br/>domain, range, datatype, enum]
  VA --> CF[Confidence<br/>calibrator over backend confidence,<br/>verifier verdict, support, mapping route]
  CF --> DEC{Confident and valid?}
  DEC -- yes --> CM[Commit<br/>functional values superseded by date]
  DEC -- no --> RQ[Review queue]
  CM --> AU[Audit sample<br/>25% until calibrated, then 2%]
```

## How human edits stay in force

```mermaid
sequenceDiagram
  participant Agent as Discovery
  participant Rev as Reviewer
  participant Log as Op log
  participant Pop as Population
  Agent->>Rev: change set (add class "client", ...)
  Rev->>Log: edit: label "customer" (author human, element locked, old label kept as alias)
  Rev->>Log: reject "dog" (rule: never propose again)
  Note over Log: version 0.1.0
  Agent->>Agent: next run sees locks and rules
  Agent--xLog: rename "customer" back (refused: locked)
  Agent->>Rev: lock-conflict item instead
  Pop->>Rev: fact queued (low confidence)
  Rev->>Pop: fix status to negated
  Note over Pop: rule: this wording under this property reads as negated
  Pop->>Pop: later documents apply the rule
```

Accepted-as-is agent ops stay agent-authored and are not locked; edited ops and direct human ops are human-authored and lock what they touch. `validate.check_locks` replays the log and reports any agent op that modified a locked element; the count must be zero and is a hard gate.

## Versioning

```mermaid
stateDiagram-v2
  [*] --> proposed: discovery or curator draft
  proposed --> partially_decided: some ops decided
  partially_decided --> accepted: remaining ops decided
  proposed --> accepted: ops applied, version bumped
  proposed --> rejected: nothing applied
  accepted --> reverted: inverse ops appended
  accepted --> [*]
```

The ontology at any version is the fold of the op log up to that version. A change set bumps the major number for merge, split, deprecate and domain or range changes, minor for additions and constraint changes, patch otherwise. Revert appends inverse ops; nothing is deleted.

## Model backends

| Step | Heuristic backend | Claude backend (default model) |
| --- | --- | --- |
| extract | regular expressions over sentences and tables, pronoun resolution from speaker turns | `claude-haiku-5-5`, structured output, verbatim quote required |
| verify, cluster entities, define | string checks | `claude-haiku-5-5` |
| same concept, choose parent, curate | identical keys, head nouns, command patterns | `claude-opus-5-5` (refusal fallback enabled) |
| tier 4 judge | not available | `claude-fable-5-2` on a sample |

Credentials: the Claude client is created with no arguments, so it uses whatever the environment provides: an API key, or Workload Identity Federation for a service account (`ANTHROPIC_FEDERATION_RULE_ID`, `ANTHROPIC_ORGANIZATION_ID`, `ANTHROPIC_SERVICE_ACCOUNT_ID`, `ANTHROPIC_IDENTITY_TOKEN_FILE`). `ONTOSVC_LLM_PROVIDER=vertex` uses a GCP service account through Application Default Credentials; `bedrock` uses the AWS credential chain (IAM role). Model ids differ on those platforms: set `ONTOSVC_MODEL_<STEP>`.

Spend: every call is refused before it is sent if its worst case would take the on-disk ledger (`.ontosvc/spend.json`) past `ONTOSVC_BUDGET_USD`. Responses are cached by prompt version, model and input, so a rerun costs nothing for unchanged inputs.

**The Claude backend has not been run against the API from this branch.** It is unit-tested with a fake client (request shape, cache, ledger, cap, refusal handling). Its scores, prompts and cost per run are unmeasured until someone runs it with credentials:

```bash
export ONTOSVC_BUDGET_USD=15          # hard cap for this state directory
ontosvc eval --backend claude --domain saas_support --split test --runs 1 --budget-usd 15
ontosvc report                         # adds the Claude results next to the heuristic ones
```

## What the evals changed

Each row is a defect the harness exposed and the change that followed. Numbers are from the development runs on the test splits.

| # | Found by | Defect | Change | Effect |
| --- | --- | --- | --- | --- |
| 1 | T2 status accuracy 0.92, T4 hallucination 8 to 10% | "if I remember correctly" read as hypothetical | hedge phrases are stripped before status cues | status accuracy 1.0, hallucination 0 to 1% |
| 2 | T3: 4 cardinality violations (gold-schema) | a queued fact promoted by later support skipped the functional-value check | one reconcile step for both commit paths | 0 violations |
| 3 | T1 relation recall 0.55 | a column header used in two tables ("Account") bridged unrelated relations | headers are scoped to their table; a table column with enough rows can found a property | relation F1 0.71 to 0.90 |
| 4 | T1 fragmented relations | paraphrases with few shared subjects stayed separate | merge two same-signature functional predicates that never disagree on a shared subject | fewer duplicate properties |
| 5 | T2 gold-schema precision (insurance) | "excludes" mapped by signature to "includes" as asserted | a reviewer's status correction becomes a wording rule for that property | repeat-error rate 0 after one correction |
| 6 | NIL precision 0.33 | the same identifier typed with two unrelated classes created a duplicate entity | link to the existing entity and queue a re-typing item, unless the classes are disjoint | NIL precision 1.0 |
| 7 | ECE 0.08 | fixed prior is under-confident; too few reviewed auto-commits to learn from | 25% audit sample until a calibrator is fitted; smoothed logistic refit | ECE 0.02 on SaaS; **still 0.10 to 0.12 on insurance, worse than the prior** |
| 8 | edge stability 0.54 | harness measured 85% subsamples, the criteria say same corpus | gate uses the same corpus in shuffled order; subsample numbers reported beside it | gate value 1.0 (the backend is deterministic) |
| 9 | T1 recall on table-only properties | reference tables could land entirely outside the train split | generator keeps one snapshot of each table in train (gold v2) | attribute recall 0.6 to 0.9 |
| 10 | unit test | paired bootstrap returned the complement of the p-value | fixed, with a direction test | regression test usable |
| 11 | API test | sentence-initial "The account X" was not typed | determiner match ignores case | class F1 0.97 to 1.0 on SaaS |

Still failing on every run: **competency-question coverage** (0.64 to 0.76 against a floor of 0.80). Two causes: relations with almost no evidence in the train split are not proposed (for example team owns feature, stated twice), and a question only counts when its answer set matches exactly. The first is a fair miss of the minimum-support rule; an LLM backend that merges paraphrases by meaning should recover part of it, which is untested.

## Differences from the architecture doc

| Design | Built | Why |
| --- | --- | --- |
| Temporal workers | runs table plus in-process background tasks | no workflow engine needed at this size; runs are idempotent and resumable by rerunning |
| Postgres + pgvector | Postgres or SQLite; embeddings computed in process (hashed n-grams, optional sentence-transformers) | candidate sets are a few hundred labels; pgvector was not available in the build environment |
| OWL reasoner (HermiT or owlrl) | native checks (cycles, domain, range, cardinality, disjointness, keys, provenance, locks) plus pySHACL | covers every row of the tier 3 table except OWL profile and class satisfiability checks |
| Multi-tenant, SSO | single tenant (a `tenant` column exists), one optional bearer token | not specified yet |
| Webhooks | `GET /log?after=` change feed to poll | simpler; no outbound calls |

## Not built or not measured

- Live Claude results and cost per run (no credentials were available in the build session).
- Layer 1 public benchmarks (Text2KGBench, OLLM, LLMs4OL, DialogRE) and the Layer 3 real annotated set. Only the synthetic Layer 2 set exists.
- Review time in minutes and the effort-saved study: tier 5 is simulated.
- The Confluence REST connector is written against the v2 API but has not been run against a live site.
- Temporal, pgvector, webhooks, multi-tenancy, SSO (see the table above).
