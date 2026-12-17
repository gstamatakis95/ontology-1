# The bitemporal graph: two time axes on everything

Built on 16 December 2026. This is item 1 of the list in [10-hindsight-graphiti-features.md](10-hindsight-graphiti-features.md), taken further than that list proposed: the whole model is bitemporal, not only the read path. Everything here runs without a model call, and nothing in this document was measured with one.

## Result

| Asked for | What exists now |
| --- | --- |
| Two axes on everything | Every row of every table (facts, entities, evidence, mentions, documents, chunks, review statuses, review items, comments, merges, summaries, settings) and every class and property has a valid interval and a transaction interval. The only tables without versions are the three logs themselves |
| Nothing is overwritten | An update closes the open version and appends a new one. A delete closes the open version. 0 lost versions over 1,250 versions in the evaluation run |
| Change in the world against correction | An update with an effective date splits the timeline at that date and keeps both states as believed. A plain update is a correction: the old belief is closed on the transaction axis |
| Contradictions close valid intervals | A new value of a single-valued property ends the previous value on the day the new one starts, whatever order the sources arrive in |
| Valid time read from the text | A rule-based resolver turns "since March", "until the end of Q2", "three weeks ago", "from 1 May to 30 June" into intervals, relative to the date of the call. 51 of 51 labelled sentences |
| Queries at any point, over ranges, and diffs | `valid_at` and `tx_at` on every read of the API, the MCP tools, SPARQL and the OWL export; range, history, "what did we learn between" and diff endpoints |
| Source deletion cascades | Deleting a document closes its chunks, mentions and evidence, withdraws facts that have no other source, and re-dates facts that keep one. The earlier belief stays readable. `purge=true` also destroys the text |
| Near-duplicate facts | Merged into one fact that carries the evidence of all of them and the union of their intervals |
| Human edits stay locked, review does not block | Unchanged. An agent never closes or re-dates a fact a person locked; it raises a review item instead |
| As little Postgres as possible | Postgres keeps one append-only `versions` table (the record), the op log and a projection of current belief. The `versions` table is shaped as an outbox so that Debezium can ship it to Elasticsearch, one document per version |

Release gates: **17 of 17** temporal gates pass (`ontosvc eval-temporal`), the 13 knowledge gates still pass, the four synthetic-gold evaluations show no regression, and the test suite passes. The limits of these numbers are in [How it was measured](#how-it-was-measured).

## The two axes

```mermaid
quadrantChart
    title One fact on the plane
    x-axis "Earlier in the world" --> "Later in the world (valid time)"
    y-axis "We knew less" --> "We know more (transaction time)"
    quadrant-1 "What we believe now about now"
    quadrant-2 "What we believe now about the past"
    quadrant-3 "What we used to believe about the past"
    quadrant-4 "What we used to believe about the present"
```

- **Valid time** `[valid_from, valid_to)`: when the statement was true in the world. Read from the text when it says so, otherwise the date of the source.
- **Transaction time** `[tx_from, tx_to)`: when the service believed it. Set by the store, never by a caller, strictly increasing, microsecond precision.

Both intervals are half-open. A missing bound means unbounded. All values are ISO-8601 UTC strings, so they compare as text on any backend.

A point of the plane answers one question: "what did we believe at `tx_at` about the world on `valid_at`?" Leaving either out means "now".

Here is a real one from the demo data. The seat count of one account, valid time across, knowledge upward. The top row is the current belief: 73 seats until 15 March, then 404. Lower rows show what was believed before the later calls arrived.

![Two-axis chart of one property](img/temporal/temporal-plane.png)

## Storage

```mermaid
flowchart LR
  W["Any write<br/>Store.insert / update / delete<br/>apply_ops (schema)"] --> TX{{"one database transaction"}}
  TX --> V[("versions<br/>append-only, one row per version<br/>THE RECORD")]
  TX --> P[("existing tables<br/>= versions where tx_to is null<br/>projection of current belief")]
  TX --> B[("blobs<br/>source text by sha-256")]
  V -- "Debezium, outbox event router" --> K["Kafka"]
  K --> ES[("Elasticsearch<br/>one document per version<br/>valid and tx as date_range")]
  ES --> Q["Time-travel reads, ranges,<br/>timelines, diffs, search"]
  P --> N["Present-time reads and<br/>transactional checks"]
```

The `versions` table:

| Column | Meaning |
| --- | --- |
| `vid` | Id of this version (the Elasticsearch document id) |
| `kind`, `id` | Which table and which row. `class` and `property` for schema elements |
| `valid_from`, `valid_to` | Valid interval |
| `tx_from`, `tx_to` | Transaction interval. `tx_to` null means still believed |
| `data` | The whole row as JSON |
| `author_kind`, `author`, `reason` | Who changed it (agent, person, system) and why |
| `prev_vid` | The version this one replaced |

What stays in Postgres and why:

| In Postgres | Why it cannot move |
| --- | --- |
| `versions` | The write must be atomic with the lock and version checks. It is append-only and can be partitioned by `tx_from` and pruned once Elasticsearch has it (pruning is not built) |
| `oplog` | Schema versioning and optimistic concurrency |
| Current projection | Lock checks, uniqueness, and the joins a population run needs while it writes |
| `blobs` | Source text, stored once per content hash so that versions stay small |

Everything else can be answered from the version documents. The mapping and the query that reproduces a snapshot are in `bitemporal.ES_MAPPING`, `es_doc` and `es_query`, and `GET /temporal/es` returns them. A snapshot is two range filters:

```json
{"query": {"bool": {"filter": [
  {"term": {"kind": "assertions"}},
  {"range": {"tx":    {"gte": "2026-06-01T00:00:00Z", "lte": "2026-06-01T00:00:00Z", "relation": "contains"}}},
  {"range": {"valid": {"gte": "2026-04-15", "lte": "2026-04-15", "relation": "contains"}}}]}}}
```

Time-travel reads on the ordinary routes are served by the store itself ([see the limits](#limits)): it materialises the requested point from `versions` into a temporary SQLite database, keeps the last eight points, and every existing query runs against it unchanged. That is why all existing endpoints gained time travel without being rewritten.

## Correction or change in the world

```mermaid
flowchart TB
  subgraph C["Correction: update(...)"]
    direction LR
    c1["v1: plan = Starter<br/>valid 10 Jan →<br/>tx 09:00 → 09:30"] --> c2["v2: plan = Scale<br/>valid 10 Jan →<br/>tx 09:30 →"]
  end
  subgraph E["Change in the world: update(..., _effective='2026-04-01')"]
    direction LR
    e1["v1: plan = Starter<br/>valid 10 Jan →<br/>tx 09:00 → 09:30"] --> e2["v2: plan = Starter<br/>valid 10 Jan → 1 Apr<br/>tx 09:30 →"]
    e1 --> e3["v3: plan = Scale<br/>valid 1 Apr →<br/>tx 09:30 →"]
  end
```

A correction says "we were wrong": the old version is closed on the transaction axis and is only visible to someone looking at earlier knowledge. A change in the world says "it was true, then it changed": both slices are believed now, with disjoint valid intervals. The invariant checked after every evaluation step is that no two versions of one thing that are believed at the same moment overlap in valid time.

Schema follows the same rule. A class or property has a valid interval; a schema operation can carry `effective`; a deprecation with an effective date ends the element's validity on that day, and a view of an earlier day still shows it.

## Timelines for single-valued properties

```mermaid
sequenceDiagram
  participant D1 as Call, 25 Jan
  participant D2 as Call, 15 Mar
  participant D3 as Call, 20 Feb (arrives last)
  participant T as Timeline of "seat count"
  D1->>T: 73
  Note over T: 73 from 25 Jan, open
  D2->>T: 404
  Note over T: 73 from 25 Jan to 15 Mar<br/>404 from 15 Mar, open
  D3->>T: 120
  Note over T: 73 from 25 Jan to 20 Feb<br/>120 from 20 Feb to 15 Mar<br/>404 from 15 Mar, open
```

A new statement ends the value that holds on the day it starts, and ends itself where the next known value starts. The result does not depend on arrival order (gate B4). Three cases go to a reviewer instead of being resolved: two values that start on the same day, a statement with no known start that overlaps another, and any change that would touch a fact a person locked. A denial ("no longer on Scale") closes the matching fact on the stated day. A repeat of the same value extends the interval and adds its evidence; it does not create a second fact.

## Reading time from the text

`temporal.resolve(text, ref_date)` returns an interval, the rule that fired and the phrase. It has no model call. It reads a date only when a cue word ties it to the statement, so a bare date elsewhere in the sentence is ignored.

| Wording | Reading (call on 10 June 2026) |
| --- | --- |
| "on Scale since March" | from 2026-03-01 |
| "until the end of Q2" | to 2026-07-01 |
| "three weeks ago they moved to Scale" | from 2026-05-20 |
| "from 1 May to 30 June" | 2026-05-01 to 2026-06-30 ("to" and "until" exclude the day, "through" includes it) |
| "for the last two months" | from 2026-04-10 |
| "the contract expires on 19 October 2027" (property: expiry date) | the date is the value, not the validity |

The backend contract has optional `valid_from` and `valid_to` on each extracted fact, so a model backend can supply them and they take precedence. Since 17 December 2026 the Claude prompts ask for them and a live run checked the result: see [14](14-valid-time-from-claude-and-es-time-travel.md).

## Source deletion

```mermaid
flowchart TB
  D["DELETE /documents/{id}"] --> X["Close document, segments, chunks,<br/>mentions, evidence (transaction axis)"]
  X --> F{"Does the fact have<br/>other evidence?"}
  F -- "no, agent fact" --> R["Status retracted<br/>timeline neighbours rejoined"]
  F -- "no, a person locked or wrote it" --> H["Kept, review item 'orphaned'"]
  F -- "yes" --> K["Kept, start re-dated to the<br/>earliest remaining source"]
  X --> EN["Entities with nothing left: orphaned"]
  R & K --> S["Summaries and contradiction links<br/>told through on_facts_removed"]
  D -. "purge=true" .-> PG["Text blobs and quotes destroyed.<br/>Structure of history remains"]
```

A view at a time before the deletion shows the document, its text and the facts exactly as they were. Purge is the only operation in the service that destroys information, and it is opt-in per call.

## Near-duplicate facts

Two facts are duplicates when they have the same subject, property, assertion status and normalised value (numbers, dates and case are normalised; object values compare by entity after entity merges). The survivor is the locked one if any, else the oldest. It receives the evidence of the others, the union of adjoining intervals and the summed support. The others get status `merged` and a pointer `merged_into`, so history and old links still resolve. It runs at the end of every population run and after an entity merge; `GET /temporal/duplicates` lists what it would do and `POST /temporal/duplicates/merge` runs it.

## Reading

| Surface | What was added |
| --- | --- |
| Every existing GET | `?valid_at=` and `?tx_at=`, or headers `X-Valid-At` and `X-Tx-At`. Writes at another time return 409 |
| `/temporal/snapshot/{kind}` | Rows of one kind at a point |
| `/temporal/history/{kind}/{id}` | Every version of one thing, with who and why and which fields changed |
| `/temporal/range` | Everything valid at some time within a range (Allen relation to the range included) |
| `/temporal/learned` | What we learned between two transaction times |
| `/temporal/diff` | Added, removed and changed between any two points |
| `/temporal/timeline/{entity}` | Lanes per property for the timeline view |
| `/temporal/plane/{entity}/{property}` | Rectangles for the two-axis chart |
| `/temporal/facts/{id}/validity`, `/temporal/entities/{id}/validity` | A person sets when something was true (locks it) |
| `/temporal/check` | The three invariants, for monitoring |
| `/temporal/sparql`, `/temporal/export` | SPARQL at a point or over full history; Turtle of a point or of all versions |
| MCP | `valid_at` and `tx_at` on `get_ontology`, `search_entities`, `get_entity`, `sparql`; new tools `fact_history`, `entity_timeline`, `diff_points`, `what_changed`, `facts_in_range` |

In RDF, the history export writes one `rdf:Statement` per fact version with `bt:validFrom`, `bt:validTo`, `bt:txFrom`, `bt:txTo` (namespace `https://ontosvc.example/bitemporal#`) and PROV attribution. A point export is a plain graph of what held there. Classes and properties carry their validity as annotations.

```mermaid
flowchart LR
  R["Request<br/>?valid_at=2026-04-15"] --> M["TimeTravel middleware<br/>sets the view for the request"]
  M --> S["Store reads<br/>rows / get / count / ontology"]
  S -- "no view" --> P[("current projection")]
  S -- "view" --> SN[("snapshot of that point<br/>from versions")]
  M -- "POST, PUT, DELETE under a view" --> E["409: the past is read-only"]
```

## In the workbench

A clock in the top bar moves the whole workbench to another day in the world, another state of knowledge, or both. Every page, including the graph, then shows that point and editing is switched off until "Back to now".

![Workbench at another day](img/temporal/temporal-timebar.png)

![Graph at another day](img/temporal/temporal-graph.png)

Each entity page has a timeline: one lane per property, one bar per period, ended periods faded. The slider under it replays what was known, step by step. Clicking a bar opens the history of that fact, where a person can set when it was true.

![Entity timeline](img/temporal/temporal-timeline.png)

![History of a fact](img/temporal/temporal-fact-history.png)

The Time page compares two points and lists what appeared, went away and changed.

![Compare two points](img/temporal/temporal-compare.png)

## How it was measured

`ontosvc eval-temporal` builds a world of accounts whose plan, seat count, owner and feature use change on known days, writes 80 dated calls about it, and reads them with the offline backend: once in date order, then in four shuffled orders. During the run a simulated reviewer edits 13 facts, one document is deleted and duplicates are planted.

| Gate | Kind | Value | Threshold |
| --- | --- | --- | --- |
| B1 Nothing is lost: versions are only appended or closed | hard | 0 violations | 0 |
| B2 No point of the plane has two states; tables equal the open versions | hard | 0 | 0 |
| B3 The past is reproducible: as-of at each of 80 steps equals what was recorded then | hard | 0 mismatches | 0 |
| B4 Arrival order does not change the valid-time result | hard | 0 of 4 orders differ | 0 |
| B5 A person's edit is never overwritten by an agent | hard | 0 of 13 | 0 |
| B6 One value at a time for single-valued properties | hard | 0 | 0 |
| B7 Diff between two points turns one snapshot into the other | hard | 0 of 25 pairs | 0 |
| B8 Source deletion cascades and keeps the earlier belief | hard | 0 | 0 |
| B9 Duplicates merged with all evidence kept | hard | 0 left, 78 of 78 evidence | 0 |
| B10 An effective-dated change shows the old state before its day | hard | pass | pass |
| B11, B12 Valid intervals exactly right, precision and recall | soft | 1.00, 1.00 (54 of 54) | 0.95 |
| B13 As-of accuracy along valid time | soft | 1.00 (169 probes) | 0.97 |
| B14 As-of accuracy on both axes | soft | 1.00 (1,140 probes) | 0.97 |
| B15, B16 Ended facts are closed, precision and recall | soft | 1.00, 1.00 (30 closed) | 0.95 |
| B17 Time expressions resolved | soft | 1.00 (51 of 51) | 0.90 |

Read these numbers for what they are:

- The hard gates are properties of the storage engine and hold for any data. They are the meaningful part.
- The soft gates are perfect because the world, the wording of the calls and the rules were written together, and the offline backend reads that wording reliably. They show the rules do what they are meant to do. They are not an estimate of accuracy on real calls.
- The 51 time expressions are not held out. 8 were added after the resolver was written (it got 0.83 on the set at that point and was extended until it reached 1.0), and 5 more after writing this document showed that "until the end of June" was read as 1 June. Expect more wordings like that on real calls.
- No model was called for the numbers in this document. How well Claude extracts valid times was measured afterwards: see [14](14-valid-time-from-claude-and-es-time-travel.md).

Also run on the final code: `pytest` (all pass, Postgres test skipped locally and run in CI), `ontosvc eval-knowledge` (all gates), the four synthetic-gold evaluations against their committed baselines (no regression; calibration error moved slightly because the calibrator now sees a temporal feature), and `node tests/ui/temporal.js` (13 checks in a browser). CI now runs `ontosvc eval-temporal --strict`.

## Limits

- **Elasticsearch serves only part of time travel.** The change stream of [12-elasticsearch-and-cdc.md](12-elasticsearch-and-cdc.md) indexes `versions` one document per version and answers transaction-time questions at `GET /search/asof/{kind}`. A request with `valid_at` or `tx_at` on the ordinary routes is still served by the store, which rebuilds the point from `versions`; that costs time proportional to the table size on first use of each point. The two were run together in the test suite, not under load.
- `versions`, `oplog` and `blobs` are logs and are not versioned themselves. Team presence pings and token hashes are deliberately left out of versions.
- An effective date for a row cannot be in the future.
- Which of two same-day values wins is not decided by the service; it asks. Those conflicts depend on arrival order, the committed timeline does not.
- Entity merges, fact links and summaries from the knowledge passes are versioned on both axes as rows, but their own logic reasons on transaction time only.
- The team pages (`/ui/team/...`) always show the present.
- Done since: the Claude prompts ask for valid times, and time-travel reads come from Elasticsearch when it is configured ([14](14-valid-time-from-claude-and-es-time-travel.md)).
- All data is synthetic.

## Where the code is

| File | Holds |
| --- | --- |
| `store.py` | `versions`, views, `acting`, effective-dated updates, `close_valid`, snapshots |
| `bitemporal.py` | Interval arithmetic, `Temporal` (snapshot, history, range, learned, diff, check), Elasticsearch mapping |
| `temporal.py` | Time-expression resolver |
| `population.py` | Valid time of new facts, timeline reconciliation |
| `dedupe.py`, `cascade.py` | Duplicate merging, source deletion |
| `temporal_api.py`, `mcp_server.py`, `export.py` | API, MCP tools, RDF |
| `evals/temporal.py`, `tests/test_bitemporal.py`, `tests/ui/temporal.js` | Gates and tests |
| `static/app/js/temporal.js` | Time bar, timeline, two-axis chart, compare page |

Try it: `ontosvc demo --db sqlite:///t.db --domain temporal --port 8765`, then open an account and move the clock.
