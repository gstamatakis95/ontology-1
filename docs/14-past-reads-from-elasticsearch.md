# Past reads from Elasticsearch

Built on 17 December 2026. A request that names a point in time (`valid_at`, `tx_at`, or both) is now answered from Elasticsearch on every ordinary route. Before this change such a request fell back to Postgres: the store read the `versions` table and rebuilt the point from it. Now the version log is read from the `versions` index, the workbench reads get read models of the point built from it, and Postgres is not queried at all.

This closes the gap listed in [12-elasticsearch-and-cdc.md](12-elasticsearch-and-cdc.md) and [13-bitemporal.md](13-bitemporal.md). No model was called for this work.

## Result

| Question | Answer | How it was checked |
| --- | --- | --- |
| Do past reads answer the same from Elasticsearch as from the `versions` table? | Yes. Same totals, rows, facets and counts at four points of the plane (transaction time only, valid time only, both) for the entity, fact and source lists, the entity page, the ontology map, the instance graph, the metrics and the quality page | `test_every_read_at_a_past_point_answers_the_same_from_elasticsearch` |
| Is Postgres left alone? | Yes. A listener on the write database sees no statement during a past read, on 13 routes at four points, whether the point's read models exist yet or not | `test_a_past_read_does_not_touch_the_write_database`, and the same check in the end-to-end test on real Postgres |
| Is the log read exactly? | Yes. Snapshot, history, range, learned, diff and axes return the same versions from the index as from the table, including at transaction times that differ by less than a millisecond | `test_the_version_log_reads_the_same_from_the_index_to_the_microsecond` |
| Does it work through the real change stream? | Yes, on Postgres 16, Debezium 3.7.1, Kafka 4.3.2 and Elasticsearch 9.5.8: reads before a rename, before a source deletion and on the valid axis match, a deleted source is readable at a point before its deletion, and a purge removes its text everywhere | `tests/test_cdc_e2e.py`, steps 4b to 4d |
| What does a past read cost? | The first read of a point costs about what it did from Postgres. Once the point's read models are built, in the background, reads cost what a present-day read costs. Numbers are under [What it costs](#what-it-costs) | `scripts/bench_past_reads.py` |
| Does the workbench work at a past point on this path? | Yes. The time-travel browser suite (13 checks: timeline, two-axis chart, fact history, moving the clock on both axes, the compare page) passes against Postgres with every read from Elasticsearch | `node tests/ui/temporal.js` against `ontosvc serve` with `ONTOSVC_ES_URL` set |
| Did anything regress? | No. The full suite passes with Postgres and Elasticsearch, and `ontosvc eval-temporal --strict`, both synthetic-gold evaluations and `eval-knowledge` pass against their baselines | `pytest`, the CI gates run locally |

Five defects that were already on `main` surfaced while building this and are fixed here. They are listed under [Defects found on the way](#defects-found-on-the-way). The first one lost data in the `versions` index.

![The fact list as of 15 April 2026, served from Elasticsearch](img/past/facts-at-a-past-day.png)

The fact list as of 15 April 2026 in the temporal demo, on Postgres with Elasticsearch. The screen is unchanged; the rows come from the read models of that day.

## Before and after

```mermaid
flowchart LR
  subgraph B["Before"]
    direction LR
    R1["GET /ui/facts?tx_at=..."] --> S1["store: snapshot of the point"]
    S1 -- "SELECT ... FROM versions" --> PG1[("Postgres")]
    S1 --> X1["lists, facets, graph<br/>computed in process<br/>on every request"]
  end
  subgraph A["After"]
    direction LR
    R2["GET /ui/facts?tx_at=..."] --> V2["views: read models<br/>of the point"]
    V2 -- "one query" --> AS[("onto-asof-key-*<br/>Elasticsearch")]
    BLD["build, once per point,<br/>in the background"] -- "scan" --> VI[("onto-versions<br/>onto-oplog, onto-blobs")]
    BLD --> AS
    PG2[("Postgres")] -. "not read" .- V2
  end
```

Three pieces make this up. Each is usable without the next.

| Piece | File | What it does |
| --- | --- | --- |
| The version log read from Elasticsearch | `search/history.py` | `EsTemporal` answers what `bitemporal.Temporal` answers (snapshot at a point, history of one thing, ranges on either axis, what was learned in a window, the extent of both axes) from the `versions` index. Same rows, same order |
| A view can name its log reader | `store.py` | `S.view(valid_at, tx_at, history=...)`. With a reader the store fills its snapshot of the point from it: versions from `onto-versions`, the op log from `onto-oplog`, source text from `onto-blobs`. Every route that was not moved to Elasticsearch in doc 12 therefore works at a past point without Postgres too |
| Read models of a past point | `search/asof.py` | For the point a request looks at, the five workbench read models are built once from that snapshot with the same document builders as the live ones, under their own index prefix. `views.Views` answers from them unchanged |

## Reading the log exactly

Elasticsearch keeps a date to the millisecond. The log is ordered by microsecond: two versions of one fact can change hands inside one millisecond, and a query at a time between them must see exactly one. Each version document therefore carries its four times twice.

```mermaid
flowchart LR
  Q["snapshot(kind, valid_at, tx_at)"] --> C["1. narrow in Elasticsearch<br/>date fields, millisecond<br/>bounds widened so nothing is missed"]
  C --> H["candidates<br/>(a few more than the answer)"]
  H --> X["2. decide in the service<br/>the four times as written,<br/>the write model's own comparison"]
  X --> O["the same versions<br/>as SELECT ... FROM versions"]
  D[("version document<br/>tx_from, tx_to, valid_from, valid_to: dates<br/>raw: the four strings as written<br/>row: the whole row state")] --> C
  D --> X
```

- Step 1 uses `tx_from <= t` and `tx_to >= t or open` in milliseconds. That is never narrower than the exact test. On the valid axis the bounds are widened by a day, because the write model compares a day and an instant of that day as text.
- Step 2 applies the comparison of `bitemporal.py` to the raw strings, so the result is the one Postgres gives.
- A scan reads through a point-in-time view of the index, so a concurrent write neither repeats nor drops a version.
- `row` is the full row state, including lists and nested values. The older `data` field of the index dropped those, which is why the index could not rebuild a row before.

The test picks pairs of transaction times that share a millisecond out of the fixture's own log and compares the two readers at both.

## Read models of a point

```mermaid
sequenceDiagram
  participant B as Browser
  participant API as API
  participant ES as Elasticsearch
  participant BG as Build (background)
  B->>API: GET /ui/facts?tx_at=T (first read of T)
  API->>ES: is there a set for T? (alias lookup)
  ES-->>API: no
  API-)BG: start build for T
  API->>ES: scan onto-versions, onto-oplog at T
  API->>API: snapshot of T in a scratch file, list computed in process
  API-->>B: 200 (as fast as it was from Postgres)
  BG->>ES: create onto-asof-key-facts, -entities, -documents, -schema, -oplog
  BG->>ES: bulk the documents of T, refresh, add the five aliases together
  B->>API: GET /ui/entities?tx_at=T
  API->>ES: is there a set for T?
  ES-->>API: yes
  API->>ES: one query on onto-asof-key-entities
  API-->>B: 200 (as fast as a present-day read)
```

The first read does not wait for the build. It is answered in process from a snapshot loaded out of the same version index, which is what the service did before with Postgres in place of Elasticsearch. Setting `ONTOSVC_ASOF_WAIT_MS` makes a read wait that long for the build first; the tests use it so that every compared answer comes from the read models.

### Which set a request gets

```mermaid
flowchart TB
  P["point (valid_at, tx_at)"] --> T{"tx_at given and<br/>more than 15 minutes<br/>behind the newest version?"}
  T -- "yes: settled" --> K1["key = hash(valid_at, tx_at)"]
  T -- "no: latest belief,<br/>or a recent tx_at" --> K2["key = hash(valid_at, tx_at,<br/>state of the versions index)"]
  K1 --> U1["built once,<br/>reused until evicted"]
  K2 --> U2["reused until the next write<br/>reaches the index, then rebuilt"]
```

"What we believed on the 3rd" never changes, so its set is built once. "What was true in March, as we believe today" changes whenever today's belief changes, so its key includes the state of the log (document count, highest sequence number, newest transaction time) and the next write makes a new set. The 15 minutes exist because one long agent run writes all its versions with the transaction time of its start: a point younger than that could still receive versions.

### Life of a set

```mermaid
stateDiagram-v2
  [*] --> Building: first read of the point
  Building --> Ready: five aliases added in one call
  Building --> [*]: build failed (reads stay in process, next read retries)
  Ready --> Ready: read (marks it used)
  Ready --> Gone: unused for ONTOSVC_ASOF_TTL_S
  Ready --> Gone: more than ONTOSVC_ASOF_KEEP sets, this one least recently used
  Ready --> Gone: a purge erased source text
  Gone --> Building: a read misses it
  Gone --> [*]
```

- One build runs at a time. A point nobody asked for again while it waited (a slider dragged past it) is skipped.
- The aliases of a set are added together at the end, so a half-built set is never read.
- If another API process evicts a set under a running request, the failing query rebuilds it and is repeated once.
- A purge (`DELETE /documents/{id}?purge=true`) removes the text from `onto-blobs` and drops every set, so no copy of the erased text outlives it in Elasticsearch.
- The fact, source, schema and log models of a set carry no vectors. Only the entity page's duplicate lookup uses them, so only the entity model has them. That cut the build time by more than half.

| Setting | Meaning | Default |
| --- | --- | --- |
| `ONTOSVC_ASOF` | `0` switches the read models of past points off. Past reads are then computed in process from the version index on every request | `1` |
| `ONTOSVC_ASOF_KEEP` | How many points keep their read models | 6 |
| `ONTOSVC_ASOF_TTL_S` | Seconds a set lives after its last use | 3600 |
| `ONTOSVC_ASOF_WAIT_MS` | How long a read waits for a build before it is answered in process | 0 |

`GET /search/status` now has a `time_travel` section: whether the index can answer, how many sets exist, and the last ten builds with their document counts and duration.

## What it costs

`scripts/bench_past_reads.py` fills a database, notes the time, changes 2% of the facts and renames 50 entities, and then times the same requests at the noted transaction time on both paths. All numbers are milliseconds, medians, one client, local containers.

| | 20,000 facts | 100,000 facts |
| --- | --- | --- |
| Versions in the log | 42,563 | 212,563 |
| First read of a new point, from Postgres (before) | 1,268 | 5,988 |
| First read of a new point, from Elasticsearch | 1,460 | 7,696 |
| Background build of the point's read models | 6,216 | 33,625 |

![Median latency per request at a past point, 100,000 facts](img/past/past-read-latency.png)

At 100,000 facts:

| Request at the past point | Postgres (before) | Elasticsearch, still building | Elasticsearch, read models ready | Faster |
| --- | --- | --- | --- | --- |
| Entities, first page | 1,052 | 1,129 | 19 | 55x |
| Entities, by fact count | 1,066 | 1,059 | 18 | 58x |
| Entities, name contains | 988 | 980 | 19 | 53x |
| Facts, newest | 3,443 | 4,419 | 26 | 131x |
| Facts, text and status filter | 1,568 | 1,573 | 24 | 64x |
| Facts of one entity | 135 | 95 | 21 | 6x |
| Facts, low confidence | 1,528 | 1,550 | 20 | 76x |
| Entity page | 319 | 344 | 39 | 8x |
| Graph, top 150 | 1,766 | 1,645 | 54 | 33x |
| Graph around one entity | 1,638 | 1,742 | 91 | 18x |
| Ontology map with counts | 984 | 1,007 | 18 | 55x |
| Quality page | 2,931 | 2,972 | 1,324 | 2x |

What the numbers say:

- **The first read of a point is somewhat slower than before** (7,696 against 5,988 ms at 100,000 facts). Scanning the version index over HTTP costs more than a local SQL query. That is the price of not reading Postgres.
- **While the read models are being built, reads cost what they did.** The work is the same in-process computation over a snapshot; only the source of the snapshot changed.
- **Once they are built, lists and the map answer in about 20 ms** instead of 1 to 3.4 s, and the graph in 50 to 90 ms instead of 1.6 to 1.8 s. The build took 34 s at 100,000 facts and runs in the background.
- **The quality page gains least** (1,324 ms). It still takes its conflict counts from a pass over the fact rows, as noted in doc 12.
- The build time grows with what existed at the point, about 3,000 documents per second here. At a million facts a new point would need several minutes before its reads become fast, and reads in between would take tens of seconds, as they would have from Postgres. See [Not built](#not-built).

The data is synthetic with the shape of real output and random text, so the numbers show how the paths scale, not how relevant results are. Raw results: `eval_results/search/past-read-latency-20k.json` and `-100k.json`; the chart is drawn by `scripts/chart_past_reads.py`.

## What moved and what did not

| Read at a past point | Before | Now |
| --- | --- | --- |
| Entity, fact and source lists with filters, facets and search; entity page; ontology map counts; instance graph; quality numbers; metrics | Postgres `versions`, computed in process | Elasticsearch read models of the point |
| The same reads while the point's read models are being built | Postgres `versions`, computed in process | Elasticsearch `versions` index, computed in process |
| Routes not moved in doc 12 (audit timeline, change sets, source reader, class and property pages, team screens, SPARQL, OWL export) | Postgres `versions`, computed in process | Elasticsearch `versions` index, computed in process |
| `/temporal/snapshot`, `/history`, `/range`, `/learned`, `/diff`, `/axes`, `/timeline`, `/plane`, and the MCP tools `fact_history`, `diff_points`, `what_changed`, `facts_in_range` | Postgres `versions` | Elasticsearch `versions` index. The timeline and the two-axis chart now ask for the facts of one entity instead of scanning every fact version |
| Agent tools with `valid_at` / `tx_at` | Postgres `versions` | Elasticsearch, as the routes |

Still on Postgres:

- **Labels on the `/temporal` routes.** They show current names for old versions and load the entity table and the current ontology for that. The versions themselves come from Elasticsearch.
- **`/temporal/check`.** It verifies the write model's invariants and must read the table.
- **`kb_history_graph` (RDF export of all history) and the temporal evaluation.** They run on the write model on purpose.
- **Everything when Elasticsearch is not configured**, and past reads while the `versions` index is from an older release (see below). Behaviour is then exactly as before.
- **Hybrid search (`/search`) at a past transaction time** still searches version documents, as in doc 12. It does not use the read models of the point.

## Operations

After upgrading, run `ontosvc cdc setup` once (the compose stack does it on start). It does three things that this change needs:

1. Adds the `blobs` table to the Debezium connector, so source text reaches `onto-blobs`.
2. Rebuilds `onto-versions` and `onto-oplog`, whose documents now carry whole rows. Indices record the revision of their document shape, and `Search.ensure()` rebuilds the ones that are behind.
3. Creates and fills `onto-blobs`.

```mermaid
flowchart LR
  U["upgrade the service"] --> Q{"versions index<br/>rebuilt yet?"}
  Q -- "no" --> F["past reads fall back to the<br/>versions table, as before"]
  Q -- "yes" --> E["past reads come from Elasticsearch"]
  F --> S["ontosvc cdc setup<br/>(or cdc run, which also rebuilds)"] --> E
```

Until that has run, past reads fall back to the `versions` table. Nothing fails in between; `test_an_index_from_an_older_release_falls_back_until_it_is_rebuilt` covers it.

Each set is five small indices with one shard each. With the default of six points that is at most 30 extra shards.

## Defects found on the way

| Defect on `main` | Effect | Fix |
| --- | --- | --- |
| When a version with large content was closed, Postgres left the unchanged `data` out of the log record (it was stored out of line). The projector rebuilt the version document from that record | The closed version lost its content in the index: name, ids and all other fields became empty | The projector reads the row when the record carries no content. The end-to-end test closes a version with 120 long aliases and fails without the fix |
| A version opened and closed within one millisecond produced a date range whose end was before its start | Elasticsearch refused the document, and with it `ontosvc search reindex` failed on any database with such a version. The temporal demo data has them | Such an interval is stored as that single millisecond. The exact times are in `raw` |
| `/ui/history` read a count before it was computed | The audit timeline answered 500 whenever it contained an agent group and `humans_only` was not set | One line |
| `Temporal.axes()` grouped by an expression Postgres did not recognise as the selected one | `/temporal/axes` and `ontosvc demo --domain temporal` failed on Postgres (they worked on SQLite, where the tests run) | The query uses one expression object for both |
| The entity document builder looked the summaries table up by reflection on the engine it read from | Building entity documents under a view failed when the summaries module had not been imported | It uses the table definition the store knows |

## Not built

- **Pushing a past read down to the `versions` index as one query.** The read models of a point are built from a snapshot of the point, which costs time proportional to what existed then. A design without that step needs denormalised documents that are themselves versioned on both axes (a fact document changes when its entity is renamed, re-tagged or re-sourced), kept by the change stream. That is the next step if first reads of large points become the limit.
- **Sharing sets between points.** Two points one second apart get two sets even if nothing changed between them. Keying a set by the newest version at or before the point would let them share.
- **Pruning `versions` in Postgres.** With this change Elasticsearch can answer everything the table answers for reads, which was the precondition named in doc 12. The pruning itself is not built, and Elasticsearch would then be the only copy of history and need snapshots as backups.
- **Load test.** The numbers above are from one client against local containers.

## Code map

| File | What is in it |
| --- | --- |
| `src/ontosvc/search/history.py` | `EsTemporal`: the version log read from Elasticsearch |
| `src/ontosvc/search/asof.py` | `AsOf`: read models of past points, background builds, eviction |
| `src/ontosvc/search/views.py` | `for_request()`: live read models, those of the viewed point, or none |
| `src/ontosvc/store.py` | `view(..., history=)`, `view_history()`, the snapshot filled from a reader |
| `src/ontosvc/search/project.py`, `elastic.py` | `row` and `raw` on version documents, the `blobs` model, index revisions, `scan()` |
| `src/ontosvc/search/cdc.py` | `blobs` in the stream, the fix for large versions, sets dropped on a purge |
| `src/ontosvc/temporal_api.py`, `mcp_server.py`, `service.py` | The middleware and the tools pass the reader; `/temporal` reads use it |
| `scripts/bench_past_reads.py` | The measurement above |
