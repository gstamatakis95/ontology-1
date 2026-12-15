# ontology-1

A service that extracts an ontology (classes, relations, attributes, constraints) and its instances from customer call transcripts and wiki pages, and lets people correct both. Corrections become rules, so the same mistake is not proposed twice.

```mermaid
flowchart LR
  T["Call transcripts<br/>(.json .vtt .srt .txt)"] --> I[Ingest and segment]
  P["Wiki pages<br/>(.html .json, Confluence sync)"] --> I
  I --> D["Discovery loop<br/>proposes schema changes"]
  I --> Q["Population loop<br/>extracts facts"]
  D --> R{Human review}
  R -- accept, edit, reject --> O[("Versioned ontology<br/>append-only op log")]
  O --> Q
  Q -- confident --> G[("Instance graph")]
  Q -- uncertain or conflicting --> R
  R -- corrections --> L["Learned rules"]
  L --> D
  L --> Q
  O --> X["OWL, SHACL, LinkML,<br/>JSON Schema, MCP"]
  G --> X
```

## Status

Read this before trusting any number.

- Everything in the list under "What is here" is implemented and covered by tests (25 pass, 1 Postgres test runs when a database URL is set).
- All evaluation scores in this repository come from the **offline heuristic backend on synthetic gold data**. They prove the pipeline, the store, the review loop and the evaluation harness work end to end. They do not tell you how the service does on real calls.
- The **Claude backend has never been run against the API**. It is unit-tested against a fake client only. Its first live run is the next step and has a hard spend cap.
- 17 or 18 of the 19 release gates pass per run, including every hard gate. Competency-question coverage fails in all four runs, and calibration error after review fails on the insurance domain. Details are in [docs/05-evaluation-report.md](docs/05-evaluation-report.md).
- Not built: see the list at the end of [docs/04-implementation.md](docs/04-implementation.md).

## Quick start

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev,postgres,claude,mcp,report]"
pytest -q

ontosvc gold generate                 # synthetic gold sets into data/gold
ontosvc ingest path/to/transcripts-or-pages
ontosvc discover                      # proposes a change set for review
ontosvc serve                         # API and review UI on http://127.0.0.1:8000
ontosvc populate                      # extracts facts against the accepted ontology
ontosvc export owl                    # owl | shacl | linkml | jsonschema | json
ontosvc validate                      # tier 3 validity checks, exit 1 on violation
ontosvc mcp                           # MCP server on stdio
```

SQLite is the default store. Set `ONTOSVC_DATABASE_URL=postgresql+psycopg://...` for Postgres, or run `docker compose up` for the API with Postgres 16.

## Evaluation

```bash
ontosvc eval --domain saas_support --split test          # offline, free, about 15 s
ontosvc eval --domain insurance_claims --split holdout
ontosvc report                                           # docs/05-evaluation-report.md and charts
```

`ontosvc eval` runs all five tiers (schema, instances, validity, grounding, human edit cost with a simulated reviewer), the ablations and the 19 release gates. It exits 1 when a hard gate fails or when `--baseline` shows a regression.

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
| `src/ontosvc/discovery.py` | Open extraction, canonicalisation, hierarchy, constraints, change sets |
| `src/ontosvc/population.py` | Closed extraction, entity resolution, validation, calibrated commit |
| `src/ontosvc/ontology.py`, `store.py` | Event-sourced ontology, semver, locks, instance graph |
| `src/ontosvc/review.py` | Accept, edit, reject, revert, and the rules learned from them |
| `src/ontosvc/backends/` | `heuristic` (offline, deterministic) and `claude` |
| `src/ontosvc/api.py`, `static/` | FastAPI service and review UI |
| `src/ontosvc/mcp_server.py` | MCP tools for agents that consume the ontology |
| `src/ontosvc/export.py`, `validate.py` | OWL, SHACL, LinkML, JSON Schema, and tier 3 checks |
| `src/ontosvc/evals/` | Gold generator, alignment, metrics, reviewer simulation, gates, report |

## Docs

Start at [docs/README.md](docs/README.md). The as-built description is [docs/04-implementation.md](docs/04-implementation.md) and the scores are in [docs/05-evaluation-report.md](docs/05-evaluation-report.md).

## License

Apache 2.0.
