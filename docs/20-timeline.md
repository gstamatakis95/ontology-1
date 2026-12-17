# Timeline: the graph and one entity on both time axes

Built on 17 December 2026 for the demo. The workbench has a new screen, **Timeline**, with two sliders. One moves the day in the world (valid time). The other moves what the knowledge base knew (transaction time). The graph, the list of changes and the story of the selected entity follow both sliders without a request per move. No model was called for this work.

It builds on the bitemporal model ([13-bitemporal.md](13-bitemporal.md)), the past reads ([14-past-reads-from-elasticsearch.md](14-past-reads-from-elasticsearch.md)) and the graph view ([06-workbench.md](06-workbench.md)).

![The timeline on 10 June 2026](img/timeline/timeline-world.png)

The whole graph on 10 June 2026 with everything known today. On that day one account moved from the Summit plan to Scale: the new link is green with a plus, the one that ended is dashed red with a minus, and the list on the right says the same in words.

## Result

| Question | Answer | How it was checked |
| --- | --- | --- |
| Does the graph drawn at a point equal what the service answers for that point? | Yes, at 20 points of the plane in the browser and at 28 or more in the server test | `tests/ui/timeline.js` (compares with `/ui/instances/graph?valid_at=&tx_at=`), `tests/test_timeline.py::test_the_film_reproduces_every_time_travel_read` |
| Does scrubbing wait for the network? | No. One request loads the slice; every frame after that is worked out in the browser | Design, and the same browser test: it moves the sliders with the route answered once |
| Is it smooth on more than the demo? | About 42 ms a step, including two animation frames of waiting, on a synthetic slice of 400 entities, 6,000 facts and 18,000 versions in headless Chromium in the build container | The last check of `tests/ui/timeline.js` (limit 120 ms) |
| Are corrections and contradictions marked? | Yes. Dates corrected by an agent or a person, facts withdrawn, statements denied, and two statements that cannot both be true each have their own mark, in the graph, in the list and in the entity's story | Browser checks on the demo's two corrections by people and its one disagreement between sources |
| Does it read from Elasticsearch when that is on? | It reads the version log through `svc.history()`, the same reader as the other `/temporal` routes. A parity test is in `tests/test_elasticsearch.py`; it runs in CI only, because this build container has no Docker | `test_the_timeline_film_is_the_same_from_the_index` |
| Did anything regress? | No. The full pytest suite and the older time-travel browser suite (13 checks) pass | `pytest`, `node tests/ui/temporal.js` |

Limits that matter are listed under [What is not built](#what-is-not-built).

## The two sliders

![Valid time across, steps of knowledge upward](img/timeline/plane.svg)

Every fact has two intervals. The first says when it was true in the world. The second says from when to when we believed that. A point on this plane is a question: *what did we think on this step was true on that day?* The top slider moves the point left and right, the bottom slider moves it up and down.

| Slider | What it moves | Scale | Marks on the rail | Buttons |
| --- | --- | --- | --- | --- |
| **The world on** | The day in the world | Continuous, one day per stop, from before the first dated fact to today | The days on which a fact in view began or ended, as believed at the chosen moment | Previous change, play, next change, Today |
| **What we knew** | The moment of knowledge | Ordinal: one stop per step, plus "before the first source" and "everything known now" | One mark per step. Grey: a source was read. Amber: it also corrected or denied something. Blue with a dot: a person stepped in | Previous step, play, next step, Latest |

The knowledge axis is ordinal on purpose. Knowledge arrives in bursts (the demo reads 80 calls in four seconds; a real deployment reads a batch every night), so a clock scale would put every mark in one pixel. The clock time of a step is shown in the list of changes.

Keyboard: left and right arrows step through knowledge, Shift with the arrows jumps between changes in the world, Space plays, Escape drops the selection. Each handle is a slider for a screen reader, with the day or the step as its value.

### What counts as a step

```mermaid
flowchart TD
  V["Every version of every fact in view<br/>(one row of the versions log each)"] --> E["One event per version:<br/>learned, denied, ended, re-dated,<br/>withdrawn, edited, or only more support"]
  E --> S{"Who wrote it?"}
  S -- "an agent run" --> R["Step of that run<br/>labelled with the source it read:<br/>Read tcall-044"]
  S -- "bookkeeping just before a run's first fact" --> R
  S -- "a person" --> P["Step of that person's sitting<br/>(a gap over two minutes starts a new one):<br/>Maria Keller corrected 1 fact"]
  R --> D{"Did anything a reader<br/>would see change?"}
  P --> D
  D -- "no, only more support" --> X["Left out"]
  D -- "yes" --> K["A stop on the slider,<br/>with its tally and its sources"]
  K --> F{"More than 240 steps?"}
  F -- "yes" --> M["Neighbours are folded together<br/>so the rail stays usable"]
  F -- "no" --> O["Shown one by one"]
```

The source behind a step is found through the evidence rows the same run wrote. A step in the entity view lists only the sources that said something about that entity, so one account with 12 relevant calls has 12 steps, not 73.

## What is highlighted

The highlights compare the point you are at with one other point. Which one depends on the slider you moved last, shown by the coloured edge on that slider's row.

```mermaid
flowchart LR
  subgraph K["You moved: what we knew"]
    direction TB
    K1["this day,<br/>the step before"] --> K2["this day,<br/>this step"]
  end
  subgraph W["You moved: the world"]
    direction TB
    W1["the day before the latest change,<br/>same knowledge"] --> W2["this day,<br/>same knowledge"]
  end
  subgraph P["You pinned a point"]
    direction TB
    P1["the pinned day<br/>and step"] --> P2["this day,<br/>this step"]
  end
```

| Mark | Graph | List | Story of an entity | When |
| --- | --- | --- | --- | --- |
| **+** green | Thick green link, plus badge, a pulse | Learned, Began or Appeared | Green outline on the bar | The fact holds here and did not hold at the other point |
| **−** red | Dashed red link that stays visible, minus badge | Ended, No longer true on this day, or Went away | Dashed, struck-through bar when the fact was withdrawn | It held at the other point and does not here: it ended in the world, we learned that it ended, or it was rejected, retracted or merged |
| **~** amber | Amber link, tilde badge; amber ring on the entity for an attribute | Dates corrected, old interval struck through beside the new one, with who and why | Dashed amber outline of what we believed before | The same fact is believed on both sides but its dates differ |
| **×** | Dashed ring on the entity | Denied | Dashed red bar, name struck through | A source says the fact does not hold from some day |
| **!** red | Red link or ring | Cannot both be true, at the top of the list | Red outline on both bars | Two values of a single-valued property hold at this point, or a statement holds together with its denial |
| **·** | Nothing | Learned about another time, with a button that goes to that day | The bar appears where it belongs | A step taught us something that is not true on the chosen day |

The last row exists because stepping through knowledge with the day fixed would otherwise hide most of what a source said. A call from June about a plan that ended in March changes nothing on today's graph, but it is news, so the list shows it and offers the jump.

```mermaid
flowchart TD
  A["One fact, two points:<br/>A (the other point) and B (here)"] --> H{"Holds at A?<br/>Holds at B?"}
  H -- "no, yes" --> N{"Asserted or denied?"}
  N -- asserted --> NEW["+ new"]
  N -- denied --> DEN["× denied"]
  H -- "yes, no" --> G["− gone:<br/>withdrawn, re-dated away, or ended"]
  H -- "same on both sides" --> T{"Does knowledge differ<br/>between A and B?"}
  T -- no --> Z["no mark"]
  T -- yes --> M{"Believed on both sides<br/>with different dates?"}
  M -- yes --> RD["~ dates corrected"]
  M -- no --> U{"Unknown at A,<br/>known at B?"}
  U -- yes --> EL["· learned about another time"]
  U -- no --> Z
```

A fact holds at a point when the version believed at that moment is committed, superseded or held back, and its valid interval contains the day. This is the rule the store applies to a request with `valid_at` and `tx_at` (`Store._snapshot`), which is why the browser's frames equal the service's answers.

## The story of one entity

Click an entity, or pick one in "Follow one entity", and its facts are drawn as bars along the days of the world, one lane per property, as believed at the chosen moment. The amber line is the chosen day; click or drag anywhere on the chart to move it. A bar opens the history of that fact (every belief we held about it, from [13-bitemporal.md](13-bitemporal.md)).

![One account, eight steps into what we knew about it](img/timeline/timeline-entity.png)

Juniper Labs at step 8 of 12. The call read at this step says the account stopped using Smart Routing on 16 June. The bar for the feature now ends there, the dashed outline shows that we believed it open-ended one step earlier, and the denial is drawn after it. The graph below loses the link.

"Focus the timeline on it" reloads the screen for that entity alone: the knowledge slider keeps only the steps that said something about it, and the graph is the entity with its neighbours. The same view opens from the entity page ("Play it back on both time axes").

### A correction by a person

![A steward moves a start date](img/timeline/timeline-person-correction.png)

Step 71 of 72 in the demo: Maria Keller moved the start of a plan after checking the order form. The list names her and quotes her reason, the old interval is struck through beside the new one, and the mark on the slider is blue with a dot.

### Two sources that disagree

![Two seat counts for the same day](img/timeline/timeline-conflict.png)

A late call gives a different seat count for the day another call already covered. The pipeline holds the newcomer back for review rather than guess, so the two statements stand side by side. Both are outlined in red in the story and listed first under "Cannot both be true".

### Comparing any two points

![Pinned comparison across both axes](img/timeline/timeline-pinned.png)

"Pin this point to compare" keeps the current point as the other side of the comparison. Move either slider, or both, and the highlights show everything that differs between the two points. The pin is marked on both rails.

### Earlier knowledge, and dark mode

![The graph as known at an earlier step](img/timeline/timeline-earlier-knowledge.png)

![Dark mode](img/timeline/timeline-dark.png)

Entities we had not heard of at the chosen moment are not drawn. Entities we knew, but that nothing links on the chosen day, stay as faint shapes, so the graph does not jump as you scrub. Positions are computed once from every link the slice ever held, with a seeded generator, so the same slice always lays out the same way.

## How it works

```mermaid
flowchart LR
  subgraph Store["Service"]
    L[("versions log<br/>Postgres, or the<br/>versions index in<br/>Elasticsearch")]
    F["GET /temporal/film<br/>timeline_api.py"]
    L -- "svc.history()" --> F
  end
  subgraph Browser["Browser: js/timeline.js"]
    M["Model<br/>facts with every version,<br/>steps, pairs"]
    FR["Frame at (day, step)<br/>at(), changes(), conflicts()"]
    C["Canvas<br/>fixed layout, fades"]
    LI["What changed"]
    ST["Story of an entity"]
    M --> FR --> C
    FR --> LI
    FR --> ST
  end
  F -- "once per slice" --> M
  SL["Two sliders,<br/>keys, play"] --> FR
```

```mermaid
sequenceDiagram
  participant U as Person
  participant B as Browser
  participant S as Service
  U->>B: open Timeline
  B->>S: GET /temporal/film?focus=&limit=150
  S-->>B: nodes, facts with all versions, steps, pairs
  B->>B: lay out every link ever held (once)
  loop every move of a slider
    U->>B: drag, arrow key, or play
    B->>B: frame at (day, step), diff with the other point
    B-->>U: graph fades, list and story update
  end
  U->>B: "Open the workbench at this point"
  B->>S: every other screen now sends valid_at and tx_at
```

### The route

`GET /temporal/film?focus=<entity id>&limit=<n>` (in `src/ontosvc/timeline_api.py`) always answers with the whole record of its slice, whatever point the caller is looking at.

| Field | Content |
| --- | --- |
| `nodes` | The entities of the slice: the `limit` most connected (default 150, at most 400), or one entity and its neighbours. Each says when we first heard of it |
| `facts` | Every fact between those entities and every attribute of them, with all of its versions: both intervals, state, who wrote it and why, the phrase the time was read from |
| `steps` | The knowledge axis: moment, kind (source or person), label, sources with their dates, a tally of what changed |
| `pairs` | Statements that answer each other: a denial and what it denies, and what the contradiction pass linked |
| `truncated`, `log_cut` | Whether the slice left entities out, and whether the log was larger than one film may read (200,000 fact versions) |

Merged entities are followed to the one that survives. The route is read-only and versions nothing.

### The code

| File | What it holds |
| --- | --- |
| `src/ontosvc/timeline_api.py` | The route, the cutting of steps, and `seed_story` for the demo |
| `src/ontosvc/static/app/js/timeline.js` | The model functions (`prepare`, `at`, `changes`, `conflicts`, `worldDays`, `edgesAt`), the canvas stage, the slider track, the list, the story, the screen |
| `src/ontosvc/static/app/timeline.css` | Its styles. The module loads this file itself, so `app.css` is untouched |
| `tests/test_timeline.py`, `tests/ui/timeline.js` | Server tests (in pytest) and the browser suite (28 checks, also takes the screenshots of this page) |

Three other files changed by a line or two each: `main.js` (import, one entry in the navigation, one route), `ui.js` (the film route is exempt from the clock in the top bar, like `/temporal/history`), and `temporal.js` (the link on the entity page). Four other threads were building in the same UI, so everything else lives in files of its own.

## Try it

```
ontosvc demo --db sqlite:///t.db --domain temporal --port 8765
# open http://127.0.0.1:8765/#/timeline

NODE_PATH=$(npm root -g) node tests/ui/timeline.js http://127.0.0.1:8765          # 28 checks
NODE_PATH=$(npm root -g) node tests/ui/timeline.js http://127.0.0.1:8765 shots/   # and the screenshots
pytest tests/test_timeline.py
```

A path through the demo that shows everything in about two minutes:

1. Open Timeline. Press Home on the "What we knew" handle, then play: the graph builds up call by call.
2. Stop at an amber mark. The list says what the call corrected; the entity it names shows the old belief as a dashed outline.
3. Go to the last three steps: a disagreement between two sources, then two corrections by people.
4. Press Latest, then play "The world on": the plans and features change over the year.
5. Pin a point, move both sliders, read the comparison. Then "Open the workbench at this point" and look at any other screen.

The temporal demo now ends with three extra events so that the knowledge axis has more than agents on it: a late call that disagrees about a seat count, a start date moved by a steward, and the least certain link rejected by a curator (`seed_story`). The first is read by the normal pipeline, the other two go through the same calls the UI uses.

## What is not built

- **Scale of one film.** The route reads every version of every fact in the log and filters in memory, as `facts_of` already does for the entity timeline. That is fine for a demo and for tens of thousands of versions. A large knowledge base needs the filter pushed into the query (by entity ids, in Elasticsearch) and a film per window of valid time.
- **Only the slice is played.** The whole-graph view shows the most connected entities (150 by default). An entity outside the slice is reachable through "Follow one entity", not by scrolling the graph.
- **Schema changes.** The film is about facts and entities. Classes and properties that were added, renamed or merged over time are on the History and Time screens, not on this one.
- **Entity lifetimes.** An entity's own valid interval and its renames are not drawn; an entity appears when we first heard of it.
- **Speed control and export.** Play has one speed (a stop every 0.8 s) and there is no video or GIF export.
- **Measured on synthetic data only.** The demo is the heuristic backend on the synthetic dated calls of [13-bitemporal.md](13-bitemporal.md). The Elasticsearch parity test has not run outside CI.
