# Change alerts

The graph changes every time a source is read. This feature tells the right person when a change touches something they rely on: a fact a newer source contradicts, a fact whose end date has come, or a detail of an entity they watch. It adds an Alerts screen, a Watch control on entities, classes, properties and facts, and a per-person choice of what else to hear about. No model is called.

![The alerts screen](img/alerts/01-alerts.png)

## What raises an alert

| Kind | Event | When |
| --- | --- | --- |
| Contradiction | No longer true | A newer source denies or replaces the fact and the agents ended it. |
| Contradiction | Sources disagree | Two sources conflict and the agents will not choose (no dates to order them, or a person confirmed the older fact). An open `contradiction` review item. |
| Ending | Ends soon | A current fact has a stated end (`valid_to`) inside the person's notice period (14 days unless they change it). |
| Ending | Ended | The stated end has passed, or a new source says the fact ended in the last week. |
| Change | Changed | A single-valued property got a new value (plan, seat count, owner). Shown as before and after. |
| Change | New, Withdrawn, Corrected, Current again, End date set | A fact was added, lost its source or was rejected, was edited by a person, was brought back, or was given an end by a person. |
| Change | Renamed, Moved, Merged | The entity itself changed name, class, or was merged into another. |

Every alert carries the two facts involved, when each holds, the quote from the most recent source that says it, and the reason this person received it.

## Who is told

```mermaid
flowchart LR
  EV["An event<br/>about a fact or an entity"] --> W{"Does anyone watch<br/>the entity, its class,<br/>the property or the fact?"}
  W -- yes --> SC{"Inside the<br/>scope of the watch?"}
  SC -- "every change" --> T["Tell them<br/>(You watch Lumen Freight)"]
  SC -- "key details: single-valued only" --> T
  SC -- "chosen details" --> T
  EV --> F{"Does it end a fact?"}
  F -- yes --> R["Whoever confirmed or edited it<br/>(You confirmed this fact)"]
  F -- yes --> AS["Whoever has the fact or<br/>its entity assigned"]
  F -- "yes, and it is a contradiction<br/>or an end date" --> O["The owner of the<br/>entity's class"]
  T --> X{"Their own change?"}
  R --> X
  AS --> X
  O --> X
  X -- no --> D["One alert per person and event"]
  X -- yes --> N["Nothing"]
```

- A watch on an entity covers facts about it. With the scope "every change" it also covers facts that point at it.
- A watch on a class covers every entity of that class and of its subclasses.
- A watch only hears about what happens after it was created. Open contradictions and end dates are states, so a new watcher hears about those at once.
- The three reviewer rules (confirmed, assigned, owned) are on by default and each person can switch them off under "Also tell me".

## How changes are found

Nothing in the write path knows about alerts. The scan reads the append-only `versions` table of [the bitemporal store](13-bitemporal.md) from where the last scan stopped and compares each new version of a fact or entity with the version before it. A change made by an agent run, a person, a cascade after a source deletion or a script is therefore seen the same way.

```mermaid
flowchart TB
  subgraph writes["Any write, by anyone"]
    P["Population run"] --> V[("versions<br/>append-only")]
    H["A person's edit"] --> V
    C["Contradiction pass"] --> V
    X["Source deletion cascade"] --> V
  end
  V -- "versions after the cursor<br/>(facts and entities)" --> S["scan()"]
  RI[("review_items<br/>open contradictions")] -- "state" --> S
  AE[("assertions<br/>current, with valid_to")] -- "state" --> S
  S --> TI["tidy<br/>one alert per thing that happened"]
  TI --> AU["audience<br/>watches, reviewers, owners, preferences"]
  AU --> AL[("alerts")]
  AU --> NO[("team_notifications<br/>bell and inbox, holds the read state")]
  S -. "closes facts whose end has passed" .-> AE
```

How a version pair is read:

| Before | After | Event |
| --- | --- | --- |
| nothing or pending | committed | New |
| committed | superseded, a `fact_links` row names the fact that ended it | No longer true |
| committed | superseded, reason "later denied" | No longer true |
| committed | superseded, a later value of a single-valued property exists | Changed |
| committed | superseded, nothing took its place | Ended |
| committed | retracted or rejected | Withdrawn |
| superseded | committed | Current again |
| committed | committed, value differs | Corrected |
| committed | committed, a person set `valid_to` | End date set |

Three pairs are folded so that one thing that happened is one alert: the new fact of a change, a denial or an open contradiction is not also reported as "New", and a person's edit (the old fact rejected, a new one written) is one correction.

The scan is idempotent. Each alert has a key made of the event, the fact and the version (or the end date, or the review item), unique per person, so a second scan or a replay raises nothing twice. The first scan on a database takes what is already there as the baseline.

## End dates

```mermaid
stateDiagram-v2
  [*] --> Current: fact with valid_to in the future
  Current --> EndsSoon: valid_to inside the notice period
  EndsSoon --> Ended: valid_to has passed (scan closes the fact)
  Current --> Ended: valid_to has passed
  EndsSoon --> Current: "It still holds" (end moved or removed)
  Ended --> Current: "It still holds" (end moved or removed)
  Ended --> [*]
```

A fact whose end has passed was still stored as current, because nothing visited it. The scan now closes it the way a replaced fact is closed (status `superseded`, a version with the reason "expired: its stated end date passed", an entry in the change log) and raises "Ended". If the fact does still hold, "It still holds" on the alert moves the end to a later day or removes it; that is a person's edit, so the fact is locked against the agents and both steps stay in the history. This needs the curator role.

![Keeping a fact that ended](img/alerts/03-still-holds.png)

## The screens

**Alerts** (`#/alerts`). Open alerts newest first, grouped by day, filtered by kind and by state (open, snoozed, done). A card shows what happened in one line (the old value struck through, the new one beside it), a sentence on why and when, the quote that caused it (select it to read it in the source), and why you got it. Actions depend on the event: decide a contradiction, keep a fact that ended, open the entity, discuss the fact, snooze until tomorrow, mark done. Keys: `j` `k` move, `e` done, `s` snooze, `o` open the entity.

![An open contradiction](img/alerts/02-contradictions.png)

**Watch**. One click on an entity, a class, a property or a fact starts watching it. For an entity or a class a second step narrows the watch to key details or to a chosen list of properties, and shows who else watches it.

![The watch control with its scope](img/alerts/04-watch.png)

**On the entity page** a strip lists the open alerts about that entity. A new alert shows up as a toast within ten seconds, without a reload, and the count next to Alerts in the navigation follows.

![A live alert on an entity page](img/alerts/05-entity.png)

**In the inbox and on the bell**. Each alert is also an in-app notification of the team module. The notification holds the read state, so reading it in either place reads it in both.

**Other people** see their own alerts with their own reasons. Here the owner of the account class:

![What a class owner sees](img/alerts/06-owner.png)

Dark mode follows the system setting:

![Dark](img/alerts/07-dark.png)

## Life of an alert

```mermaid
sequenceDiagram
  participant Src as New call
  participant Pop as Population
  participant V as versions
  participant Al as Alerts
  participant UI as George's workbench
  Src->>Pop: "Lumen Freight is on Summit."
  Pop->>V: Launch superseded, Summit committed
  UI->>Al: GET /ui/team/alerts/count (every 10 s)
  Al->>V: anything after the cursor?
  V-->>Al: two new fact versions
  Al->>Al: one "Changed" event, George watches Lumen Freight
  Al-->>UI: 1 unread, newest title
  UI->>UI: toast, count in the navigation, bell
  UI->>Al: POST /{id}/state done
```

## API

All under `/ui/team/alerts`. The caller is the team member named by the team gate.

| Route | Does |
| --- | --- |
| `GET ""` | My alerts. `kind`, `state` (open, snoozed, done, all), `entity_id`. Counts per kind. |
| `GET /count` | Open and unread counts and the newest unread titles. Scans first if anything was written. |
| `POST /scan` | Scan now. `today=YYYY-MM-DD` moves the clock for end dates. |
| `POST /read`, `POST /done` | Mark alerts read or done (`ids`, or all). |
| `POST /{id}/state`, `/{id}/snooze`, `/{id}/extend` | Done or reopen, hide for some days, keep a fact that ended. |
| `GET /watches`, `POST /watches`, `PATCH /watches/{id}`, `DELETE /watches/{id}` | My watches. |
| `GET /watching?kind=&id=` | Do I watch this, who else does, which properties a watch can be narrowed to. |
| `GET /prefs`, `PUT /prefs` | The three reviewer rules and the notice period. |

`ontosvc alerts [--today YYYY-MM-DD]` runs a scan from the command line, for a cron job when nobody has the workbench open.

## How it is built

- `src/ontosvc/alerts.py`: tables `alert_watches`, `alerts`, `alert_prefs`; the scan; routes; the demo seed. Mounted from `api.py` in two lines.
- `src/ontosvc/static/app/js/alerts.js` and `alerts.css`: the screen, the watch control, the navigation count, the entity strip. The module loads its own stylesheet. Other files change by a few lines each: `main.js` (route, navigation entry), `entities.js` and `ontology.js` (the Watch button).
- It follows the store rules of doc 13: writes go through `Store.insert` and `Store.update` inside `store.acting`, so alerts, watches and the closing of ended facts are versioned like everything else.
- Routes are under `/ui/team` so that the team gate names the caller and the workbench treats them as present-only: alerts are about now, whatever point in time the screens look at.

## Try it

```
ontosvc demo --db sqlite:///alerts.db --domain temporal     # or the default domain
```

The demo seeds watches for the five sample people and reads six short calls through the normal pipeline, so George opens to a plan change, a seat count change, a denial the agents acted on, a denial of a fact George had confirmed (the agents ask), a subscription that ends in six days, and a fact that ended.

## Checks

- `pytest tests/test_alerts.py`: 9 tests. Baseline and idempotence, scopes, late watchers, denial of a confirmed and of an unconfirmed fact, own changes, renames, end dates with a moved clock, keeping an ended fact, read state shared with the inbox, snooze and done, watches on a class, a property and a fact, the demo seed.
- `node tests/ui/alerts.js http://127.0.0.1:PORT [screenshot-dir]`: 38 browser checks against a fresh demo database, including a live alert after a new call. Not in CI, like the other browser tests.

## Limits

- In-app only. No email, Slack or webhook delivery.
- The demo data is synthetic and read by the rule-based backend. Alerts have not been tried on output of the Claude backend.
- "Key detail" means a single-valued property. There is no way yet for a steward to mark other properties as key for everyone; a person can pick them per watch.
- A change is found when someone's workbench polls or when `ontosvc alerts` runs, not at the moment of the write.
- A scan loads all facts when there is something new, which is fine for thousands of facts and would need an index-backed query beyond that.
- "No longer true" offers no one-click undo when the fact was ended by the population step (a later denial); open the entity to correct it.
- Deleting a fact outright (a purge) raises no alert.
