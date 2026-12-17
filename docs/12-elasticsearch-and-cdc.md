# Elasticsearch read side and the Debezium change stream

Built on 16 December 2026. Elasticsearch now answers the reads of the service: the workbench lists and their filters and counts, the search box, the entity page, the instance graph, the quality page, hybrid search for people and agents, and time travel on both time axes. Postgres is left with the writes. Debezium carries every committed change from Postgres to Elasticsearch through Kafka. Without Elasticsearch configured the service behaves as before, and hybrid search runs in process.

This implements items 2 (hybrid search with rank fusion) and 6 (agent retrieval tools) of [10-hindsight-graphiti-features.md](10-hindsight-graphiti-features.md) on Elasticsearch instead of pgvector.

## Result

| Question | Answer | How it was checked |
| --- | --- | --- |
| Do the screens show the same from Elasticsearch as from Postgres? | Yes, for every moved read: same totals, same rows, same facet counts, same order wherever the sort key decides it | `tests/test_elasticsearch.py` compares the moved endpoints over about 50 parameter combinations on a real cluster |
| Does a change in Postgres reach Elasticsearch through Debezium? | Yes. A bulk load of 1,300 rows was fully searchable 0.5 s after the last commit | `tests/test_cdc_e2e.py` on Postgres 16, Debezium 3.7.1, Kafka 4.3.2, Elasticsearch 9.5.8 |
| How stale is a read after a write? | A person who edits sees their edit in the next read: the write and the read together took 0.43 to 0.48 s in five runs. Other readers see it within about the same time | same test |
| How much faster are the reads? | At 200,000 facts the lists, the search box and the graph answer in 30 to 150 ms instead of 3 to 7 s (40 to 145 times faster). The entity page and the facts of one entity are 10 to 12 times faster. The quality page is 2.7 times faster and still slow at 3.7 s | `scripts/bench_reads.py`, results in `eval_results/search/` |
| Does the workbench still work end to end on this path? | Yes. The four browser suites (workbench, graph, team, knowledge) pass with every read coming from Elasticsearch | `tests/ui/*.js` against the compose stack |
| Does anything change without Elasticsearch? | No. All earlier tests pass unchanged on SQLite; hybrid search runs in process | `pytest` |

No model was called for this work.

## What lives where

George's direction was to keep Postgres as small as possible because it is the part that is hard to scale. This is the split as built, and the reason for each side.

```mermaid
flowchart LR
  subgraph W["Write side: Postgres"]
    OL[("op log<br/>append-only")]
    CUR[("current rows<br/>entities, facts, evidence,<br/>review status, sources")]
    WF[("workflow<br/>change sets, review items,<br/>rules, team tables")]
  end
  subgraph S["Change stream"]
    DBZ["Debezium<br/>reads the WAL"] --> K[["Kafka topic<br/>onto.cdc"]] --> PR["Projector<br/>ontosvc cdc run"]
  end
  subgraph R["Read side: Elasticsearch"]
    I1[("entities")]
    I2[("facts")]
    I3[("documents, chunks")]
    I4[("schema, oplog")]
    I5[("versions<br/>every belief, both time axes")]
  end
  AG["Agents<br/>discovery, population"] -- "write" --> W
  UIW["Workbench<br/>edits, reviews"] -- "write" --> W
  W --> DBZ
  PR --> R
  R -- "lists, facets, search,<br/>graph, quality, time travel" --> UIR["Workbench, API, MCP tools"]
```

| Data | Lives in | Why |
| --- | --- | --- |
| Lists, filters, counts, full-text and vector search, graph neighbourhoods, quality aggregates | Elasticsearch | Read-heavy, no transactions needed, scales by adding shards and replicas |
| History: every version of every fact, entity, evidence row and review status with valid time and transaction time | Elasticsearch (`versions` index) | It only grows, it is only read, and it is the largest part of a bitemporal store |
| Source text for search (documents, passages) | Elasticsearch, copied from Postgres | Full-text and passage retrieval |
| Op log, change sets, locks, review decisions, rules | Postgres | A schema change must apply all its ops or none, a lock must hold against a concurrent agent run, a merge must move every fact of an entity together. Elasticsearch has no multi-document transaction |
| Current entity and fact rows | Postgres | Entity resolution and reconciliation read a row and write it back in the same run, and must see their own writes at once. On an index that refreshes once a second an agent would create the same entity twice |
| Team workflow (assignments, comments, proposals, notifications) | Postgres | Small, relational, transactional |

After this change no workbench list, search, graph or quality request loads a table. What Postgres still serves on the read side is small and keyed: one row by id, the ontology fold (cached), and the team screens listed under [Not moved](#not-moved).

### How Postgres can shrink further

These steps are possible on top of what is built. They are listed with what each one costs, because each moves a guarantee, not only data.

| Step | Effect on Postgres | Cost |
| --- | --- | --- |
| Prune closed versions once they are in Elasticsearch | History leaves Postgres; it holds current belief only | Elasticsearch becomes the only copy of history and needs snapshots as backups. The projector already ignores deletes on `versions`, so pruning removes nothing from the index |
| Store source bodies and passages only in Elasticsearch (or object storage) | The largest rows leave Postgres | The agents read sources from there; ingestion writes two stores without a shared transaction |
| Make Kafka the log of record and Postgres a small arbiter for locks and unique names | Postgres holds a few thousand rows | A rewrite of the write path as event sourcing with per-entity ordering; worth it only at a write volume this service does not have yet |

My recommendation is the first step once the bitemporal write model is merged, and to wait with the other two until a measurement shows Postgres writes as the limit. The write volume is bounded by how fast agents extract, which is far below what one Postgres instance takes; the reads were the part that grew with the data, and they have moved.

## The change stream

```mermaid
sequenceDiagram
  participant A as Agent or reviewer
  participant PG as Postgres
  participant D as Debezium (Kafka Connect)
  participant K as Kafka topic onto.cdc
  participant P as Projector
  participant ES as Elasticsearch
  A->>PG: INSERT / UPDATE (commit)
  PG-->>D: WAL through logical replication slot onto_cdc
  D->>K: one event per row change, in commit order
  K->>P: batch of events
  P->>P: which read-model documents does this touch?
  P->>PG: read those rows as they are now
  P->>ES: bulk index with an external version, delete what no longer exists
  P->>ES: refresh, write checkpoint
  P->>K: commit offsets
```

The event is only a signal of what changed. The projector rebuilds each affected document from the current rows, so an event applied twice, late, or out of order gives the same document. Three properties follow:

- **A crash replays safely.** Offsets are committed after the batch is in Elasticsearch. The last batch may be applied again, which changes nothing.
- **A stale write cannot win.** Every document is written with an external version taken before its rows were read. Elasticsearch refuses a write whose version is lower than the stored one, so a document built from an older read never overwrites one built from a newer read.
- **One topic, one partition.** All tables are routed into `onto.cdc` in commit order. The freshness marker and the derived history rely on that order.

### Which change rebuilds what

```mermaid
flowchart LR
  T1["assertions row"] --> F["fact document"]
  T1 --> E["entity documents<br/>of both ends, old and new"]
  T2["entities row"] --> E
  T2 --> F2["every fact of that entity<br/>(they carry its name and class)"]
  T3["evidence row"] --> F
  T3 --> D["document counts"]
  T4["mentions row"] --> E
  T4 --> D
  T5["review_tags row"] --> F & E & SC["schema document"]
  T6["review_items row"] --> F
  T7["documents row"] --> D
  T7 --> C["its passages"]
  T8["oplog row"] --> O["audit log document"]
  T8 -- "schema op" --> SC
  T8 -- "rename, move, merge, split" --> E & F2
  T9["entity_summaries row"] --> E
  T10["versions row"] --> V["version document, as it is"]
  T10 --> F & E & D
  T11["blobs row"] --> BL["source text by hash"]
```

The map is `Projector.affected()` in `src/ontosvc/search/project.py`. When a fact is pointed at another entity the stream does not carry the old row, so the projector reads the old ends from the fact document that is still in the index before it overwrites it.

### Deleting a source

George asked that deleting an original document cascades to everything derived from it. On the read side this works as follows: the delete event for the source removes its document and all its passages from the index at once. The evidence rows and the facts that are left without a source are removed or closed by the write side (the bitemporal thread owns those semantics); each of those changes arrives as its own event and the fact documents, entity counts and document counts follow. In the `versions` index nothing is deleted: the versions are closed, so a time-travel query still shows what was believed before the deletion. `test_deleting_a_source_removes_what_was_derived_from_it` covers this.

## Read models

Eight aliases, each over one physical index. Every document except a source text carries both time axes.

| Index | One document per | Used for | Notable fields |
| --- | --- | --- | --- |
| `onto-entities` | entity | entity list, search, duplicates, graph nodes | name and aliases (text, prefix, substring), class path, review status, fact count, source count, link degree, summary, name vector, where it is mentioned |
| `onto-facts` | fact | fact list, fact search, graph edges, quality | subject and object ids, names and class paths, property, sentence text, evidence quotes, source ids, confidence, state, review status, flags, vector |
| `onto-documents` | source | source list with highlighted passage | title, body, type, date, fact and entity counts |
| `onto-chunks` | passage | passage retrieval for agents | text, vector, source id and offsets |
| `onto-schema` | class or property | search box, schema search | label, aliases, definition, vector |
| `onto-oplog` | op log entry | entity history | targets, author, op |
| `onto-versions` | belief (one version of one row) | time travel | kind, logical id, data, valid and transaction periods; the whole row state and the four times exactly as written (not indexed) |
| `onto-blobs` | source text, by content hash | the text of a source or passage as a version names it, so a deleted source can be read at a point before its deletion | text (stored, not searched). A purge removes it |
| `onto-asof-<key>-*` | fact, entity, source, schema element, op log entry, as of one past point | the workbench reads at that point | the same documents as the live models. Built on demand, a few kept, see doc 14 |

Fact and entity documents also store the row exactly as a screen shows it (`view`, not indexed). A list request is therefore one Elasticsearch query and no database query. Class and property labels are filled in from the ontology at read time, so a rename shows at once.

Embeddings are computed in the service, not in Elasticsearch. The default embedder needs no model: it hashes words and character n-grams into 256 dimensions. It puts spelling variants and shared vocabulary close together, which is what entity lookup needs. It does not know that "cancel" and "terminate" mean the same. For that, install `ontosvc[embeddings]` and set `ONTOSVC_EMBEDDER=st:<sentence-transformers model>`, then run `ontosvc search reindex`. I did not evaluate a semantic model here.

## Hybrid search

```mermaid
flowchart LR
  Q["query"] --> L["BM25<br/>fuzzy, phrase, typed prefix"]
  Q --> EM["embed"] --> KN["nearest neighbours<br/>HNSW, cosine"]
  FI["filters: class, property, entity,<br/>review status, valid time, transaction time"] --> L & KN
  L -- "rank list" --> RRF["reciprocal rank fusion<br/>score = sum of 1 / (60 + rank)"]
  KN -- "rank list" --> RRF
  RRF --> B["token budget"] --> OUT["results, each with both time axes<br/>and, with trace, the rank in each list"]
```

- `GET /search?q=...` searches entities, facts, passages and the schema. Parameters: `kinds`, `mode` (`hybrid`, `lexical`, `vector`), `limit`, `class_id`, `property_id`, `entity_id`, `doc_id`, `review`, `valid_at`, `tx_at`, `valid_from`, `valid_to`, `tx_from`, `tx_to`, `budget_tokens`, `trace`.
- Both retrievers run in one `_msearch` round trip. The fusion is done in the service. Elasticsearch has its own RRF retriever, but it needs a paid licence; this runs on the free tier and on OpenSearch, and the trace can show which retriever found each result.
- A fact result carries its confidence, review status, proof count and up to three source quotes.
- `GET /search/similar/{entity_id}` returns likely duplicates of an entity: candidates by fuzzy name and by vector, then the same string test as before. The entity page uses it, which replaces a comparison against every other entity.

Agent tools on the MCP server (`ontosvc mcp`): `search`, `search_facts` (with filters, a token budget and a trace), `neighbours` (the graph around an entity, up to two steps) and `facts_as_of` (time travel).

## Two time axes

Valid time says when a fact holds in the world. Transaction time says when the system believed it. Every document in every index carries `valid_from`, `valid_to`, `tx_from`, `tx_to` as dates, and `valid` and `tx` as date ranges, half-open, with an open end meaning "still".

```mermaid
flowchart TB
  subgraph V["onto-versions: one document per belief"]
    A1["Acme, plan, Launch<br/>valid 2026-01-01 to 2026-06-01<br/>believed 2026-02-10 to 2026-07-02"]
    A2["Acme, plan, Launch<br/>valid 2026-01-01 to 2026-04-01<br/>believed 2026-07-02 onwards"]
    A3["Acme, plan, Summit<br/>valid 2026-04-01 onwards<br/>believed 2026-07-02 onwards"]
  end
  Q1["valid_at 2026-05-01<br/>tx_at 2026-03-01"] -- "Launch (what we believed then)" --> A1
  Q2["valid_at 2026-05-01<br/>no tx: current belief"] -- "Summit (what we believe now)" --> A3
  Q3["valid_from 2026-03-01, valid_to 2026-05-01<br/>tx_from 2026-01-01, tx_to 2026-12-31"] -- "all three: any overlap on both axes" --> A1 & A2 & A3
```

- A point (`valid_at`, `tx_at`) asks what held at that moment. A period (`_from`, `_to`) asks what held at any moment of it. Both work on each axis and can be combined.
- `GET /search/asof/{kind}` (kinds: `assertions`, `entities`, `evidence`, `review_tags`, and with the bitemporal write model `documents`, `class`, `property`) returns the beliefs of that kind. Facts come back with the entity names of the same transaction time.
- The current read models hold the current belief. A valid-time filter is applied to them directly. A transaction-time question is answered from `onto-versions`.

**Where the history comes from.** The bitemporal thread adds a `versions` table to Postgres: one row per belief with both periods and the full row state. When that table exists, Debezium captures it and its rows are indexed as they are (document id = `vid`), and a closed version arrives as an update of the same document. This was agreed with that thread and is covered by `test_a_versions_table_is_indexed_as_it_is` against the contract; it was then run against their code (PR 12) in a local merge of both branches: the whole suite passes there, including the change-stream test on the real stack, where the source deletion goes through their `DELETE /documents/{id}` cascade and Elasticsearch ends with the same lists and graph as Postgres. The merged result itself is not on `main` until both pull requests are.

**Requests that look at another point in time.** With the bitemporal write model, any GET can carry `valid_at` / `tx_at` and is then answered as of that point. Since 17 December 2026 these requests are served from Elasticsearch as well: the state at the point is read from the `versions` index, and the workbench reads get read models of that point built from it. Postgres is not queried. [14-past-reads-from-elasticsearch.md](14-past-reads-from-elasticsearch.md) describes how. `/search/asof/{kind}` and the `facts_as_of` tool keep answering version questions directly from the `versions` index.

Without a `versions` table (a database from before the bitemporal write model) the projector derives transaction-time history from the stream itself: each committed row state of a fact, entity, evidence row or review status becomes a version opened at its commit time and closed by the next. That derived history starts when the stream is switched on and lives only in Elasticsearch, so a routine `ontosvc search reindex` leaves the `versions` index alone.

## Reading your own write

Elasticsearch is eventually consistent, and George accepted that. One case still needs care: a person changes something and the list they return to must not show the old value.

```mermaid
sequenceDiagram
  participant B as Browser
  participant API as API
  participant PG as Postgres
  participant P as Projector
  participant ES as Elasticsearch
  B->>API: PATCH entity
  API->>PG: update row (commit)
  API->>PG: marker row: seq 42 (commit)
  API-->>B: 200, cookie onto_sync=epoch.42
  PG-->>P: the update, then marker 42, in commit order
  P->>ES: rebuilt documents, checkpoint seq 42
  B->>API: GET list (cookie says 42)
  API->>ES: checkpoint at 42 yet? wait up to ONTOSVC_SYNC_WAIT_MS
  API->>ES: query
  API-->>B: the list with the edit in it
```

Only a caller that just wrote waits, and only for its own write. A script can ask for the same with the header `x-onto-sync: now`. If the projector is down the read answers after the wait (1.5 s by default) with what the index has. The marker carries an epoch, so markers of a restored or recreated database are never confused with older ones still in the topic.

## Rebuilding without downtime

```mermaid
flowchart LR
  A["alias onto-facts"] --> O[("onto-facts-old<br/>serving")]
  RB["ontosvc search reindex"] -- "1 create, 2 fill from Postgres" --> N[("onto-facts-new")]
  P["Projector"] -- "writes to both while the rebuild runs" --> O & N
  RB -- "3 move alias, 4 drop old" --> A
  A -.-> N
```

A rebuild is needed after a mapping change, a change of embedder, or to repair an index. The stream keeps writing to every physical index of the model during the rebuild, and the external versions decide between a rebuilt and a streamed copy of the same document, so the new index misses nothing and never goes back to an older state. `test_rebuild_switches_over_and_never_loses_or_reverts_a_write` covers both.

## The instance graph on Elasticsearch

A fact that links two entities is an edge document with both end ids. A neighbourhood is a terms query on the ends; degrees, node totals and edge totals are aggregations. No request loads the graph.

- Up to 3,000 nodes under the current filters, the slice is ranked exactly as before (degree, then name) and every count is exact.
- Above that, the top slice comes from the aggregation alone: ties at the cut are broken by id, node and edge totals are estimates (HyperLogLog), and the class counts no longer narrow with the edge filters.
- At most 10,000 facts are read for the edges of one slice of up to 800 nodes.

## Running it

```bash
docker compose up -d            # Postgres, Elasticsearch, Kafka, Debezium Connect, API, one-shot setup, projector
docker compose up -d db api     # Postgres only: set ONTOSVC_ES_URL= (empty) and everything is served from the database
```

| Command | What it does |
| --- | --- |
| `ontosvc cdc setup` | Prepares Postgres (marker table, old-row images on four small tables), creates and fills the indices, registers the Debezium connector. Run it again after an upgrade that adds tables |
| `ontosvc cdc run` | The projector. Runs until stopped; several can run in one consumer group, one is active |
| `ontosvc cdc status` | Connector state, replication slot lag in bytes, the projector's checkpoint |
| `ontosvc cdc config` | Prints the connector configuration |
| `ontosvc search reindex [--kinds ...]` | Rebuilds read models into new indices and switches over |
| `ontosvc search status` | Index names, document counts against row counts |
| `ontosvc search query "text" --trace` | Hybrid search from the command line |

| Setting | Meaning | Default |
| --- | --- | --- |
| `ONTOSVC_ES_URL` | Elasticsearch address. Unset: no Elasticsearch | unset |
| `ONTOSVC_ES_API_KEY`, `ONTOSVC_ES_USER`, `ONTOSVC_ES_PASSWORD`, `ONTOSVC_ES_CA_CERTS` | Authentication and TLS | unset |
| `ONTOSVC_ES_PREFIX` | Index name prefix | `onto` |
| `ONTOSVC_EMBEDDER` | `hash`, `hash-<dims>` or `st:<model>` | `hash` |
| `ONTOSVC_KAFKA_BOOTSTRAP`, `ONTOSVC_CONNECT_URL` | Kafka and Kafka Connect | `localhost:29092`, `http://localhost:8083` |
| `ONTOSVC_CDC_DB_HOST`, `_PORT`, `_USER`, `_PASSWORD` | How Debezium reaches Postgres, when it differs from the service's own URL | from `ONTOSVC_DATABASE_URL` |
| `ONTOSVC_SYNC_WAIT_MS` | Longest wait for one's own write. 0 turns it off | 1500 |

The compose file is for development: Elasticsearch runs without security, Kafka with one broker, indices with one shard and no replica. For production, turn on TLS and an API key, give the indices replicas, give Debezium a database role that has only `REPLICATION` and `SELECT` on the captured tables, and watch the replication slot.

### What can go wrong

| Failure | What happens | What to do |
| --- | --- | --- |
| Projector stops | Reads keep working and go stale. Events wait in Kafka | Restart it; it resumes from its offset |
| Elasticsearch is down | The projector retries the batch with a growing pause, then exits. The workbench reads fail | Bring it back; the projector resumes. To serve from Postgres meanwhile, unset `ONTOSVC_ES_URL` |
| Debezium or Kafka is down | Postgres keeps the WAL for the slot, so the disk fills while it lasts | Alert on `lag_bytes` from `ontosvc cdc status`. Set `max_slot_wal_keep_size` in Postgres so a dead consumer cannot fill the disk, and reindex if the slot was dropped |
| An index is lost or wrong | | `ontosvc search reindex` rebuilds it from Postgres. The derived `versions` index is the exception: back it up with Elasticsearch snapshots |
| A table was added | Its changes are not captured | `ontosvc cdc setup` again: it updates the connector and restarts it |

## What changed for a user

- Search in the sources list now stems words: "renewal" also finds "renews" and "renewed". It finds more than before and never less.
- The search box ranks an exact name first, then names that start with the text, then names that contain it, as before.
- With several facts between the same two entities, which stance an edge of the graph shows can differ from before when the facts disagree. It depended on row order before and still does.
- After an edit, the next list load takes about 0.4 s longer than before, because it waits for the stream.

## Not moved

These still read Postgres and load tables. They were left out to keep this change reviewable; none of them blocks the rest.

- The team work queue, the conflicts page and the discussion screens (`team.py`). The quality page takes its conflict counts from there, so it is faster but not yet independent of the table size.
- The audit timeline (`/ui/history`) and the change set screens, which read the op log by sequence number.
- The source reader (`/ui/documents/{id}`) and the class and property detail pages, which read by key.
- SPARQL and the OWL export, which build an RDF graph in memory.
- Entity resolution inside a population run. It must see entities created earlier in the same run, which an index with a refresh interval cannot promise.

## How it was tested

| Test file | Needs | Covers |
| --- | --- | --- |
| `tests/test_search.py` | nothing | embedder, rank fusion, time filters, in-process hybrid search through the API, the dependency map, Debezium event decoding, connector configuration, MCP tools |
| `tests/test_elasticsearch.py` | Elasticsearch | every moved read compared with the database, the stream fed with hand-made Debezium events, cascade on source deletion, derived history and time travel on both axes, the `versions` table contract, rebuild and stale-write protection, and the reads at past points (doc 14) |
| `tests/test_cdc_e2e.py` | Postgres, Kafka, Debezium Connect, Elasticsearch | agents write to Postgres only and everything appears in Elasticsearch; read-your-own-write through the API; history from the stream; source deletion; rebuild while the stream runs |
| `tests/ui/*.js` | the compose stack and a browser | the four browser suites on the Elasticsearch path |
| `scripts/bench_reads.py` | Postgres, Elasticsearch | read latency on a synthetic knowledge base |

CI runs the first two in the main job (with an Elasticsearch service) and the third in its own job on the compose stack.

### Read latency

200,000 facts, 20,000 entities, 200,000 evidence quotes, 1,000 sources. Median of five requests on the Elasticsearch path and of two on the database path.

| Request | From Postgres (before) | From Elasticsearch | Faster by |
| --- | --- | --- | --- |
| Entities, first page | 3,645 ms | 40 ms | 90x |
| Entities, by fact count | 4,507 ms | 32 ms | 140x |
| Entities, name contains | 3,398 ms | 40 ms | 85x |
| Facts, newest | 6,717 ms | 53 ms | 127x |
| Facts, text and status filter | 5,086 ms | 91 ms | 56x |
| Facts of one entity | 385 ms | 31 ms | 12x |
| Facts, low confidence | 4,721 ms | 32 ms | 146x |
| Entity page | 1,129 ms | 108 ms | 10x |
| Graph, top 150 | 5,441 ms | 94 ms | 58x |
| Graph around one entity | 6,431 ms | 152 ms | 42x |
| Ontology map with counts | 3,151 ms | 108 ms | 29x |
| Quality page | 9,876 ms | 3,725 ms | 3x |
| Search box | 5,608 ms | 54 ms | 104x |

Hybrid search (`GET /search`, four read models, both retrievers) took 159 ms. The first build of all indices took 318 s for 661,044 documents, about 2,077 documents a second with the vectors computed on the way.

The quality page gains least because it still takes its conflict counts from a pass over the fact table (see [Not moved](#not-moved)).

The synthetic data has the shape of real output (six classes, seven properties, one evidence quote per fact) but random text, so the numbers say how the two paths scale with row count, not how relevant the results are. Both clients ran in process against local containers on a 4-core machine.
