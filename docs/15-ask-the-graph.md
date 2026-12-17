# Ask the graph

Built on 17 December 2026. The workbench has a new screen, **Ask**: a question in plain words, an answer made only of facts on record, and beside it those facts with the sentences they came from. It understands time on both axes: "which plan was Juniper Retail on in March?" is about the world, "what did we believe on 1 April about its plan?" is about our own knowledge.

No model is called. Understanding the question, reading the graph and writing the answer are rules, so an answer costs nothing and is the same every time. A model can optionally word the answer from the same numbered facts; that path is built, tested with a stand-in, and was checked live on five questions (see [The model writer](#the-model-writer)).

![A question about a day in the world, answered with one cited fact and its two quotes](img/ask/02-a-day-in-the-world.png)

## Result

| Question | Answer | How it was checked |
| --- | --- | --- |
| Does every statement carry a citation, and every citation its quotes? | Yes. In every answer the numbers in the text are exactly the numbers of the facts listed, every list line has one, and every cited fact has at least one quote with its source and character span | `test_every_statement_is_cited_and_every_citation_has_its_quotes` |
| Is a time in the question read on the right axis? | Yes, on 15 phrasings: month names with and without a year, ISO and written dates, quarters, "two weeks ago", "before June", belief wording ("what did we believe / know / the system say"), and both axes in one question | `test_time_expressions_land_on_the_right_axis` |
| Does past belief differ from present belief where it should? | Yes. On 1 April 2026 the knowledge base held nothing about which features Juniper Retail uses (that call was read in September); the answer says so and shows today's belief beside it | `test_what_we_believed_differs_from_what_we_know` |
| Does it refuse to make things up? | Yes. An unknown subject gets "No fact on record answers this" and no citation; a date before the first record gets the date of the first record; an ambiguous name gets a choice | `test_unknown_ambiguous_misspelt_and_follow_ups` |
| Do answers from Elasticsearch equal answers from the database? | Yes. Same status, text, comparison, cited facts, quote counts and learned dates on 9 questions, past points included, on Elasticsearch 9.5.8 | `test_answers_from_elasticsearch_equal_answers_from_the_database` (runs when `ONTOSVC_TEST_ES_URL` is set, as in CI) |
| Can a model slip in something that is not on record? | Not through the citation check: an answer that cites a number it was not given, or cites nothing, is discarded and the rules answer is shown. A sentence that misstates a cited fact would pass; the prompt forbids it, nothing verifies it | `test_model_wording_is_kept_only_when_it_cites_the_given_facts` (stand-in model) |
| Does the screen work? | Yes, 32 browser checks: citations light up their fact, a quote opens its source at the sentence, follow-ups, changing the day by hand, history with its timeline, the time bar, reload, a phone-width screen | `node tests/ui/ask.js` |
| How fast is it? | 6 to 23 ms per answer in process on the demo (median 9 ms, 9 question types). Not measured at scale | `stats.took_ms` in each answer |

The numbers above are from the dated demo: 80 synthetic calls about 8 accounts. They show that the machinery is correct, not how well free-form questions are understood on real data. There is no accuracy figure for question understanding yet.

## How an answer is made

```mermaid
flowchart LR
  Q(["Question"]) --> T["Read the time<br/>asktime.py"]
  T --> U["Find what is named<br/>entities, properties, classes"]
  U --> R{"Anything<br/>recognised?"}
  R -- "entity or property" --> F["Read facts at the point<br/>S.view(valid_at, tx_at)"]
  R -- "nothing, present day" --> H["Hybrid search<br/>BM25 + vectors, fused by rank"]
  F --> S["Select and rank"]
  H --> S
  S --> W["Write sentences,<br/>each with a citation number"]
  W --> C["Compare with today<br/>when the point is in the past"]
  C --> A(["Answer + numbered facts + quotes + timeline"])
  W -. "mode=claude, optional" .-> M["Model words the same facts"]
  M -. "kept only if every [n] was given" .-> A
```

1. **Read the time.** `asktime.py` finds time expressions and resolves them against today. Each one goes to an axis: next to belief words ("what did we believe", "as we knew", "on record") it is a moment of knowledge, otherwise a day or period in the world.
2. **Find what is named.** Entity names and aliases are matched as whole phrases, longest first; a partial name ("Juniper") or a typo ("Junipr Retail") is resolved if only one entity fits, and offered as a choice if several do. Properties match by their label and aliases after stemming. A class word that is the other end of a property of a named entity names that property: "which plan is Juniper Retail on" finds *subscribes to* through its range class.
3. **Read the graph at that point.** Facts come through the same read side as every other screen (`Explorer.facts` inside `S.view`), so the answer is served from the Elasticsearch read models when they are on, from the in-process read side when not, and time travel behaves exactly as on the Facts screen. Only when the question names nothing the graph knows does it fall back to hybrid search over facts, then over source passages.
4. **Select, write, cite.** Facts are filtered to the property and class asked for, ranked, and each is written as one sentence with its number. The first use of a fact fixes its number; the same list goes out as `citations`, each with up to three quotes and their spans.
5. **Compare with today.** When the answer is about another time, the same question is asked of the present and what differs is shown as "Today".

### Which axis a date belongs to

```mermaid
flowchart TD
  D["A date or period in the question"] --> B{"Belief words near it?<br/>believe, knew, on record, the system said"}
  B -- no --> V["Valid time<br/>a day: what held on it<br/>a period: what held at any moment of it"]
  B -- yes --> K["Transaction time<br/>what was on record by the end of it"]
  K --> W{"Another date for the world?"}
  W -- no --> SD["World = the same day<br/>(what we thought was true then)"]
  W -- yes --> BO["Both: belief of one day<br/>about another day"]
```

```mermaid
quadrantChart
  title Four questions about one fact
  x-axis "World: earlier" --> "World: today"
  y-axis "Knowledge: earlier" --> "Knowledge: today"
  quadrant-1 "What is true now"
  quadrant-2 "What we now know was true then"
  quadrant-3 "What we believed then, about then"
  quadrant-4 "What we expected then, about now"
  "Which plan is it on?": [0.85, 0.88]
  "Which plan was it on in March?": [0.25, 0.85]
  "What did we believe on 1 April?": [0.3, 0.3]
```

What decides the point, strongest first: a scope set by hand on the answer's chips, a time in the question, the time bar at the top of the workbench. The answer always states which point it used and why.

| The question says | World (valid time) | Knowledge (transaction time) |
| --- | --- | --- |
| "in March", "last March" | March 2026, any moment of it | now |
| "on 1 March 2026", "on 2026-03-01" | that day | now |
| "before June 2026", "at the end of Q2" | 31 May 2026, 30 June 2026 | now |
| "two weeks ago", "yesterday" | that day | now |
| "what did we believe on 1 April 2026" | 1 April 2026 | end of 1 April 2026 |
| "what did we believe last March" | 31 March 2026 | end of March 2026 |
| "in April, what did we believe the plan was in February" | February 2026 | end of April 2026 |
| "what did we learn since June", "what changed in March" | not used | versions that began in that window |
| "history", "over time", "since May" | every value, or from May on | now |

A month without a year means the most recent one that is not in the future. "Last March" means the most recent March before this month. Both are shown on the answer, where one click changes them.

## The screen

![What we believed on a past day, with today's belief beside it](img/ask/04-what-we-believed.png)

- **Read as.** The top row of every answer shows how the question was understood: the entities, the property, and two chips, *World* and *Known*, one per time axis. A chip that is not "now" is amber. Selecting a chip opens a date field that asks the question again for that day.
- **Citations.** Each number in the text is a button. Pointing at it lights up the fact on the right; selecting it scrolls to it. A fact card shows the triple, when it held, when it was learned, its review status and confidence, and its quotes. A quote opens the source with the sentence marked (below). "Every belief we held about this" opens the fact's version history.
- **Today.** For a question about the past, the green band says what is on record now, with its own citations, or that nothing differs.
- **Timeline.** When the answer is about one entity, its values are drawn along the days of the world: solid bars are the cited facts, the amber line the day asked about.
- **Ask next.** Follow-up questions written out in full, each of which has an answer. A typed follow-up such as "and on 10 June 2026?" keeps the entity and property of the question before.
- **How this was found.** The reads that produced the answer, with counts and milliseconds.
- **Open the workbench at this point.** Moves the time bar, and with it every screen, to the point of the answer.

![A quote opened in its source, with the sentence marked](img/ask/03-quote-in-its-source.png)

![History of one property, drawn on its timeline](img/ask/06-history.png)

![What our knowledge gained in a month](img/ask/07-what-we-learned.png)

![The start of a conversation: questions written from what is in the graph](img/ask/01-start.png)

When the graph cannot answer, it says so:

| | |
| --- | --- |
| ![An ambiguous name offers the entities it could be](img/ask/08-which-one.png) | ![An unknown subject gets no made-up answer](img/ask/09-no-answer.png) |

## One request

```mermaid
sequenceDiagram
  participant UI as Ask screen
  participant API as GET /ask
  participant E as ask.py
  participant R as Read side (Elasticsearch or in-process)
  participant L as Version log
  UI->>API: q, ids of the previous answer, time bar point
  API->>E: ask()
  E->>E: read the time, find entities and properties
  E->>R: facts of the entity at (valid_at, tx_at)
  R-->>E: facts with evidence
  E->>R: the same for today (only if the point is in the past)
  E->>L: when each cited fact was first on record
  E-->>UI: answer text with [n], citations, comparison, timeline, follow-ups
  opt writer = Claude
    UI->>API: the same question, mode=claude
    API->>E: numbered facts and quotes to the model
    E-->>UI: model's wording, or the rules answer if a citation is off
  end
```

The screen always shows the rules answer first. With the writer set to Claude it then asks again and swaps the text when the model's answer passes the check, so the facts and quotes are on screen while the model writes.

## Using it

```bash
# the dated demo: each call is learned the day after it took place, so past belief has something to show
ontosvc demo --db sqlite:///ask.db --domain temporal --backdate
# then open http://127.0.0.1:8000/#/ask

ontosvc ask "Which plan was Juniper Retail on in March?" --db sqlite:///ask.db
ontosvc ask "What did we believe on 1 April 2026 about Juniper Retail's plan?" --db sqlite:///ask.db --json
```

| Surface | What |
| --- | --- |
| `GET /ask?q=` | The answer. `valid_at`, `tx_at`: the point to read at when the question names none (the time bar sends them). `world`, `known`: a day, an instant or `now`, used whatever the question says. `entities`, `properties`: ids from the previous answer's `context`, for a follow-up. `mode`: `rules` (default) or `claude` |
| `GET /ask/suggest` | Starter questions written from the graph, and whether a model writer is configured |
| `ontosvc ask "..."` | The same from the command line; `--claude`, `--json`, `--valid-at`, `--tx-at` |
| MCP tool `ask_graph` | For agents: answer text, scope used, and each cited fact with its quotes. Rules only |
| `ontosvc demo --domain temporal --backdate` | The temporal demo with a real past on the transaction axis (`evals/replay.py`) |

The answer object: `answer` (text with `**bold**` and `[n]`), `status` (`answered`, `partial`, `none`, `ambiguous`), `interpretation` (entities, properties, classes, `valid` and `known` with a `source` each), `citations`, `compare`, `timeline`, `followups`, `context`, `notes`, `stats` (reads, engine, milliseconds), `writer`, `cost_usd`.

### The model writer

Off unless a model is configured. It is used when the service runs the Claude backend, or when `ONTOSVC_ASK_BACKEND=claude` is set so that extraction stays on rules and only answers are worded by a model. It goes through the existing Claude backend, so the budget cap and the spend ledger apply. Defaults: `claude-haiku-5-5`, low effort (`ONTOSVC_MODEL_ANSWER`, `ONTOSVC_EFFORT_ANSWER`).

The model receives the question, the scope, and the numbered facts with their quotes. It does not search and does not see the graph. Its answer replaces the rules text only if it cites at least one number and only numbers it was given. On any failure (budget reached, no credentials, a wrong citation) the rules answer stays and a note says why.

Only answers with status `answered` are sent to the model. When nothing on record fits the question, the rules answer is kept: in the live check the model answered that case by discussing the facts it was given ("Fact [3] says...") instead of answering.

```mermaid
flowchart LR
  R["Rules answer<br/>+ numbered facts"] --> S{"status<br/>answered?"}
  S -- no --> K["Keep rules answer"]
  S -- yes --> M["Haiku 5.5<br/>words the answer"]
  M --> V{"cites only<br/>given numbers,<br/>at least one?"}
  V -- yes --> U["Show model wording"]
  V -- no --> K
  M -. "budget, credentials,<br/>error" .-> K
```

#### Live check (2026-12-17)

Five questions on the dated demo, sent to `claude-haiku-5-5` twice (the prompt was tightened between the runs), under a hard cap of $0.05 with its own ledger.

| Measure | Result |
|---|---|
| Calls | 10 |
| Answers that passed the citation check | 10 of 10 |
| Spend | $0.0010 in total, about $0.0001 per answer |
| Time per answer | about 0.9 to 1.3 s (rules alone: about 10 ms) |

| Question | Rules | Model (second run) |
|---|---|---|
| Which plan was Juniper Retail on in March? | In March 2026, **Juniper Retail** subscribes to **Apex** [1]. That held from 19 Feb 2026 until 29 Apr 2026. | Juniper Retail was on the **Apex** plan in March 2026, since it held that subscription from 19 Feb 2026 until 29 Apr 2026 [1]. |
| What is the history of what Juniper Retail subscribes to? | A list of three lines, one per plan | Juniper Retail subscribed to **Apex** from 19 Feb 2026 until 29 Apr 2026 [1], then to **Launch** from 29 Apr 2026 until 2 May 2026 [2], and has subscribed to **Summit** since 2 May 2026 and still does [3]. |
| Does Juniper Retail use Custom Roles? | No. **Juniper Retail** does not use **Custom Roles** [1]. That holds since 2 Apr 2026. | No. Juniper Retail does not use Custom Roles, a statement that has held from 2 Apr 2026 and still holds [1]. |

What the first run changed: the model wrote ISO dates and phrases such as "retrieval was only partial", so the prompt now passes dates as written in the UI and forbids talk about the facts, the scope or the numbering. What the check does not show: five questions say the path works, not how often a model misstates a fact it cites correctly. The change that keeps rules answers for "nothing fits" was made after the second run and is covered by the stand-in test only.

## Where the code is

```mermaid
flowchart TB
  subgraph UI["static/app"]
    J["js/ask.js<br/>AskView, citations, chips, timeline strip"]
    C["ask.css<br/>loaded by ask.js"]
  end
  subgraph PY["src/ontosvc"]
    A["ask.py<br/>understand, read, select, write, routes, MCP tool"]
    T["asktime.py<br/>time expressions and their axis"]
    RP["evals/replay.py<br/>the dated demo"]
  end
  J --> A
  A --> T
  A --> EX["explore.py facts<br/>(Elasticsearch views or in-process)"]
  A --> SR["search/api.py run_search<br/>(fallback only)"]
  A --> TA["temporal_api.py timeline, labels"]
  A --> BT["bitemporal log<br/>learned(), versions_of()"]
  A -. optional .-> CL["backends/claude.py _call"]
```

The feature touches four existing files, a few lines each: `api.py` (install the routes), `mcp_server.py` (register the tool), `cli.py` (`ask`, `--backdate`), `static/app/js/main.js` (navigation entry and route). Its styles are in their own file, and its class names that could collide with `app.css` are prefixed `ak-`.

## What is not done

- **The model writer has only a small live check.** Five questions, run twice (see [The model writer](#the-model-writer)). That shows the path works and what the wording looks like; it is not a measure of how often a model misstates a cited fact.
- **No accuracy figure for understanding questions.** The tests cover the phrasings listed above on synthetic data. There is no labelled set of real questions, so nothing here says how often a free-form question is read correctly.
- **Rules have a reach.** One question, one intent: no questions that join two conditions ("which accounts on Scale use Audit Log?" answers who uses Audit Log and notes that Scale was left out), no aggregates beyond counting and a numeric comparison, no "why". Synonyms come from the schema's aliases plus a short built-in list; the default embedder does not know that "cancel" and "terminate" mean the same.
- **English only**, dates in day-month or ISO order ("03/04/2026" is not read).
- **Source passages are searched as they are today.** A question about past knowledge that no fact answers gets no passage fallback.
- **Scale.** Entity names are matched in memory and rebuilt when the graph changes; a question that names nothing reads up to 1,500 facts at a past point. Fine for the demo, not measured beyond it.
- **A model's sentence is not checked against the fact it cites**, only that the citation exists.
