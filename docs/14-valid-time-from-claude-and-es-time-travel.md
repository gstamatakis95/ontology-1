# Valid time read by Claude, and time travel served from Elasticsearch

Built on 17 December 2026. This closes the two gaps left after the bitemporal graph ([13](13-bitemporal.md)) and the Elasticsearch read side ([12](12-elasticsearch-and-cdc.md)):

1. The Claude backend now reads **when each fact holds** while it extracts the fact. Before, valid time came only from a rule-based reader that looks at the one sentence quoted as evidence.
2. A request that looks at another point in time (`valid_at`, `tx_at`) is now answered from the **Elasticsearch `versions` index** on every route. Before, it was rebuilt from the `versions` table in Postgres.

Both were checked with a live run. It cost $0.37, which brings the total to $96.70 of the $100 budget.

## Results in one table

| Question | Result |
| --- | --- |
| Valid time on calls as people talk (43 statements) | Claude 98% exact, rules 58% |
| Valid time on the rule reader's own sentences (32 statements) | Claude 97% exact, rules 100% |
| Temporal gates end to end with Claude extracting (80 dated calls) | 17 of 17, every interval exact (first run 13 of 17, see below) |
| Time travel from Elasticsearch against Postgres | identical at 500+ points of the plane and on 12 routes at 6 points |
| Whole path Postgres, Debezium, Kafka, Elasticsearch | passes, time travel included |
| Offline regression (four baselines, 17 temporal gates, knowledge gates, full test suite) | unchanged, all pass |

## Part 1: valid time read by Claude

### What changed

```mermaid
flowchart LR
  T["Chunk of a call or page<br/>+ date of the document"] --> X["Claude extraction (Haiku)<br/>fact + quote +<br/>valid_from, valid_to, time_phrase"]
  X --> G{"Time well formed<br/>and grounded?"}
  G -- "yes" --> M["time_read = read"]
  G -- "no time given" --> N["time_read = none"]
  G -- "failed a check" --> D["time_read = dropped"]
  M --> P["Population"]
  N --> P
  D --> P
  H["Heuristic backend<br/>(does not read time)"] -- "time_read unset" --> P
  P --> S[("Fact with valid interval<br/>and who read it")]
```

The extraction prompt has one new rule, *Valid time*, and each fact in the answer has three new fields:

| Field | Meaning |
| --- | --- |
| `valid_from` | First day the fact held, `YYYY-MM-DD`, empty when the text does not say |
| `valid_to` | First day it no longer held (half-open, as everywhere in the model) |
| `time_phrase` | The words of the text that give the time, copied verbatim |

The rule gives Claude the same conventions the rule-based reader follows, so the two can be compared and can stand in for each other: a month, quarter or year stands for its first day, "until 30 June" ends on 30 June and "through 30 June" on 1 July, "no longer" with no date ends on the document date, and a date that is the fact's own value (a renewal date) is never its valid time. The date of the document was already in the request.

What Claude can do that the rules cannot:

- The time is in **another sentence or said by the other speaker**. "When did Brightwater Energy move to Scale?" "On the 14th of April."
- **A change dates two facts**. "Switched from Launch to Scale on 2 May" ends the Launch fact and starts the Scale fact. The rules gave both the same start.
- **Free wording**: "a fortnight ago", "the day before yesterday", "for about three months now", "until we matched the price in May".
- **Saying that there is no time.** "Juniper Labs has been with us since 2021 and is on Scale" says nothing about when the plan started. The rules date the plan from 2021.

### Checks on what the model returns

A valid time is kept only if all of these hold. Otherwise it is dropped and counted (`ClaudeBackend.time_stats`), and the rules get their turn for that fact.

| Check | Dropped as |
| --- | --- |
| Both days parse as dates | `bad_date` |
| `valid_from` is before `valid_to` | `empty_interval` |
| `time_phrase` is present and occurs in the text | `no_phrase` |
| The phrase is not the fact's own value | `phrase_is_value` |

In the live runs Claude returned 102 valid times across the benchmark and none failed a check.

### Who is believed

```mermaid
flowchart TD
  A["Fact from the backend"] --> B{"Property is date-valued?"}
  B -- "yes" --> Z["No valid time from wording:<br/>holds from the day of the source"]
  B -- "no" --> C{"time_read"}
  C -- "read" --> R["Use the backend's interval<br/>rule = backend, or backend+until when it read an end"]
  C -- "none" --> Z
  C -- "dropped, or unset<br/>(backend does not read time)" --> Q["Rule-based reader on the quote"]
  Q -- "found" --> U["Use the rules' interval"]
  Q -- "nothing" --> Z
```

The important decision is the `none` branch. My first version let the rules fill in whenever Claude gave no time. The live run showed that this is worse than either reader alone on statements that have no time: the rules invented a time for 5 of 7 of them, each from a date that belongs to something else in the sentence. So Claude's "no time" is now believed, and the rules read only when the backend does not read time at all or its reading failed a check.

`ONTOSVC_TIME_SOURCE` changes this: `backend` (default), `rules` (ignore the model's reading), `both` (rules also fill the gaps). `ONTOSVC_EXTRACT_VALID_TIME=0` removes the rule and the fields from the request. With it off the request is byte for byte what it was before, so earlier cached answers and the evaluations recorded from them still replay.

The stored fact keeps who read its time (`features.temporal`: the rule name and the phrase), which the fact history panel shows.

### Evaluation

`ontosvc eval-valid-time` (new, `evals/valid_time.py`). Two sets of dated snippets with the expected interval of each statement:

- **natural**: 42 short calls, 43 statements, written the way people talk. Written before the first model run.
- **plain**: the 51 sentences that specify the rule reader. 32 of them state a fact of the schema and are scored.

Each snippet is extracted once by Claude under the gold schema. Every fact that comes back is then timed by each reader, so the readers are compared on the same facts. A statement counts as right only when every fact about it carries exactly the expected interval.

![Exact valid-time accuracy per reader](img/valid-time/readers.png)

| Set | Reader | Exact | Statements that have a time | Statements that have none |
| --- | --- | --- | --- | --- |
| natural | rules only | 58.1% (25 of 43) | 63.9% of 36 | 28.6% of 7 |
| natural | Claude (the default) | 97.7% (42 of 43) | 100% of 36 | 85.7% of 7 |
| natural | Claude, rules fill every gap | 88.4% (38 of 43) | 100% of 36 | 28.6% of 7 |
| plain | rules only | 100% (32 of 32) | 100% of 27 | 100% of 5 |
| plain | Claude (the default) | 96.9% (31 of 32) | 96.3% of 27 | 100% of 5 |
| plain | Claude, rules fill every gap | 100% (32 of 32) | 100% of 27 | 100% of 5 |

The two misses in the final run: "Juniper Labs has been with us since 2021 and is on Scale" (Claude dated the plan from 2021, the same mistake the rules make; it got this one right in the two earlier runs) and "Acme will be on Summit by the end of June" (no time given).

**End to end.** `ontosvc eval-temporal --backend claude` reads the 80 dated calls of the temporal world one at a time with Claude extracting, in five arrival orders, with a person's edits, a merge and a source deletion in between.

| Run | Gates | Intervals exactly right | As-of accuracy, valid time | As-of accuracy, both axes |
| --- | --- | --- | --- | --- |
| First | 13 of 17, all 10 hard gates pass | 50 of 54 (0.926, gate 0.95) | 0.953 (gate 0.97) | 0.960 (gate 0.97) |
| After one prompt change | 17 of 17 | 54 of 54 | 1.0 | 1.0 |

The four misses of the first run were one pattern: "has 96 seats as of 2026-02-08". Claude left the time empty for an attribute value with an ISO date, while it read "as of 16 March 2026" correctly. The prompt now names "as of" as a start for relations and attribute values alike.

### What the numbers do and do not show

- I changed the prompt twice after seeing results: once so that the quote stays the sentence that names the fact when the time is elsewhere (the fact was otherwise dropped by the grounding filter), and once for "as of". Both sets were re-run after each change. The numbers above are from the final prompt, so they are tuned on these sets, not held out.
- The sets are small and synthetic, and I wrote the expected answers. 43 statements give a wide interval: 42 of 43 is 98%, with a 95% interval of roughly 88% to 100%.
- Results vary between runs. The natural set scored 40 of 42, 42 of 43 and 42 of 43 over three runs, with a different miss each time.
- The rule reader stays better on its own sentences by one statement. It also stays in the pipeline, for the heuristic backend and as the fallback.
- No real customer calls were used (none exist in this project). Long, messy calls with several dates per turn are untested.

## Part 2: time travel served from Elasticsearch

### Before and after

```mermaid
flowchart LR
  subgraph Before
    Q1["GET any route<br/>?valid_at / ?tx_at"] --> V1["store.view(point)"]
    V1 --> PG1[("Postgres<br/>versions table")]
    PG1 --> SN1["Snapshot of the tables<br/>at that point"]
    SN1 --> R1["Route answers"]
  end
  subgraph After
    Q2["GET any route<br/>?valid_at / ?tx_at"] --> V2["store.view(point)"]
    V2 --> RD["store.reader<br/>(EsTemporal)"]
    RD --> ES[("Elasticsearch<br/>versions index")]
    ES --> SN2["Snapshot of the tables<br/>at that point"]
    SN2 --> R2["Route answers"]
    RD -. "index behind or unreachable" .-> PG2[("Postgres<br/>versions table")]
  end
```

`search/history.py` adds `EsTemporal`, a reader with the same methods as `bitemporal.Temporal` (snapshot, get, history, range, learned, axes, diff). When Elasticsearch is configured the service installs it as `store.reader`. Three things read through it:

- the snapshot that every route uses under a view (`Store._snapshot`), so all workbench and API routes with `valid_at` or `tx_at`;
- the `/temporal/*` read routes (history, range, learned, diff, axes, timeline, plane, snapshot);
- the MCP tools that read history.

Writes, and the invariant check `/temporal/check`, always use the table.

### Why the answers are identical and not just close

| Problem | What is done |
| --- | --- |
| Elasticsearch keeps dates to the millisecond. The store ticks in microseconds, and a valid-time bound can be a plain day, which sorts before every instant of that day. | Elasticsearch is asked a slightly wider question (`<=` and `>=` at its own resolution). The exact half-open test is then made in the reader on the original strings, the way SQL makes it. |
| The version document held only a flattened part of the row. | Each version document now carries the full row in `row` (returned, never indexed). A snapshot is rebuilt from what Elasticsearch returns alone. |
| Two versions of one thing can begin at the same instant (an effective-dated change writes two valid-time slices). Their order was undefined. | Both readers break ties the same way: valid time, then version id. |
| A version that began and ended within one millisecond is an empty date range, which Elasticsearch refuses. This could fail an index write on main. | Such a version is given that one millisecond in the range field. The exact test still uses the original strings. |

### Freshness

```mermaid
sequenceDiagram
  participant R as Route under a view
  participant E as EsTemporal
  participant ES as Elasticsearch
  participant PG as Postgres
  R->>E: snapshot(kind, valid_at, tx_at)
  E->>ES: newest version in the index?
  alt tx_at is before the newest indexed version
    Note over E: The stream is ordered, so the index is complete up to there. No look at Postgres.
  else latest belief, or tx_at beyond the index
    E->>PG: max(tx_from), max(tx_to) (two index lookups)
    loop until caught up or ONTOSVC_SYNC_WAIT_MS
      E->>ES: newest version now?
    end
  end
  alt caught up
    E->>ES: versions at the point (paged)
    ES-->>E: rows
    E-->>R: exact snapshot
  else still behind, or any Elasticsearch error
    E->>PG: same query on the versions table
    PG-->>E: rows
    E-->>R: exact snapshot (counted as fallback)
  end
```

The index is eventually consistent, and the store keeps a snapshot once it is built. So a snapshot of the latest belief must not be built from an index that has not seen the latest write. The reader checks that first and uses the table if the index stays behind. `GET /temporal/es` reports who answers and how often each did (`served_by`, `answers`).

### What still reads Postgres

| Read | Why |
| --- | --- |
| The freshness check: two `max()` lookups on indexed columns | Only for the latest belief. A past point the index covers needs none. |
| Source text of documents and chunks (`blobs`, by content hash) | Versions name text by hash. It is a key lookup. |
| The op log, for the ontology as of a point | The op log is part of the transactional core by decision. |
| Full history export (`/temporal/export`, SPARQL over history) | Bulk export was not moved in doc 12 either. |

The snapshot itself is still a copy of the tables at one point, held by the service (up to 8 points). That design is unchanged. A list under time travel therefore loads the kind it needs at that point once, then answers from the copy. Answering each list directly from the `versions` index, without the copy, would need the workbench read models rebuilt per version and is not done.

### Upgrade step

Existing version documents have no `row`. Until the index is rebuilt the reader notices, falls back to the table and logs it once:

```
ontosvc search reindex versions
```

`ONTOSVC_ES_TIME_TRAVEL=0` keeps time travel on the table.

### Checks

| Test | What it shows |
| --- | --- |
| `test_version_reads_from_elasticsearch_equal_the_table` | Snapshots of 6 kinds at 500+ points, including points exactly on, one microsecond before and one after version boundaries; history, get, range, learned, axes and diff. Equal to the table, with no fallback. |
| `test_every_route_answers_the_same_about_the_past_from_elasticsearch` | 12 workbench and API routes at 6 points of the plane, plus 5 `/temporal` routes: same JSON from a service on the table and a service on Elasticsearch. |
| `test_an_index_that_is_behind_does_not_answer_for_the_latest_belief` | After a write the index has not seen, the latest belief comes from the table and is right. A past point is still served from the index. |
| `tests/test_cdc_e2e.py` (extended) | With the index filled by Debezium from Postgres: snapshots, history and axes from Elasticsearch equal the table, with no fallback. |

The history used in the first three is a set of dated calls read out of order, a person's edits, an effective-dated rename and a source deletion.

Two defects on main came up and are fixed here: the same-millisecond range above, and `GET /temporal/axes`, which failed on Postgres (a `GROUP BY` the database refused; SQLite accepted it, so no test caught it).

## How to run

```
# valid time: rules against Claude (about 190 small Haiku calls, 7 cents)
ANTHROPIC_API_KEY=... ONTOSVC_BUDGET_USD=1 ontosvc eval-valid-time --backend claude
python scripts/valid_time_figure.py

# temporal gates with Claude extracting (about 400 Haiku calls, 8 cents, 40 minutes)
ANTHROPIC_API_KEY=... ONTOSVC_BUDGET_USD=1 ontosvc eval-temporal --backend claude

# time travel from Elasticsearch
ONTOSVC_TEST_ES_URL=http://localhost:9200 pytest tests/test_elasticsearch.py
```

Results: `eval_results/valid-time-claude.json`, `eval_results/temporal-claude.json` (final run) and `eval_results/temporal-claude-first-run.json`.

## Not done

- Lists under time travel answered straight from the `versions` index, without the per-point copy.
- Pruning of the `versions` table once Elasticsearch has it.
- A held-out or real-data measurement of valid-time extraction.
- Valid time in open-schema discovery is asked for but not used: discovery reads types and predicates, not intervals.
