# Features to adopt from Hindsight and Graphiti

Research of 16 December 2026. No model calls were made for this document. It compares two open-source projects with what `ontosvc` has on `main` after PR 8, and ranks what is worth copying.

- **Hindsight** ([vectorize-io/hindsight](https://github.com/vectorize-io/hindsight), [paper](https://arxiv.org/abs/2512.12818)): memory for agents. Three operations: retain (extract facts from content), recall (retrieve them), reflect (answer from them).
- **Graphiti** ([getzep/graphiti](https://github.com/getzep/graphiti), [paper](https://arxiv.org/abs/2501.13956)): a library that builds a temporal knowledge graph from "episodes" of text or JSON. It reached 1.0 and now follows semantic versioning.

> Status, 16 December 2026: all six P1 items were approved. Items 3, 4 and 5 are built, see [11-knowledge-passes.md](11-knowledge-passes.md). Item 1 is being built as a full two-axis (bitemporal) model and items 2 and 6 on an Elasticsearch read layer, both in separate work. The storage recommendation below predates those two decisions.

## Summary

Both projects are built for an agent that needs to *read* a knowledge base quickly. `ontosvc` is built to *produce a correct one* and to let people govern it. So the overlap is uneven:

```mermaid
quadrantChart
  title Where each project is strong
  x-axis "Weak retrieval for agents" --> "Strong retrieval for agents"
  y-axis "Weak schema and governance" --> "Strong schema and governance"
  quadrant-1 "Target"
  quadrant-2 "Governed, hard to query"
  quadrant-3 "Neither"
  quadrant-4 "Fast to query, little governance"
  "ontosvc today": [0.2, 0.88]
  "Graphiti": [0.78, 0.45]
  "Hindsight": [0.88, 0.22]
  "ontosvc with P1": [0.7, 0.9]
```

- What we have and they do not: a discovered and versioned ontology, an op log with locks, review tags, team curation, calibrated confidence, validation (SHACL and native), OWL and LinkML export, formal evaluation gates.
- What they have and we do not: hybrid retrieval, a full two-timeline model for facts, summaries per entity, scoping of data by tag or group, and a richer agent interface.

The recommendation is the six P1 items below. None of them needs a new database.

## What each project does

```mermaid
flowchart LR
  subgraph H["Hindsight"]
    direction TB
    HR["retain<br/>chunk, extract facts,<br/>resolve entities, link"] --> HS[("PostgreSQL + pgvector<br/>facts, entities, links,<br/>observations")]
    HS --> HC["consolidation (background)<br/>facts become observations<br/>with quotes and proof count"]
    HC --> HS
    HS --> HQ["recall<br/>semantic + BM25 + graph + temporal,<br/>RRF, cross-encoder, token budget"]
    HQ --> HF["reflect, mental models, pages<br/>standing answers kept fresh"]
  end
  subgraph G["Graphiti"]
    direction TB
    GE["add_episode<br/>extract nodes and edges,<br/>dedupe, typed by Pydantic models"] --> GS[("Graph database<br/>Neo4j, FalkorDB, Neptune, Relate")]
    GE --> GI["edge resolution<br/>a contradicted fact gets invalid_at,<br/>it is not deleted"]
    GI --> GS
    GS --> GC["build_communities<br/>label propagation + summaries"]
    GS --> GQ["search<br/>semantic + BM25 + BFS,<br/>RRF, MMR, node distance, cross-encoder"]
  end
  subgraph O["ontosvc"]
    direction TB
    OD["discovery<br/>3-reading consensus,<br/>schema as typed ops"] --> OS[("PostgreSQL or SQLite<br/>op log, entities, assertions,<br/>evidence, review")]
    OP["population<br/>closed extraction, grounding,<br/>resolution, validation, calibration"] --> OS
    OS --> OR["review and team curation<br/>tags, locks, rules, proposals"]
    OR --> OS
    OS --> OX["exports, SPARQL, MCP, workbench"]
  end
```

## Storage: what we use and what they use

Our storage is one relational database and nothing else.

| | ontosvc | Hindsight | Graphiti |
| --- | --- | --- | --- |
| Primary store | PostgreSQL 16 in `docker-compose.yml`; SQLite by default and in tests. One SQLAlchemy Core schema: 18 tables in `store.py` plus 8 team tables in `team.py` | PostgreSQL with pgvector (Oracle AI Database 23ai also supported) | A graph database: Neo4j 5.26, FalkorDB, Amazon Neptune (with OpenSearch Serverless for full text), or embedded Relate |
| Graph | Rows: `entities`, `assertions` (subject, property, object). The graph view and SPARQL build an rdflib graph in memory per request | Rows and link tables in Postgres (entity, temporal, semantic and causal links) | Native nodes and edges |
| Vectors | None stored. Embeddings are computed in process when needed (hashed n-grams, optional sentence-transformers) | pgvector, 384-dimension embeddings from their own `hs-embed-1` | Vector index of the graph database |
| Keyword search | Substring match in Python (`explore.py`) | BM25 in Postgres | Full-text index of the graph database |
| Schema history | Append-only `oplog`; a version is the fold of the log | None (no schema) | None (types are passed in code on each call) |

```mermaid
flowchart TB
  subgraph Now["ontosvc today"]
    A1["API, CLI, MCP, workbench"] --> A2["SQLAlchemy Core"]
    A2 --> A3[("PostgreSQL or SQLite<br/>26 tables")]
    A2 -. "per request, in memory" .-> A4["rdflib graph<br/>SPARQL, graph view"]
  end
  subgraph Next["Recommended"]
    B1["API, CLI, MCP, workbench"] --> B2["SQLAlchemy Core"]
    B2 --> B3[("PostgreSQL<br/>+ tsvector full text<br/>+ pgvector<br/>+ recursive CTE traversal")]
    B2 -. "tests and demos" .-> B5[("SQLite + FTS5,<br/>vectors in process")]
    B3 -. "optional one-way export" .-> B4[("Neo4j or FalkorDB<br/>for teams that want Cypher")]
  end
  Now --> Next
```

**Recommendation: stay on Postgres, add pgvector and full-text indexes, and do not adopt a graph database.** Hindsight is the evidence that the retrieval features we want work on Postgres alone. A graph database would bring fast multi-hop traversal and Cypher, but our graph is small (tens of classes, thousands of entities), the op log, locks and review tables are relational by nature, and a second store means two things to keep consistent. If a customer wants the graph in Neo4j, a one-way export is a small job because `export.py` already produces the RDF graph.

Two limits in our own docs are storage limits and would be fixed by the same work: lists and the review queue are filtered in memory per request (06 and 08, "comfortable to some tens of thousands of facts"), and SPARQL rebuilds the graph on each call.

## Prioritized list

Effort: S is up to a day, M is two to four days, L is a week or more. "Model cost" says whether the feature adds model calls at run time.

### P1: copy these

| # | Feature | Where it comes from and what it does there | Do we have it? | Value for us | Effort | Model cost |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | **Two timelines on every fact, and "as of" queries** | Graphiti. Each edge has `valid_at` and `invalid_at` (when it was true in the world) and `created_at` and `expired_at` (when the system believed it). Nothing is deleted | Partly. `assertions` has `valid_from`, `valid_to`, `created_at` and a `superseded` status. There is no `expired_at`, and no API to ask "what was true on date X" or "what did we believe on date X" | Audit and debugging: answer "why did the agent say that last week". Customer data changes constantly (plans, owners, claim status) | S to M | None |
| 2 | **Hybrid search with rank fusion** | Both. Semantic, BM25 and graph traversal run in parallel, merged with reciprocal rank fusion. Graphiti adds MMR and distance from a focal node; Hindsight adds a cross-encoder and a temporal arm | No. Search is substring match on labels, names and facts | The workbench and every agent consumer. Also improves candidate generation for entity resolution | M | None with a local embedder |
| 3 | **Contradiction handling for any fact** | Graphiti. A new edge is compared by a model with existing edges between the same entities; a duplicate is merged, a contradicted one gets `invalid_at`. Hindsight does the same at observation level and keeps the earlier belief in the text | Partly. Only single-valued properties are superseded, by date. Two values with the same date become a conflict item. Multi-valued facts are never retired | Fewer stale facts shown as current; conflicts arrive pre-diagnosed in the review queue | M | One small call per candidate pair, only when a fact already exists for the same subject and property |
| 4 | **Entity summaries with evidence** | Graphiti keeps a `summary` on each node that is updated as episodes arrive. Hindsight "observations" are beliefs consolidated from several facts, with exact quotes, a `proof_count`, and history | No. An entity page lists its facts; nothing is synthesised | Reviewers read one paragraph instead of thirty facts; agents get compact context. `proof_count` is a cheap ranking and trust signal that we can compute today from `evidence` | M | One call per changed entity, in the background |
| 5 | **Entity resolution that uses more than the name** | Hindsight combines fuzzy names with co-occurrence and closeness in time. Graphiti has `identity_properties` (match on listed fields) and model-based dedupe with thresholds | Partly. Name blocking, class compatibility, must-link and cannot-link rules. 08 states the limit: look-alike detection compares names only | Directly attacks a known limit. Duplicated entities are the most common thing reviewers fix | M | None for co-occurrence and keys |
| 6 | **A retrieval interface for agents** | Hindsight `recall` takes `max_tokens`, `budget`, `types`, `temporal_window`, tag filters and `trace` (shows each arm's results). Graphiti MCP has `search_memory_facts` with type and date filters, `search_nodes`, `add_triplet`, `get_episode_entities` | Partly. MCP has 7 tools: ontology, entity search by name, entity, SPARQL, propose edit, review queue, metrics. No fact search, no token budget, no trace | This is how the service gets used by other agents. Depends on item 2 | S after item 2 | None |

How items 1 and 3 change a fact's life:

```mermaid
sequenceDiagram
  participant D1 as Call, 3 March
  participant D2 as Call, 9 June
  participant P as Population
  participant KB as Knowledge base
  participant U as Consumer
  D1->>P: "Acme is on the Team plan"
  P->>KB: fact A, valid from 3 March, believed from ingest time
  D2->>P: "Acme moved to Enterprise"
  P->>KB: fact B, valid from 9 June
  P->>KB: fact A closed: valid to 9 June (kept, not deleted)
  U->>KB: what is Acme's plan as of 1 May?
  KB-->>U: Team (fact A)
  U->>KB: what did we believe on 5 June, before the second call was read?
  KB-->>U: Team, still open
  Note over KB: today only the first question can be answered,<br/>and only by reading valid_from and valid_to by hand
```

How item 2 would work on Postgres:

```mermaid
flowchart LR
  Q["query"] --> S["semantic<br/>pgvector"]
  Q --> K["keyword<br/>tsvector, BM25-like rank"]
  Q --> G["graph<br/>neighbours of matched entities,<br/>recursive CTE"]
  Q --> T["time<br/>dates parsed from the query,<br/>valid_from and valid_to"]
  S & K & G & T --> F["reciprocal rank fusion"]
  F --> R["optional rerank<br/>MMR or local cross-encoder"]
  R --> B["trim to token budget"]
  B --> O["facts with evidence, review tag,<br/>confidence, per-arm scores"]
```

One thing we can do better than both projects here: results can carry the review tag and calibrated confidence, so an agent can ask for ACCEPTED facts only.

### P2: useful, smaller or less certain

| # | Feature | Where it comes from | Do we have it? | Value | Effort | Model cost |
| --- | --- | --- | --- | --- | --- | --- |
| 7 | **Scopes for data**: Hindsight tags (`tags`, `tags_match` with any, all, strict and exact modes) and isolated banks; Graphiti `group_id` | A `tenant` column exists on `documents` and is always `default` | Per-customer or per-team views of one ontology. Needed before any multi-tenant offer | M | None |
| 8 | **Delete a source and everything derived only from it**: Graphiti `delete_episode`; Hindsight removes and re-derives observations when a document is deleted | Partly. Documents are revisioned and old revisions marked superseded. There is no delete endpoint that removes facts supported only by that document | Right-to-erasure requests; removing a bad source | S to M | None |
| 9 | **Incremental re-ingest**: Hindsight `update_mode: append` skips unchanged chunks; `operation_id` makes retries safe | Partly. Chunking is idempotent and revisioned; a new revision is re-extracted in full | Lower cost on edited Confluence pages. Relevant given the budget | S | Saves calls |
| 10 | **Natural-language steering**: Hindsight `retain_mission` and `observations_mission` say what is worth keeping; extraction modes `concise`, `verbose`, `custom` | Partly. Rules are learned from review decisions; the curator takes requests for schema edits. There is no standing instruction for extraction | Lets an admin say "ignore small talk, track commitments and deadlines" without writing rules | S | None |
| 11 | **Communities**: Graphiti groups entities by label propagation and writes a summary per group | No | Fixes a stated limit of the workbench map (06: "tuned for tens of classes"). Label propagation is cheap; the summaries cost calls | M | Optional |
| 12 | **Standing answers kept fresh**: Hindsight mental models (a `source_query` re-run on a schedule or after consolidation, with history and `delta` refresh) and pages | Partly. Competency questions are stored with SPARQL and run on demand | Turns competency questions into a living report per customer or topic | M | Per refresh |
| 13 | **Webhooks** for lifecycle events (Hindsight) | No. `GET /log?after=` is polled | Downstream systems react to schema changes. Already listed as not built in 04 | S | None |
| 14 | **Ordered concurrent ingestion**: Graphiti `ConcurrentIngestionConfig(window=…)` processes several episodes at once and commits in call order | Partly. Runs are in-process background tasks with no ordering guarantee between them | Throughput on large backfills | M | None |
| 15 | **More source formats**: Hindsight accepts PDF, DOCX, images (OCR) and audio | Partly. Transcripts (JSON, VTT, SRT, text) and Confluence | Only if customers send such files | M | None to some |
| 16 | **Small local models for routine decisions**: Hindsight `hs-decide-1-flash` and `hs-rerank-1`; Graphiti supports GLiNER2 and per-prompt model routing | Partly. Steps are already routed to different Claude models; there is no local model | Cuts cost of verification and dedupe calls. Needs its own evaluation before trusting it | M to L | Saves calls |

### P3: note and skip for now

| Feature | Why not now |
| --- | --- |
| Graph database backend (Graphiti) | See the storage section. Offer a one-way export if asked |
| Reflect with dispositions (skepticism, literalism, empathy) and opinions (Hindsight) | Shapes an agent's personality. Not a knowledge-base concern |
| LLM client wrappers and 60+ framework integrations (Hindsight) | Our MCP server covers agent access. Revisit when there are users |
| Saga summaries (Graphiti `summarize_saga`) | A running summary of a sequence of episodes. Item 4 covers the need |
| Retrieval benchmarks: LongMemEval (Hindsight), Deep Memory Retrieval (Graphiti) | Worth adding as an evaluation tier only after item 2 exists. They cost model calls |

### Things they have that we already have

| Their feature | Ours |
| --- | --- |
| Graphiti prescribed types (`entity_types`, `edge_types`, `edge_type_map`, parent types) | The discovered ontology with classes, hierarchy, domain and range, exported as LinkML, JSON Schema, OWL and SHACL. Ours is versioned and reviewed; theirs is passed in code |
| Graphiti "learned structure" when no types are given | Discovery with three-reading consensus (09) |
| Provenance from fact to source episode | `evidence` rows with document, revision, offsets, quote and speaker |
| Hindsight Memory Defense (secret and PII patterns) | PII redaction with stable tokens at ingest |
| Hindsight fact kinds and Graphiti fact status | `assertion_status`: asserted, negated, hypothetical, requested |
| MCP server | `ontosvc mcp` (fewer tools, see item 6) |
| Per-prompt model routing (Graphiti `PromptRoutes`) | Per-step models in `backends/claude.py` |

## Suggested order

```mermaid
flowchart LR
  S0["Storage groundwork<br/>pgvector, tsvector, move list filters to SQL"] --> I2["2 Hybrid search"]
  I1["1 Two timelines, as-of queries"] --> I3["3 Contradiction handling"]
  I2 --> I6["6 Agent retrieval interface"]
  I2 --> I5["5 Entity resolution with co-occurrence and keys"]
  I3 --> I4["4 Entity summaries with evidence"]
  I5 --> I4
  I6 --> P2["P2 items as demand appears<br/>7 scopes, 8 delete, 13 webhooks first"]
  I4 --> P2
```

Items 1, 2, 5 and 6 need no model calls, so they can be built and tested on the heuristic backend inside the remaining budget. Items 3 and 4 add calls and should get a gate each in the evaluation (for example: share of superseded facts correctly closed; share of summary sentences supported by a quote) before they are turned on by default.

## Sources and limits of this research

- Hindsight: repository README, and the developer pages for retain, recall, observations and mental models at `hindsight.ai/oss/developer/…`. Read on 16 December 2026.
- Graphiti: repository README, `mcp_server/README.md`, and the Zep documentation pages for communities, searching, and custom entity and edge types. The four timestamps on an edge are from the Zep paper; the documentation page on temporal awareness could not be loaded.
- Neither code base was run. Statements about `ontosvc` were checked against `store.py`, `explore.py`, `population.py`, `mcp_server.py`, `api.py` and docs 04, 06, 08 and 09.
- Effort figures are estimates from reading our code, not from prototypes.
