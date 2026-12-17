# The workbench: reviewing and using the ontology

The workbench is the web UI served at `/` by `ontosvc serve`. It is for two kinds of people at once: those who want to **use** what the agents extracted (browse the ontology, look up an entity, check a fact against its source) and those who **correct** it. Nothing in it is a gate. Everything on screen is already live; review is a set of fixes on live data.

Try it on the sample data:

```bash
pip install -e .
ontosvc demo            # loads 74 synthetic calls and wiki pages, runs both agents, serves http://127.0.0.1:8000
```

![The ontology map with a class selected](img/workbench/ontology-map.png)

## What is on each screen

```mermaid
flowchart LR
  subgraph Use
    OV[Overview<br/>what exists, how much is reviewed]
    ON[Ontology<br/>outline, map, inspector]
    EN[Entities<br/>list and entity page]
    GR[Graph<br/>entities and the facts that link them]
    FA[Facts<br/>explorer with filters]
    SO[Sources<br/>documents with evidence highlighted]
  end
  subgraph Correct
    RV[Review<br/>what the agents doubted,<br/>schema changes to confirm]
    HI[History<br/>versions, diff, undo, activity log]
    GU[Guidance<br/>plain-language edits, learned rules,<br/>competency questions]
  end
  S((Search)) --> ON & EN & FA & SO
  OV --> RV
  ON <--> EN
  EN <--> FA
  FA -- "click a quote" --> SO
  SO -- "click a passage" --> FA
  RV --> FA & ON
  HI --> ON
```

| Screen | You can |
| --- | --- |
| Overview | See counts and how much of each kind has been looked at, jump to what needs a look, run the agents, check consistency |
| Ontology | Browse the class outline and the map of classes and relations; rename, redefine, move, merge, lock or retire a class or property; add classes and properties; open any earlier version read-only; export OWL, SHACL, LinkML, JSON Schema |
| Entities | Filter by name, class and review status; change status one at a time or in bulk; merge duplicates; change class; add an entity |
| Entity page | Read every fact about one entity with its source quotes; rename it and manage aliases; correct, add or reject facts; act on suggested duplicates; see where it is mentioned and its history |
| Facts | Filter by text, property, class, confidence, status; review with the keyboard; correct a fact in place; bulk accept or reject |
| Sources | Full-text search over transcripts and pages; read a document with evidence highlighted and entities underlined by class; click a passage to see the facts it produced |
| Review | Work through what the agents were unsure about (low confidence, spot checks, conflicts, class in doubt, clashes with your locks) and confirm, rename or reject the schema changes of each discovery run |
| History | Every ontology version with a readable diff and an undo; the activity log of who changed what, people and agents |
| Guidance | Ask for schema edits in plain words and preview them; see and forget the rules learned from corrections; keep and run competency questions |

## Review status

Every fact, entity, class and property carries one of four statuses. The glyph is the same everywhere.

```mermaid
stateDiagram-v2
  direction LR
  [*] --> UNREVIEWED: an agent created it
  [*] --> REVIEWED: a person created it
  UNREVIEWED --> ACCEPTED: confirmed as it is
  UNREVIEWED --> REVIEWED: edited, renamed, merged, re-typed
  UNREVIEWED --> REJECTED: wrong
  ACCEPTED --> REVIEWED: edited later
  ACCEPTED --> REJECTED
  REVIEWED --> REJECTED
  REJECTED --> UNREVIEWED: status set back by hand
```

| Status | Glyph | Meaning | Effect |
| --- | --- | --- | --- |
| Unreviewed | dashed ring | Nobody has looked | Live and usable; agents may still change it |
| Reviewed | half disc | A person changed or created it | Locked against agent changes |
| Accepted | solid disc | A person confirmed it unchanged | Locked against agent changes |
| Rejected | struck ring | A person said it is wrong | Kept for the record, out of the live view, not proposed again |

![Entities with two selected and the bulk bar](img/workbench/entities-bulk.png)

## From a fact back to the words

Every fact shows the quote it came from, set in a serif face so that source words are never confused with what the system structured. Clicking a quote opens the document at that passage.

![A quote opened in its source](img/workbench/source-drawer.png)

```mermaid
sequenceDiagram
  actor P as Person
  participant UI as Workbench
  participant API as /ui routes (explore.py)
  participant DB as Store
  P->>UI: click the quote under a fact
  UI->>API: GET /ui/documents/{doc}
  API->>DB: document, segments, evidence spans, mentions
  API-->>UI: body + spans [start, end, fact ids] + mentions [start, end, entity]
  UI-->>P: transcript with the passage highlighted and scrolled into view
  P->>UI: click another highlighted passage
  UI-->>P: the facts extracted from that passage
```

The full source page shows the same thing the other way round: the text on the left, the facts it produced on the right.

![A call transcript with evidence and entities marked](img/workbench/source.png)

## Correcting things

![Correcting a value on the entity page](img/workbench/fact-edit.png)

Every fix goes through the same review module as the API and the MCP server, so the result is the same whoever makes it.

```mermaid
flowchart TB
  subgraph Fix["What a person does in the UI"]
    A1[Set a status, one or many]
    A2[Edit a fact]
    A3[Rename an entity, edit aliases]
    A4[Merge entities, or mark two as different]
    A5[Change an entity's class]
    A6[Rename, redefine, move, merge, retire a class or property]
    A7[Reject a live schema change]
    A8[Undo a version]
  end
  subgraph Eff["What the service does"]
    E1[Tag REVIEWED, ACCEPTED or REJECTED and lock the item]
    E2[Keep the old fact as rejected, add the corrected one with the same evidence]
    E3[Append to the audit log, never overwrite]
    E4[Apply the op, bump the ontology version, migrate affected facts]
  end
  subgraph Learn["What later agent runs do differently"]
    L1[The name always resolves to that entity]
    L2[Those two names are never merged]
    L3[The same wording is not read the old way]
    L4[The rejected class, property or fact is not proposed again]
    L5[Locked elements are left alone; a conflicting proposal becomes a review item]
  end
  A1 --> E1 --> L5
  A2 --> E2 --> L3
  A3 & A4 --> E3 --> L1 & L2
  A5 --> E3
  A6 & A8 --> E4 --> L5
  A7 --> E4 --> L4
```

The rules that corrections produce are listed in plain sentences under Guidance, where they can be forgotten again.

| Fix | Call the UI makes |
| --- | --- |
| Set a status | `POST /review/tags`, `POST /review/tags/bulk` |
| Correct a fact | `POST /ui/facts/{id}/edit` |
| Add a fact or an entity by hand | `POST /ui/facts`, `POST /ui/entities` |
| Rename an entity, edit aliases | `PATCH /ui/entities/{id}` |
| Merge entities | `POST /ui/entities/merge` |
| Mark two entities as different | `POST /ui/entities/not-duplicate` |
| Change class, one or many | `POST /ui/entities/retype` |
| Any schema edit | `POST /ontology/ops` |
| Confirm, rename or reject a live schema change | `POST /changesets/{id}/decisions` |
| Decide a review item | `POST /review/items/{id}/decision` |
| Undo a version | `POST /changesets/{id}/revert` |
| Plain-language edit | `POST /curator`, `POST /curator/{id}/apply` |

## Review queue and schema changes

![The review queue](img/workbench/review-queue.png)

![Schema changes of one discovery run](img/workbench/schema-changes.png)

## History

![Versions with a diff](img/workbench/history.png)

![The activity log, people only](img/workbench/activity-log.png)

## Graph of entities

The ontology map shows classes. The **Graph** screen shows the instances: every entity that takes part in at least one fact linking two entities is a node, and those facts are the links. It is the quickest way to see who is connected to what, to spot an entity that is suspiciously isolated or suspiciously central, and to walk from one account to everything said about it.

![The whole graph](img/workbench/graph-whole.png)

```mermaid
flowchart LR
  W["Whole graph<br/>most connected entities first,<br/>up to the chosen cap"] -- "double-click a node,<br/>or find an entity" --> N["Neighbourhood<br/>the focused entities<br/>and what they link to"]
  N -- "Show more neighbours<br/>on any node" --> N
  N -- "1 step / 2 steps" --> N
  N -- "Back to the whole graph" --> W
  W -- "click a node" --> P["Node panel<br/>what is known, linked to,<br/>mentioned in"]
  N -- "click a link" --> L["Link panel<br/>the facts behind it,<br/>status, confidence, quotes"]
  L -- "click a quote" --> S["Source drawer<br/>opened at those words"]
  P -- "source" --> S
```

**It never draws everything at once.** The server answers with a bounded slice, 150 entities by default and up to 600 on request (the API allows 800). With no focus that is the most connected entities that pass the filters. With a focus it is the neighbourhood of the focused entities, one or two steps out. Every node says how many of its neighbours were left out (the `+8` after a name), and one click brings them in. The line under the canvas always says how much of the whole is on screen.

```mermaid
flowchart TB
  A["All live facts<br/>that link two entities"] --> F["Filters<br/>relation, class, review status,<br/>confidence, needs a look, hidden nodes"]
  F --> E["One link per<br/>subject, relation, object<br/>(facts counted on the link)"]
  E --> Q{"Focus?"}
  Q -- "no" --> T["Top N entities<br/>by number of neighbours"]
  Q -- "yes" --> B["Walk 1 or 2 steps<br/>from the focused entities,<br/>best connected first, up to N"]
  T --> O["Nodes, links between them,<br/>and for each node how many<br/>neighbours are not drawn"]
  B --> O
```

| What you see | What it means |
| --- | --- |
| Colour and shape of a node | Its class. The eight classes with the most entities get a colour and a shape of their own; the rest are grey circles. A class keeps its colour whatever the filters are. |
| Size of a node | How many entities it links to. |
| Thickness of a link, and `×3` on its label | How many facts say it. |
| Amber link | At least one fact behind it that the agents were unsure about and nobody has checked. |
| Dashed link | Said as a possibility, a request or a denial, not as a plain statement. |
| Ring around a node | It is in the focus (dark ring) or selected (blue ring). |
| `+8` after a name | Eight of its neighbours are not drawn yet. |

**Filters** sit above the canvas: relation, review status, confidence, "needs a look", and the class chips in the legend (click one or several). Any node can be hidden. The whole state is in the address, so a graph can be bookmarked, sent to a colleague, or kept under **Save view**.

![A neighbourhood](img/workbench/graph-neighbourhood.png)

**A node** opens a panel with what is known about the entity (each value with a link to its source), the entities it links to grouped by relation, and the sources that mention it. From there: focus on it, bring in its neighbours, hide it, or open its page. An entity page has **Show in graph** for the way back.

![A node selected, with two entities in the focus](img/workbench/graph-expanded.png)

**A link** opens the facts behind it, with the same controls as everywhere else: status, confidence, edit, discussion, assignment. Each quote opens the source at the words the fact was read from.

![The facts behind a link](img/workbench/graph-link.png)

![From a link to the words in the call](img/workbench/graph-source.png)

Names are drawn for the most connected entities first and only where they do not overlap; zooming in reveals more, and hovering or selecting a node lights up its neighbours and names all of them. Drag the background to move, drag a node to pull it aside, scroll to zoom, `+` `-` `0` and the arrow keys when the canvas has the keyboard. The list beside the canvas carries the same content for anyone who cannot use the drawing.

![Filtered to one relation](img/workbench/graph-relation.png)

It is drawn on a canvas with a small force layout written for this page (`js/graph.js`, no library, no build step). A made-up graph of 600 entities and 874 links is first drawn in about 0.2 seconds and holds 60 frames a second while it settles in the test browser.

![600 entities](img/workbench/graph-600.png)

![Dark mode](img/workbench/graph-dark.png)

Routes: `GET /ui/instances/graph` (parameters `focus`, `depth`, `class_id`, `property_id`, `review`, `min_conf`, `flagged`, `hide`, `limit`) and `GET /ui/instances/facts?ids=`. Both are read-only and live in `src/ontosvc/graphview.py`.

## Timeline

The Timeline screen plays the graph, or one entity, back on both time axes: one slider for the day in the world, one for what we knew, with corrections, denials and contradictions marked as they happen. It is described in [20-timeline.md](20-timeline.md).

![The timeline](img/timeline/timeline-world.png)

## More screens

![Overview](img/workbench/overview.png)
![An entity page](img/workbench/entity.png)
![The fact explorer](img/workbench/facts.png)
![Search across everything](img/workbench/search.png)
![The map in dark mode](img/workbench/ontology-dark.png)

## Keyboard

| Key | Where | Does |
| --- | --- | --- |
| `/` | anywhere | focus search |
| `j` `k` or arrows | Facts | move down, up |
| `a` `x` `u` | Facts | accept, reject, mark unreviewed |
| `e` | Facts | edit the current fact |
| `space` | Facts | select the current fact |
| `enter` | Facts | read the current fact in its source |
| `esc` | anywhere | close a dialog, menu or the source panel |

## How it is built

```mermaid
flowchart LR
  subgraph Browser
    M[main.js<br/>shell, routing, search]
    V[views: overview, ontology, entities,<br/>facts, sources, review, history, guidance]
    U[ui.js<br/>API client, status glyph and picker,<br/>pickers, dialogs]
    M --> V --> U
  end
  subgraph Service["ontosvc (FastAPI)"]
    X["explore.py<br/>/ui read models and small writes"]
    A["api.py<br/>core API"]
    R[review.py<br/>locks, rules, tags]
    S[(store.py)]
    X --> R
    A --> R
    X --> S
    R --> S
  end
  U -- "GET /ui/graph, /ui/facts, /ui/entities,<br/>/ui/documents, /ui/search, /ui/history ..." --> X
  U -- "POST /review/tags, /ontology/ops,<br/>/changesets/{id}/decisions ..." --> A
```

- **No build step.** The UI is plain ES modules under `src/ontosvc/static/app/`, shipped inside the Python package. Preact with htm (13 KB, vendored) renders it. The two typefaces (Familjen Grotesk, Newsreader; both SIL Open Font License) are vendored too, so the UI makes no outside request.
- **`explore.py`** holds what a screen needs and the core API did not have: rows joined with labels, counts and facets for filters, paging, document text with evidence and mention offsets, search across everything, a grouped activity log, rules as sentences. It also adds the few writes that were missing (edit a fact by id, rename an entity, bulk merge and re-type, add a fact or entity by hand, keep two entities apart). All are documented at `/docs` under the tag "workbench".
- **The map** is a small deterministic force layout, computed in the browser from the class hierarchy and the object properties. The same ontology always draws the same way. Nodes can be dragged; the outline on the left is the keyboard and screen-reader route to the same classes.
- **Access.** If `ONTOSVC_API_TOKEN` is set the UI asks for it once and keeps it for the browser tab. The name under "Reviewing as" is recorded with every change. Since the team features ([08-team-curation.md](08-team-curation.md)) the name is chosen from the team list, and with `ONTOSVC_ACCESS=members` each person signs in with a personal token and their role is enforced.
- The earlier single-file review page is still served at `/classic`.

## Tests

- `tests/test_workbench.py` covers the `/ui` routes: joins, filters, evidence offsets, and each write with its audit entry and learned rule.
- `tests/ui/smoke.js` drives the real UI in a browser (Playwright) through 25 checks: rename a class, add a class, set and bulk-set statuses, merge, rename an entity, correct a fact, open a quote in its source, keyboard review, review queue, reject a schema change, undo a version, plain-language edit, search, old versions, phone width. It also produced the screenshots on this page. It needs Node and Playwright and is not part of `pytest`.
- `tests/ui/graph.js` does the same for the graph screen through 24 checks: the whole graph, a node, a link and the source behind it, growing a neighbourhood, every filter, hiding, saved views, zoom and keyboard, phone width, and a 600-entity stress run.

## Limits

- Lists are filtered in memory per request. That is comfortable up to some tens of thousands of facts; beyond that the filters in `explore.py` should move into SQL.
- Accounts and roles arrived with the team features ([08-team-curation.md](08-team-curation.md)). In the default open mode the name is still self-declared; set `ONTOSVC_ACCESS=members` to require personal tokens. There is no SSO.
- Two people editing the same item at once: the second person is now shown the other change and chooses whether to save anyway, and open screens refresh within a few seconds (see [08-team-curation.md](08-team-curation.md)).
- The map is tuned for tens of classes. With several hundred it will need clustering or a search-first view; the outline and search still work.
- Sources show the stored text, which is already PII-redacted. There is no audio playback for calls; turns show their timestamps.
- The UI has been tested against the heuristic backend's output only.
