# Valid time read by Claude

Built on 17 December 2026. This closes one of the two gaps left after the bitemporal graph ([13](13-bitemporal.md)): the Claude backend now reads **when each fact holds** while it extracts the fact. Before, valid time came only from a rule-based reader that looks at the one sentence quoted as evidence. The other gap, time-travel reads served from Elasticsearch, is document 14.

It was checked with a live run that cost $0.37, which brings the total to $96.70 of the $100 budget.

## Results in one table

| Question | Result |
| --- | --- |
| Valid time on calls as people talk (43 statements) | Claude 98% exact, rules 58% |
| Valid time on the rule reader's own sentences (32 statements) | Claude 97% exact, rules 100% |
| Temporal gates end to end with Claude extracting (80 dated calls) | 17 of 17, every interval exact (first run 13 of 17, see below) |
| Offline regression (four baselines, 17 temporal gates, knowledge gates, full test suite) | unchanged, all pass |

## What changed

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

## Checks on what the model returns

A valid time is kept only if all of these hold. Otherwise it is dropped and counted (`ClaudeBackend.time_stats`), and the rules get their turn for that fact.

| Check | Dropped as |
| --- | --- |
| Both days parse as dates | `bad_date` |
| `valid_from` is before `valid_to` | `empty_interval` |
| `time_phrase` is present and occurs in the text | `no_phrase` |
| The phrase is not the fact's own value | `phrase_is_value` |

In the live runs Claude returned 102 valid times across the benchmark and none failed a check.

## Who is believed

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

## Evaluation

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

## What the numbers do and do not show

- I changed the prompt twice after seeing results: once so that the quote stays the sentence that names the fact when the time is elsewhere (the fact was otherwise dropped by the grounding filter), and once for "as of". Both sets were re-run after each change. The numbers above are from the final prompt, so they are tuned on these sets, not held out.
- The sets are small and synthetic, and I wrote the expected answers. 43 statements give a wide interval: 42 of 43 is 98%, with a 95% interval of roughly 88% to 100%.
- Results vary between runs. The natural set scored 40 of 42, 42 of 43 and 42 of 43 over three runs, with a different miss each time.
- The rule reader stays better on its own sentences by one statement. It also stays in the pipeline, for the heuristic backend and as the fallback.
- No real customer calls were used (none exist in this project). Long, messy calls with several dates per turn are untested.

## How to run

```
# valid time: rules against Claude (about 190 small Haiku calls, 7 cents)
ANTHROPIC_API_KEY=... ONTOSVC_BUDGET_USD=1 ontosvc eval-valid-time --backend claude
python scripts/valid_time_figure.py

# temporal gates with Claude extracting (about 400 Haiku calls, 8 cents, 40 minutes)
ANTHROPIC_API_KEY=... ONTOSVC_BUDGET_USD=1 ontosvc eval-temporal --backend claude
```

Results: `eval_results/valid-time-claude.json`, `eval_results/temporal-claude.json` (final run) and `eval_results/temporal-claude-first-run.json`.

## Not done

- A held-out or real-data measurement of valid-time extraction.
- Valid time in open-schema discovery is asked for but not used: discovery reads types and predicates, not intervals.
