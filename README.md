# ontology-1

A service that extracts an ontology (classes, relations, attributes, constraints) and its instances from customer call transcripts and wiki pages, and lets people correct both. Nothing waits for a person: the schema and the facts are available as soon as a run finishes, tagged UNREVIEWED. People fix, modify, resolve and update afterwards. What they touch is locked against later agent runs, and each correction becomes a rule, so the same mistake is not made twice.

```mermaid
flowchart LR
  T["Call transcripts<br/>(.json .vtt .srt .txt)"] --> I[Ingest and segment]
  P["Wiki pages<br/>(.html .json, Confluence sync)"] --> I
  I --> D["Discovery loop<br/>finds schema changes"]
  I --> Q["Population loop<br/>extracts facts"]
  D -- applied at once --> O[("Versioned ontology<br/>append-only op log")]
  O --> Q
  Q -- available at once --> G[("Instance graph<br/>every item tagged UNREVIEWED,<br/>REVIEWED, ACCEPTED or REJECTED")]
  O --> X["API, OWL, SHACL, LinkML,<br/>JSON Schema, MCP"]
  G --> X
  R(["People, whenever they have time"]) -- "fix, rename, merge, remove" --> O
  R -- "confirm, edit, reject" --> G
  R -- corrections --> L["Locks and learned rules"]
  L --> D
  L --> Q
```

## Status

Read this before trusting any number.

- Everything in the list under "What is here" is implemented and covered by tests (58 pass, 1 Postgres test runs when a database URL is set).
- Scores exist for two backends on **synthetic gold data**, and for the Claude backend on five public benchmarks: the offline heuristic backend and the live Claude backend (Haiku 5.5, Opus 5.5, Fable 5.2 as judge). They prove the pipeline, the store, the review loop and the evaluation harness work end to end. Neither tells you how the service does on real calls; no real data is available.
- **Claude backend, live, synthetic data (rerun 16 December 2026 with consensus discovery):** every hard gate passes on all four runs. Insurance passes 21 of 21 gates on both splits, SaaS 20 of 21. Strict triple F1 against the gold schema is 0.99 to 1.00 with no hallucinated fact. Seed stability of schema edges, which failed everywhere before (0.52 to 0.65 against 0.85), is now 0.93 on SaaS and 0.87 on insurance: discovery takes three independent readings of the corpus and keeps what a majority agrees on ([docs/09-consensus-discovery.md](docs/09-consensus-discovery.md)). Still failing: question coverage on SaaS (0.77 against 0.80).
- **Public benchmarks, live (16 December 2026), zero-shot:** DialogRE F1 0.66 with pairs given and 0.53 end to end; Re-DocRED 0.27 (best published zero-shot 0.19, supervised 0.80); Text2KGBench 0.42 (published baseline 0.30) with no hallucination; LLMs4OL taxonomy 0.59 on MatOnto and 0.95 on schema.org; Schema-Guided Dialogue slot F1 0.68 and value F1 0.81. Protocol, caveats and sources: [docs/07-public-benchmarks.md](docs/07-public-benchmarks.md).
- All live runs together cost $96.33 of the $100 cap.
- Heuristic backend: all 21 gates on the SaaS domain and 19 of 21 on insurance. Details for both are in [docs/05-evaluation-report.md](docs/05-evaluation-report.md).
- Not built: see the list at the end of [docs/04-implementation.md](docs/04-implementation.md).

## Quick start

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev,postgres,claude,mcp,report]"
pytest -q

ontosvc gold generate                 # synthetic gold sets into data/gold
ontosvc ingest path/to/transcripts-or-pages   # also .pdf, .docx, .pptx, .md
ontosvc discover                      # finds schema changes and applies them
ontosvc populate                      # extracts facts, available at once
ontosvc serve                         # API and the workbench UI on http://127.0.0.1:8000
ontosvc demo                          # or: load sample data, run both agents, open the workbench
                                      # then drag files (data/samples/drop) onto the window: docs/18-dropping-files.md
ontosvc export owl                    # owl | shacl | linkml | jsonschema | json | sssom | jsonld-context | instances
ontosvc align run                     # suggest mappings to schema.org and FIBO; review them at #/standards (docs/19)
ontosvc validate                      # tier 3 validity checks, exit 1 on violation
ontosvc mcp                           # MCP server on stdio
```

SQLite is the default store. Set `ONTOSVC_DATABASE_URL=postgresql+psycopg://...` for Postgres.

`docker compose up -d` starts the full stack: Postgres 16 for the writes, Elasticsearch for the reads and search, and Debezium with Kafka carrying every committed change from one to the other. With `ONTOSVC_ES_URL` unset the service reads from the database and searches in process, so SQLite and Postgres-only installs keep working. See [docs/12-elasticsearch-and-cdc.md](docs/12-elasticsearch-and-cdc.md).

The workbench has an **Ask** screen: a question in plain words, an answer made only of facts on record, each with the sentence it came from. It reads time on both axes ("which plan was Acme on in March?", "what did we believe on 1 April?"). No model is called. See [docs/16-ask-the-graph.md](docs/16-ask-the-graph.md).

```bash
ontosvc demo --domain temporal --backdate --db sqlite:///ask.db   # then open http://127.0.0.1:8000/#/ask
ontosvc ask "Which plan was Juniper Retail on in March?" --db sqlite:///ask.db
```

```bash
ontosvc search query "acme renewal" --trace   # hybrid search: BM25 and vectors, fused by reciprocal rank
ontosvc search status                         # index and row counts per read model
ontosvc cdc status                            # connector state, replication lag, projector checkpoint
```

## Workbench

A web UI for browsing and correcting everything: the ontology as a map, entities and facts with links back to the source text, inline edit, merge and resolve, status filters and bulk actions, version history with undo. See [docs/06-workbench.md](docs/06-workbench.md).

![The ontology map](docs/img/workbench/ontology-map.png)

Change alerts tell each person when something they rely on changes: a fact a newer source contradicts, a fact whose end date has come, a detail of an entity they watch. See [docs/17-change-alerts.md](docs/17-change-alerts.md).

The Timeline screen plays the graph, or one entity, back on both time axes (when a fact was true, and when we learned it), with corrections and contradictions marked. See [docs/20-timeline.md](docs/20-timeline.md).

![The timeline](docs/img/timeline/timeline-world.png)

## Review

Review is a set of corrections on live data, not a gate.

| You want to | Call |
| --- | --- |
| Confirm, edit or remove a schema change that is already live | `POST /changesets/{id}/decisions` |
| Edit the schema directly | `POST /ontology/ops` |
| Confirm, edit or reject a fact from the review items | `POST /review/items/{id}/decision` |
| Tag any fact, entity, class or property | `POST /review/tags`, or `POST /review/tags/bulk` for many |
| Read only what people have confirmed | `GET /assertions?review=ACCEPTED` |

Facts under the confidence threshold are available and get a review item. Only facts that would break validity are held. To hold everything for review instead, set `ONTOSVC_REVIEW_MODE=gated`.

## Evaluation

```bash
ontosvc eval --domain saas_support --split test          # offline, free, about 15 s
ontosvc eval --domain insurance_claims --split holdout
ontosvc report                                           # docs/05-evaluation-report.md and charts
```

`ontosvc eval` runs all five tiers (schema, instances, validity, grounding, human edit cost with a simulated reviewer), the ablations and the 21 release gates. It exits 1 when a hard gate fails or when `--baseline` shows a regression.

## Public benchmarks

```bash
ontosvc bench list                                             # the benchmarks, their settings and licences
ontosvc bench run dialogre --split dev --setting standard      # dev for tuning; test once per frozen configuration
ontosvc bench audit runs/bench-full/dialogre-standard-test-claude.json   # second opinion from the judge model
ontosvc bench report                                           # docs/07-public-benchmarks.md and charts
```

Five public benchmarks run through the same pipeline as the service: DialogRE (relations in dialogue), Re-DocRED (relations in documents), Text2KGBench (ontology-driven triples), LLMs4OL 2025 Task C (taxonomy) and Schema-Guided Dialogue (inducing a schema from conversations and filling it). Data is downloaded on first use and never committed. DialogRE and the WebNLG sentences are licensed for non-commercial research only. Results against published numbers: [docs/07-public-benchmarks.md](docs/07-public-benchmarks.md).

## Running with Claude

```bash
ontosvc eval --backend claude --domain saas_support --split test --budget-usd 15
```

The backend uses Haiku 5.5 for extraction, verification and clustering, Opus 5.5 for merge, hierarchy and curation decisions, and Fable 5.2 as the grounding judge. Override per step with `ONTOSVC_MODEL_<STEP>` and `ONTOSVC_EFFORT_<STEP>`.

Credentials are whatever the SDK finds in the environment, so no key needs to be handed to the service:

| `ONTOSVC_LLM_PROVIDER` | Credential | Also set |
| --- | --- | --- |
| `anthropic` (default) | Workload identity federation service account (`ANTHROPIC_FEDERATION_RULE_ID`, `ANTHROPIC_ORGANIZATION_ID`, `ANTHROPIC_SERVICE_ACCOUNT_ID`, `ANTHROPIC_IDENTITY_TOKEN_FILE`), or `ANTHROPIC_API_KEY` | |
| `vertex` | Google service account through application default credentials | `ONTOSVC_GCP_PROJECT`, `ONTOSVC_LLM_REGION`, model ids per step |
| `bedrock` | AWS IAM role | `ONTOSVC_LLM_REGION`, model ids per step |

Spend is capped. Every call is priced before it is sent at its worst case, and the backend raises `BudgetExceeded` instead of sending a call that could cross `ONTOSVC_BUDGET_USD` (default 10). The running total is kept in `.ontosvc/spend.json` and survives restarts, and responses are cached on disk so a rerun does not pay twice.

## What is here

| Path | What it does |
| --- | --- |
| `src/ontosvc/ingest.py` | Transcript and page parsing, segmentation, Confluence sync |
| `src/ontosvc/files.py`, `uploads.py` | Reading PDF, Word, slides, Markdown, text and HTML; files dropped on the workbench are stored and extracted in the background |
| `src/ontosvc/discovery.py` | Open extraction, canonicalisation, hierarchy, constraints, change sets |
| `src/ontosvc/population.py` | Closed extraction, entity resolution, validation, calibrated commit |
| `src/ontosvc/ontology.py`, `store.py` | Event-sourced ontology, semver, locks, instance graph |
| `src/ontosvc/review.py` | Accept, edit, reject, revert, and the rules learned from them |
| `src/ontosvc/backends/` | `heuristic` (offline, deterministic) and `claude` |
| `src/ontosvc/api.py`, `static/` | FastAPI service and review UI |
| `src/ontosvc/mcp_server.py` | MCP tools for agents that consume the ontology |
| `src/ontosvc/search/` | Elasticsearch read models, hybrid search, time travel on both axes, the Debezium change stream and its projector |
| `src/ontosvc/export.py`, `validate.py` | OWL, SHACL, LinkML, JSON Schema, and tier 3 checks |
| `src/ontosvc/evals/` | Gold generator, alignment, metrics, reviewer simulation, gates, report |
| `src/ontosvc/evals/bench/` | Public benchmark loaders, metric adapters, judge audit and report |

## Docs

Start at [docs/README.md](docs/README.md). The as-built description is [docs/04-implementation.md](docs/04-implementation.md) the scores on synthetic data are in [docs/05-evaluation-report.md](docs/05-evaluation-report.md) and the public benchmark results in [docs/07-public-benchmarks.md](docs/07-public-benchmarks.md).

## License

Apache 2.0.
