# Knowledge passes: entity resolution, contradiction handling, entity summaries

Built on 16 December 2026. These are items 5, 3 and 4 of the list in [10-hindsight-graphiti-features.md](10-hindsight-graphiti-features.md). Everything here runs without a model call by default, and nothing in this document was measured with one.

## Result

| Item | What it does now | Offline result |
| --- | --- | --- |
| 5. Entity resolution beyond the name | Joins two entities when they share an identifying value, or a strong name match plus shared facts. Suggests weaker pairs to a reviewer with the evidence. Every merge can be undone | 3 of 3 strong pairs merged, 2 of 2 weaker pairs suggested, 4 of 4 look-alikes kept apart |
| 3. Contradiction handling for any fact | Ends the validity of a fact that a later source denies or replaces. Keeps the fact as history. Asks when it cannot order the two in time or a person stands behind the older fact | 5 of 5 retired at the right date, 0 wrongly retired, 2 of 2 asked |
| 4. Entity summaries backed by quotes | One short list of sentences per entity. Each sentence cites its facts and their source quotes, with a count of supporting passages | Every sentence has a quote; 2 of 2 invented sentences from a test backend were dropped |

The numbers come from a scenario that was written for this work (see [How it was measured](#how-it-was-measured)). They show that the rules do what they are meant to do. They are not an estimate of accuracy on real data.

On the two synthetic gold corpora the passes merge nothing and retire nothing, which is correct: those corpora contain look-alike names of different things (Juniper Labs and Juniper Retail, Redline Autoworks and Redline Motors) and no real duplicates or retractions. The release gates are unchanged.

## Where the passes sit

```mermaid
flowchart LR
  P["Population run<br/>facts and entities from documents"] --> R["1 Entity resolution<br/>resolution.py"]
  R --> C["2 Contradiction handling<br/>contradiction.py"]
  C --> S["3 Entity summaries<br/>summaries.py"]
  R -- "strong pair" --> M[("entity_merges<br/>what was moved, for undo")]
  R -- "weaker pair" --> Q["Review queue<br/>Possible duplicates"]
  C -- "ordered in time,<br/>older fact not locked" --> L[("fact_links<br/>which fact ended which")]
  C -- "no dates, or a person<br/>confirmed the older fact" --> Q2["Review queue<br/>Possibly out of date"]
  S --> V[("entity_summaries<br/>versioned")]
  Q & Q2 -- "a person decides" --> RL["Rules<br/>must-link, cannot-link,<br/>not-a-contradiction"]
  RL --> R & C
```

The order matters. Two records of one company have to be joined before a denial in one document can be matched with the statement in another, and summaries are written last so that they describe the result.

All three passes are idempotent and read the store as they find it. They run at the end of every population run, and can be run at any time with `ontosvc knowledge` or `POST /knowledge/run`. If another process changes facts in between (a document is deleted, near-duplicate facts are merged), the next run brings everything in line. A second run with nothing new changes nothing; that is a gate.

| Setting | Values | Default |
| --- | --- | --- |
| `ONTOSVC_RESOLUTION` | `auto` (merge strong pairs, suggest the rest), `suggest` (never merge), `off` | `auto` |
| `ONTOSVC_CONTRADICTION` | `rules`, `model`, `off` | `rules` |
| `ONTOSVC_SUMMARIES` | `template`, `model`, `off` | `template` |

The defaults make no model call, whichever backend the service runs on.

## Entity resolution beyond the name

Population resolves a name while it reads one document: normalised name, aliases, one-edit spelling variants. That misses "IBM" and "International Business Machines", and it cannot tell that two contacts with the same email are one person. Doc 08 lists this as a limit: look-alike detection compared names only.

```mermaid
flowchart TB
  A["Two active entities<br/>of related classes"] --> B{"Blocked together?<br/>shared name token, acronym,<br/>or the same key value"}
  B -- no --> X["Not compared"]
  B -- yes --> E["Evidence"]
  E --> K["Key<br/>same value of the class's<br/>identifying property"]
  E --> N["Name<br/>company suffix 0.97, acronym 0.85,<br/>initial 0.85, contains 0.80,<br/>close spelling 0.80 and up"]
  E --> F["Shared facts<br/>same property, same other end;<br/>rare ones count for more"]
  E --> G["Shared company<br/>mentioned in documents with<br/>the same other entities"]
  E --> V["Against<br/>different key values, different value of a<br/>single-valued property, different numbers in<br/>the names, a fact linking the two, a cannot-link rule"]
  K & N & F & G & V --> D{"Decision"}
  D -- "same key, or name at least 0.85<br/>and context at least 0.5,<br/>nothing against, not both locked" --> M["Merge now<br/>recorded, can be undone"]
  D -- "score at least 0.55, or strong<br/>evidence with something against" --> SG["Suggest to a reviewer<br/>with the evidence"]
  D -- otherwise --> SK["Leave alone"]
```

- **Key.** A class can declare an identifying property with the existing `set_key` op (for example email on person). Equal values merge; different values keep two entities apart, however alike their names are.
- **Context.** `context = min(1, shared facts / 2 + shared company / 4)`, where each shared fact counts `1 / log2(1 + how many entities have it)`. Two accounts that both use a feature every account uses share almost nothing.
- **Score.** `0.6 × name + 0.4 × context`, or 0.97 when the keys are equal.
- **Which one survives.** The entity a person has touched, then the one with more facts, then the longer name. The other name becomes an alias.
- **Undo.** `entity_merges` records the ids of every mention and fact the merge re-pointed. Undo puts them back, restores the alias list, and writes cannot-link rules so the pair is not joined or suggested again.
- **People win.** An entity a person confirmed is never merged away by the agent when both sides are locked. A reviewer's "keep apart" is a cannot-link rule; a reviewer's "merge" writes must-link rules, as manual merges already did.

![Possible duplicates in the review queue, each with the evidence for and against](img/knowledge/05-possible-duplicates.png)

## Contradiction handling for any fact

Population already retires the old value of a single-valued property when a newer one arrives. Everything else stayed current for ever: "Acme uses SSO" and, three months later, "Acme no longer uses SSO" were both shown as true.

| Case | Example | What happens |
| --- | --- | --- |
| Denial | "Globex uses SSO" (1 Feb), "Globex no longer uses SSO" (1 May) | The earlier statement ends on 1 May. It also works the other way round: a denial ends when the thing is asserted later |
| Replacement in the wording | "Globex integrates with Slack" (Feb), "We moved from Slack to Teams" (June) | The Slack fact ends on the date of the June call. The wording must name the old value in the place where a replaced thing is named |
| Single-valued property with two dated values | Two records of one account are merged, one says Summit (Feb), one says Apex (June) | The older value ends when the newer one starts. Population does this as facts arrive; this covers what a later merge puts together |
| Addition | "Also added Zendesk alongside Jira" | Nothing. Both hold |
| Cannot be ordered | Asserted and denied, no dates | Nothing changes. A "Possibly out of date" item asks a reviewer |
| A person confirmed the older fact | The Jira fact is locked, a newer call says "switched from Jira to Zendesk" | Nothing changes. The item proposes the change and the date |
| The replacing wording is in the older document | "Moved from Teams to Slack" (March), "integrates with Teams" (September) | Nothing. An older source cannot end what a newer one says |

```mermaid
sequenceDiagram
  participant Feb as Call, 1 Feb
  participant Jun as Call, 1 June
  participant Pop as Population
  participant Con as Contradiction pass
  participant KB as Knowledge base
  participant Rev as Reviewer
  Feb->>Pop: "Globex integrates with Slack."
  Pop->>KB: fact A (Slack), valid from 1 Feb
  Jun->>Pop: "We moved from Slack to Teams last month."
  Pop->>KB: fact B (Teams), valid from 1 June
  Con->>KB: read current facts of Globex, "integrates with"
  Note over Con: B's quote says "moved from Slack to",<br/>A's value is Slack, B is newer
  Con->>KB: A: valid to 1 June, status superseded (kept)
  Con->>KB: fact_links: B ended A, reason replacement, the wording
  Rev->>KB: later: undo
  KB-->>Rev: A is current again and locked, rule: never end A because of B
```

Nothing is deleted. Ending a fact is one function, `contradiction.close_fact`, which sets `valid_to` and the status `superseded` and logs the op. It calls the store's `close_valid` when the store has one, so it follows the bitemporal store being built in parallel without a change here. `contradiction.on_facts_removed` reopens a fact when the fact that ended it is removed, which is what a cascade from a deleted document needs.

The judgement "does the newer fact end the older one" is a backend step. The rules are the offline implementation. In `model` mode a backend's `contradicts(new, old)` is asked, and only about pairs whose newer fact carries change wording (moved, switched, replaced, no longer, instead of, used to), so the number of calls is bounded by how often sources talk about change, not by the number of fact pairs.

![Possibly out of date: both facts, their quotes, and why the agents did not act](img/knowledge/06-possibly-out-of-date.png)

## Entity summaries backed by quotes

```mermaid
flowchart LR
  F["Facts of the entity<br/>current, ended, denied, asked for;<br/>rejected ones left out"] --> W["Write sentences<br/>templates, or a backend"]
  W --> CK{"Does the sentence cite<br/>at least one of these facts?"}
  CK -- no --> DR["Dropped and counted"]
  CK -- yes --> AT["Attach the quotes of the cited facts<br/>and the number of passages"]
  AT --> ST[("New version<br/>earlier versions kept")]
  F -. "hash of facts, state,<br/>review tag, evidence" .-> H{"Changed since<br/>the current version?"}
  H -- no --> SKIP["Left as it is"]
  H -- "yes, written by the agent" --> W
  H -- "yes, written by a person" --> STALE["Marked out of date,<br/>text untouched"]
```

- **Sentences.** The offline writer makes one sentence per property and direction for what holds now, and marks the rest: "Earlier: … (until date)" for an ended fact, "Denied: …", "Denied earlier: …", "Asked for: …", "Discussed as a possibility: …". Current sentences come first, then by number of supporting passages. At most 12.
- **Proof.** Each sentence carries the ids of its facts, up to two quotes with document, offsets and speaker, and `proof_count`, the number of distinct passages behind it. The summary's own `proof_count` is the number of distinct passages behind the entity. `summaries.proof_counts` gives the same number per fact.
- **Nothing unsupported.** A sentence that cites no fact of this entity is dropped, whoever wrote it. A model backend therefore cannot add knowledge through a summary; the worst it can do is word a cited fact badly.
- **Freshness.** A read compares the hash at once, so a summary says it is out of date before any refresh has run. A refresh rewrites only entities whose facts changed.
- **People.** A person can write the text. That version is locked, is never overwritten, is marked out of date when the facts change, and can be handed back to the agents.

```mermaid
stateDiagram-v2
  [*] --> Generated: first facts arrive
  Generated --> Generated: facts change, new version
  Generated --> Written: a person edits the text
  Written --> OutOfDate: facts change
  OutOfDate --> Written: the person edits again
  Written --> Generated: handed back
  OutOfDate --> Generated: handed back
```

![An entity page with its summary; a sentence opened to show the quote behind it](img/knowledge/01-summary.png)

## What a person sees and can do

| Where | What |
| --- | --- |
| Entity page, top | The summary. Select a sentence to read its quotes; select a quote to open the source at that passage. Edit, refresh, or hand back |
| Entity page, side | "Done by the agents": merges into this entity and facts of it that were ended, each with the reason and an Undo |
| Review, "The agents' doubts" | Two new kinds: Possible duplicates (same or different) and Possibly out of date (end the older fact at a date, or both still hold) |
| MCP `get_entity` | The summary with per-sentence quotes and proof counts, before the facts |

## API

| Route | Purpose |
| --- | --- |
| `POST /knowledge/run?only=resolution,contradiction,summaries` | Run the passes now |
| `GET /entities/{id}/summary`, `/summary/history` | Current summary with staleness; all versions |
| `POST /entities/{id}/summary/refresh` | Rewrite if the facts changed |
| `PUT /entities/{id}/summary`, `POST /entities/{id}/summary/release` | A person's own text; hand it back |
| `GET /resolution/candidates` | Scored pairs, the evidence, and what a run would do. Changes nothing |
| `GET /resolution/merges`, `POST /resolution/merges/{id}/undo` | Merges made, and undo |
| `GET /contradictions?entity_id=&assertion_id=`, `POST /contradictions/{id}/undo` | Facts ended by a newer fact, and undo |
| `POST /review/items/{id}/decision` | Also decides `duplicate` and `contradiction` items (for the second, `edit.valid_to` sets the date) |

`GET /entities/{id}` now includes `summary`. A population run reports the passes under `stats.knowledge`.

## Storage

Three new tables, defined like the others and written only through the store's insert and update, with no deletes. The bitemporal work in progress versions every such write on the transaction axis, so these tables get that axis without code here.

```mermaid
erDiagram
  entities ||--o{ entity_summaries : "has versions"
  entities ||--o{ entity_merges : "source and target"
  assertions ||--o{ fact_links : "a ended b"
  entity_summaries {
    string entity_id
    int version
    bool current
    text text
    json sentences
    int proof_count
    string source_hash
    bool stale
    bool locked
    string origin
  }
  entity_merges {
    string source_id
    string target_id
    float score
    json evidence
    json moved
    string status
  }
  fact_links {
    string kind
    string a_id
    string b_id
    string reason
    text detail
    string ended_at
    string status
  }
```

## How it was measured

The gold corpora cannot score these passes, because they contain no duplicate under two names and no fact that is later denied or replaced. `ontosvc eval-knowledge` builds a small knowledge base with planted cases and known answers directly in the store (34 entities, 52 facts, 9 planted pairs), so the score does not depend on extraction. It runs in CI.

| Gate | Value | Threshold | Hard |
| --- | --- | --- | --- |
| Automatic merges that are correct | 1.0 | 1.0 | yes |
| Pairs kept apart that should be | 1.0 | 1.0 | yes |
| True duplicates found (merged or suggested) | 1.0 | 0.8 | no |
| Suggestions that are true duplicates | 1.0 | 0.5 | no |
| Retired facts that should have been retired | 1.0 | 1.0 | yes |
| Facts that should be retired and were | 1.0 | 0.8 | no |
| Retired at the right date | 1.0 | 1.0 | no |
| Facts a person confirmed that the agent retired | 0 | 0 | yes |
| Summary sentences backed by at least one quote | 1.0 | 1.0 | yes |
| Current facts covered by the summary of their subject | 1.0 | 0.95 | no |
| Unsupported sentences from a backend that got in | 0 | 0 | yes |
| Undo restores the state exactly | 1.0 | 1.0 | yes |
| A second run changes nothing | 1.0 | 1.0 | yes |

Other checks:

- `pytest`: 20 new tests in `tests/test_knowledge.py`, including the whole loop over HTTP on text that goes through extraction, and the two model steps against a fake client.
- `tests/ui/knowledge.js` (Playwright, 23 checks, not part of `pytest`): drives the real UI through every action above and checks each write through the API. It produced the screenshots here.
- The existing release gates on both synthetic domains: unchanged against the committed baselines.

## Limits

- **The scenario was written by the author of the rules.** A perfect score there says the rules behave as designed on cases that were thought of. It says nothing about recall on real transcripts, where people state change in ways the wording rules do not list.
- **Replacement is found only when the old value is named** near wording that signals change. "We are on Teams these days" does not end a Slack fact. That is the case the `model` mode is for.
- **The two model steps have never been run against a model.** `contradicts` and `summarize` exist in the Claude backend and are tested against a fake client only. They are off by default. A first live run should be small and budgeted: one `contradicts` call per pair with change wording and one `summarize` call per changed entity, both on the small model.
- **Name evidence is built for Latin-script names** of companies and people. Nicknames (Bob and Robert) and transliterations are not handled.
- **The context score needs facts.** Two records with a matching name and nothing known about either are suggested, not merged.
- **A single-valued property that genuinely changed blocks an automatic merge** (two records of one account with different plans). Such pairs go to a reviewer. After the merge the contradiction pass orders the two values.
- **Template sentences are plain.** They read "Dana Rahimi, Maria Lopez and D. Rahimi works for Globex". Property labels are used as written.
- **Candidate search compares pairs inside name blocks in memory**, like the other read models. Comfortable to some tens of thousands of entities.

## Reproducing

```bash
pytest -q tests/test_knowledge.py
ontosvc eval-knowledge --out eval_results/knowledge-scenario.json

# the scenario in the workbench, and the browser test
ontosvc demo --db sqlite:///kn.db --domain knowledge --port 8766 &
node tests/ui/knowledge.js http://127.0.0.1:8766 shots/
```
