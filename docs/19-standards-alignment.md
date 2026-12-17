# Aligning the ontology to standards, and exporting it

The agents learn an ontology in the customer's own words: *account*, *ticket*, *policyholder*. To exchange data with
anything else, those words have to be tied to vocabularies other systems already know. This document describes the
alignment feature as built: an offline matcher that proposes mappings to **schema.org** and **FIBO**, a workbench
screen where people accept, correct or rule them out, and exports that carry the result (OWL, SHACL, SSSOM, JSON-LD),
including the review status of everything, which the OWL export did not have before.

Nothing here calls a model. Matching the demo ontology against 5,717 standard terms takes about 0.1 s.

![The Standards screen](img/standards/01-standards.png)

## The idea in one picture

```mermaid
flowchart LR
  subgraph Yours["Learned ontology"]
    C["classes and properties<br/>labels, aliases, definitions,<br/>hierarchy, domain and range"]
  end
  subgraph Std["Standard vocabularies (shipped, offline)"]
    S["schema.org<br/>922 classes, 1,468 properties"]
    F["FIBO + OMG Commons<br/>2,371 classes, 956 properties"]
    X["any OWL / RDFS file<br/>ontosvc align add-vocab"]
  end
  C --> M["Matcher<br/>name, meaning, structure"]
  S --> M
  F --> M
  X -.-> M
  M -- "ranked candidates<br/>relation + confidence + evidence" --> Q[("alignments<br/>bitemporal")]
  Q --> UI["Standards screen<br/>accept, reject, pick, no equivalent"]
  UI -- "decisions (never overwritten<br/>by the matcher)" --> Q
  Q --> E["Exports<br/>OWL, SHACL, SSSOM,<br/>JSON-LD context, instances"]
```

Three rules hold everywhere:

1. **The matcher proposes, a person decides.** A suggestion is never exported as a statement. Only an accepted
   mapping becomes a triple; an undecided one can be included on request, and then only as an annotated axiom with
   its confidence and `align:status "suggested"`.
2. **Decisions are permanent until a person changes them.** Running the matcher again replaces undecided
   suggestions only. A rejected term is not proposed again for that element.
3. **"No equivalent" is an answer.** Much of a customer's ontology has no standard counterpart (*outage*, *seat
   count*). A reviewer can say so per vocabulary, and the screen stops asking.

## Vocabularies

| Vocabulary | Terms | Source | Licence |
|---|---|---|---|
| schema.org | 922 classes, 1,468 properties | `schemaorg-current-https.jsonld`, fetched 2026-12-17 | CC BY-SA 3.0 |
| FIBO (production quickstart) with the OMG Commons ontologies it imports | 2,371 classes, 956 properties | `prod.fibo-quickstart.ttl`, fetched 2026-12-17 | MIT |

Each is shipped as a compact gzip JSON file (151 KB and 189 KB) in `src/ontosvc/align/data/`, holding IRI, label,
definition, parents, domains and ranges. `scripts/build_vocab.py` rebuilds them from the publishers' RDF. FIBO was
chosen as the domain vocabulary because the insurance demo domain maps onto it (insurance policy, policyholder, claim,
party) and because its Commons layer covers organisations, people, places and roles.

Another vocabulary is one command:

```
ontosvc align add-vocab org.ttl --id org --name "W3C ORG" --namespace http://www.w3.org/ns/org# --prefix org
```

It is stored in the state directory, appears as a third column on the screen, and takes part in the next matching run.

## The matcher

For a learned element *e* and a standard term *t* of the same kind, four signals in [0, 1]:

```mermaid
flowchart TB
  subgraph N["name"]
    n1["equal normalised names = 1<br/>(label, or an alias at 0.92)"]
    n2["else IDF-weighted token overlap;<br/>a qualifier of theirs that our own<br/>description supports does not count against"]
    n3["character trigrams for spelling variants"]
  end
  subgraph H["head"]
    h1["their name is the head of ours<br/>auto policy → policy<br/>(we are the narrower thing)"]
  end
  subgraph Me["meaning"]
    m1["IDF-weighted cosine of the two definitions"]
    m2["our definition uses their name"]
    m3["optional: sentence-embedding cosine,<br/>as standard deviations above the mean"]
  end
  subgraph St["structure"]
    s1["class: sits under the match of our parent"]
    s2["class: our properties exist on their class"]
    s3["property: domain fits the match of our domain class"]
    s4["property: range fits the datatype or the range class"]
  end
  N --> R
  H --> R
  Me --> R
  St --> R
  R["raw = (0.62 · max(name, 0.8 · head) + 0.38 · meaning) · guard<br/>+ 0.24 · (structure − 0.5)<br/>guard = 0.7 + 0.3 · min(1, meaning / 0.3)"] --> K["confidence = σ(a · raw + b)<br/>fitted on labelled data"]
```

- **guard** discounts a name that matches with no support from the definitions. This is the homonym problem: a SaaS
  *account* ("an organization that pays for a subscription") has the same name as FIBO's `Account` ("container for
  records associated with a business arrangement") and is a different thing. With the guard, FIBO `Organization`
  (reached through the alias, and named by the definition) gets 0.95 and FIBO `Account` 0.52.
- **structure** is neutral (0.5) when there is no evidence, so it can lift or lower a candidate. Property overlap is
  the strongest part of it: *person* matches `schema:Person` more surely because *email*, *job title* and *works
  for*, learned on its subclasses, are all properties of `schema:Person`.
- Classes are matched parents first, then properties, which lean on the matches of their domain and range classes.
- **Inheritance.** A class whose own name matches nothing takes the match of its parent as "a kind of", at 0.85 of the
  parent's confidence (*support agent* → `schema:Person` because *person* → `schema:Person`). A term the parent
  considered and ranked lower is capped for the child, so *auto policy* follows *policy* to FIBO `InsurancePolicy`
  and does not fall for the plain `Policy` ("system of principles, rules and guidelines").

The relation is read from the kind of evidence:

| Evidence | Relation | In words | OWL axiom when accepted |
|---|---|---|---|
| equal label | `skos:exactMatch` | is the same as | `owl:equivalentClass` / `owl:equivalentProperty` |
| equal alias, or strong overlap | `skos:closeMatch` | is nearly the same as | none (SKOS only) |
| head match, or inherited from the parent | `skos:broadMatch` | is a kind of | `rdfs:subClassOf` / `rdfs:subPropertyOf` |
| chosen by a reviewer | `skos:narrowMatch` | is broader than | none (SKOS only) |
| anything weaker | `skos:relatedMatch` | is related to | none (SKOS only) |

A reviewer can change the relation before or after accepting.

### Embeddings

The task asked for lexical plus embedding matching. Both are built; the default is lexical plus structure only,
because on the labelled set the embedding variant was not better (table below) and the default should need no
download. `ONTOSVC_ALIGN_EMBEDDER=auto` (with `pip install ontosvc[align]`) turns on a 30 MB static model
(model2vec `potion-base-8M`, CPU, about one second for both vocabularies); `st:<model>` uses any
sentence-transformers model. Static-model cosines are positive for every pair, so the signal is how many standard
deviations a term stands above the mean for that element.

## How good is it

`src/ontosvc/evals/alignment.py` holds a labelled set over the two synthetic demo domains: for each of 59 learned
elements and each vocabulary (118 *slots*), the standard terms a careful reviewer would accept, terms that are
defensible but a matter of taste (left out of every score), or nothing. 35 slots have an accepted term; 55 have none.

```
ontosvc eval-align            # add --rows for every slot, --embedder auto for the embedding variant, --strict for exit code
```

| Metric | Gate | Lexical + structure (default) | With embeddings (model2vec) |
|---|---|---|---|
| hit@1: the accepted term is ranked first | ≥ 0.70 | **0.80** | 0.71 |
| hit@3 | ≥ 0.80 | **0.86** | 0.80 |
| MRR | | 0.82 | 0.76 |
| suggestion precision (confidence ≥ 0.5 and right) | ≥ 0.80 | **0.86** (24 of 28) | 0.94 (15 of 16) |
| suggestion recall | ≥ 0.60 | **0.69** | 0.43, fails |
| restraint: no suggestion where nothing exists | ≥ 0.85 | **0.93** | 1.00 |
| calibration error (ECE, 5 bins) | ≤ 0.15 | 0.16, fails | 0.16, fails |

Per domain, default matcher: SaaS hit@1 0.83, precision 0.84, recall 0.70; insurance (held out from calibration)
hit@1 0.75, precision 0.89, recall 0.67.

Read these with care:

- **The labels are mine.** They were written by the author of the matcher (Claude) by reading the two vocabularies,
  not by an independent annotator, and the matcher's rules were developed while looking at the SaaS half.
- **The set is small**: 28 suggestions and 54 judged top candidates. One slot moves precision by 3.5 points.
- **The gates were set before the final numbers** and the calibration gate fails by a little in both variants.
  Confidence is roughly right in rank and too coarse in value: an exact name with no other support lands near 0.5
  to 0.7 whether it is `schema:email` (right) or `schema:Ticket`, an event ticket (wrong). That is what the review
  screen is for.
- **Recall is bounded by vocabulary gaps the words do not bridge**: *email* → FIBO `hasElectronicMailAddress`,
  *region* → `schema:Place`, *team* → `OrganizationalSubUnit` have no lexical path and the small embedding model
  does not find them either. A model call would; none was made (budget).
- No public alignment benchmark (OAEI) was run.

The pytest suite pins floors on these numbers (`tests/test_align.py::test_labelled_set_floors`), so a change to the
matcher that makes them worse fails CI.

## Reviewing: the Standards screen

A new entry, **Standards**, sits under Ontology in the navigation (`#/standards`).

```mermaid
stateDiagram-v2
  [*] --> nothing: matcher finds no candidate
  [*] --> unsure: best candidate under 0.5
  [*] --> suggested: best candidate at 0.5 or more
  suggested --> accepted: Accept (A), bulk accept, or ✓ in the list
  unsure --> accepted: Accept
  nothing --> accepted: pick a term by hand
  suggested --> suggested: Reject (X), next candidate moves up
  suggested --> no_equivalent: No equivalent (N)
  unsure --> no_equivalent: No equivalent (N)
  nothing --> no_equivalent: No equivalent (N)
  accepted --> suggested: Undo (U)
  no_equivalent --> suggested: Undo (U)
  accepted --> accepted: change the relation
  note right of accepted: exported
  note right of no_equivalent: never asked again
```

What is on the screen:

- **Coverage** per vocabulary: accepted, suggested, unsure, no equivalent, nothing found. Clicking a segment filters
  the list to it.
- **The list**: classes as a tree, then properties with domain and range, one column per vocabulary. A solid green
  chip is a decision; a dashed blue chip is a proposal with its confidence and one-click accept and reject.
- **The comparison** for the selected element and vocabulary: a sentence ("account *is nearly the same as*
  Organization", with the relation as a menu), a bridge diagram of both hierarchies, both definitions side by side,
  the properties or domain and range of the standard term, three evidence bars with the reasons in words, the other
  candidates, the rejected ones, and a search box over the vocabulary to pick a term by hand.
- **A review pass is one key per item**: `J` `K` move, `←` `→` switch vocabulary, `A` accept, `X` reject, `N` no
  equivalent, `U` undo. After a decision the selection moves to the next open suggestion.
- **Accept the confident ones** takes every undecided suggestion at 90, 80 or 70 percent or more; each can be undone.
- **Match again** reruns the matcher on the current ontology. A banner asks for it when classes or properties have
  appeared since the last run.

A homonym, shown as a modest suggestion with the evidence that it is only a name:

![schema:Ticket is an event ticket](img/standards/02-homonym.png)

Picking a term by hand when the matcher has nothing:

![Searching schema.org for a term](img/standards/03-pick-by-hand.png)

A property, with domain and range on both sides:

![A property mapping](img/standards/04-property.png)

After a pass:

![After review](img/standards/05-after-review.png)

Writes need the steward role when team roles are enforced (mappings are schema-level decisions). Under time travel
the screen is read-only and shows the mappings as they were, because `alignments` is written through the store and
so has both time axes like every other table.

## Exports

```mermaid
flowchart LR
  A[("alignments")] --> O
  T[("review_tags")] --> O
  T --> I
  ON["ontology version"] --> O["OWL (Turtle)<br/>classes, properties,<br/>rev:status on each,<br/>skos + owl mapping axioms"]
  ON --> SH["SHACL shapes<br/>now with sh:name and sh:description"]
  A --> SS["SSSOM TSV<br/>one row per accepted mapping"]
  A --> CX["JSON-LD context<br/>labels → standard IRIs"]
  A --> I["Instances (Turtle or JSON-LD)<br/>entities also typed with the mapped classes,<br/>facts repeated with the mapped properties,<br/>rev:status on each entity"]
  KB[("entities and facts")] --> I
```

From the screen (**Export** opens a drawer with a preview of each file, mappings and review lines highlighted), from
the API, or from the command line:

| Format | API | CLI |
|---|---|---|
| OWL | `GET /ontology/export?format=owl[&mappings=accepted\|all\|none][&review=false]` | `ontosvc export owl [--mappings all] [--no-review]` |
| SHACL | `…format=shacl` | `ontosvc export shacl` |
| SSSOM mapping table | `…format=sssom` | `ontosvc export sssom` |
| JSON-LD context | `…format=jsonld-context` | `ontosvc export jsonld-context` |
| Instances in standard terms | `…format=instances` or `instances-jsonld` | `ontosvc export instances` |

![The export drawer](img/standards/06-export-owl.png)

### Review tags in OWL

Every class and property now says what review state it is in, who put it there and when:

```turtle
ont:cls_822382e0aeb8477f a owl:Class ;
    rdfs:label "person" ;
    rev:status rev:ACCEPTED ;
    rev:reviewedBy "dana" ;
    rev:reviewedAt "2026-12-17T12:31:08+00:00"^^xsd:dateTime ;
    skos:exactMatch schema:Person ;
    owl:equivalentClass schema:Person .
```

`rev:status`, `rev:reviewedBy` and `rev:reviewedAt` are annotation properties, and the four states are individuals
of `rev:ReviewStatus` with their definitions, so the ontology stays in OWL 2 DL and a reasoner ignores them.
Something no person has looked at is written as `rev:UNREVIEWED`, so "not reviewed" can be told from "exported
without review data". The same annotations are on every entity in the instance export and on the current version
of every fact in the bitemporal export (`GET /temporal/export`).

### Mappings in OWL

An accepted mapping is written three ways: the SKOS assertion, the OWL axiom where the relation has one (table
above), and an `owl:Axiom` annotation with status, confidence, who decided, when, and the matcher's evidence:

```turtle
[] a owl:Axiom ;
    owl:annotatedSource ont:cls_f1bbea0c46344e84 ;
    owl:annotatedProperty skos:closeMatch ;
    owl:annotatedTarget schema:Organization ;
    align:status "accepted" ; align:confidence 0.95 ;
    align:decidedBy "George" ; align:decidedAt "2026-12-17T12:30:41+00:00"^^xsd:dateTime ;
    align:evidence "same name as the alias “organization”", "our own description names this term" .
```

With `mappings=all` an undecided suggestion appears as such an annotation only (`align:status "suggested"`), with no
triple a tool could take for a fact.

### SSSOM and JSON-LD

The mapping table follows [SSSOM](https://w3id.org/sssom): `subject_id`, `predicate_id`, `object_id`,
`mapping_justification` (`semapv:LexicalMatching` for the matcher, `semapv:ManualMappingCuration` for a hand-picked
term), `confidence`, `reviewer_label`, `mapping_date`, with the CURIE map in the header.

![The SSSOM table](img/standards/07-export-sssom.png)

The JSON-LD context names every class and property by its label and points it at the standard IRI where an exact or
close match was accepted, at our own IRI otherwise. The instance export restates the facts: an entity of a class
mapped to `schema:Organization` (exactly, closely, or as a kind of it) is also typed `schema:Organization`, and a
fact on a mapped property is repeated with the standard property, so the file can be loaded by anything that speaks
schema.org or FIBO.

![Facts in standard terms](img/standards/08-export-instances.png)

## Data model and code

```mermaid
erDiagram
  ELEMENT ||--o{ ALIGNMENT : "has candidates"
  VOCAB_TERM ||--o{ ALIGNMENT : "is proposed for"
  ALIGNMENT {
    string id
    string element_id "class or property"
    string vocab "schema, fibo, ..."
    string term "CURIE, or - for no equivalent"
    string relation "exactMatch ... relatedMatch"
    float confidence
    json signals "name, head, meaning, structure, why"
    string status "suggested, accepted, rejected, no_match"
    string origin "agent or human"
    string decided_by
    string decided_at
  }
```

One accepted row at most per element and vocabulary. Rows go through `Store.insert / update / delete`, so each has
a version history on both time axes.

| File | What |
|---|---|
| `src/ontosvc/align/vocab.py` | vocabulary format, loader, registry, importer from any RDF graph |
| `src/ontosvc/align/matcher.py` | signals, scoring, calibration, relation, inheritance, term search |
| `src/ontosvc/align/service.py` | `alignments` table, refresh, decisions, bulk accept, the read model of the screen |
| `src/ontosvc/align/rdf.py` | mapping axioms, SSSOM, JSON-LD context, instance graph in standard terms |
| `src/ontosvc/align/api.py` | routes under `/ui/align` |
| `src/ontosvc/export.py` | review annotations, new formats, `export(o, fmt, store, mappings, review)` |
| `src/ontosvc/static/app/js/align.js`, `align.css` | the screen; the stylesheet is loaded by the module, so `app.css` is untouched |
| `src/ontosvc/evals/alignment.py` | labelled set, metrics, gates, calibration fit |
| `tests/test_align.py` (9 tests), `tests/ui/standards.js` (35 browser checks) | |

Commands: `ontosvc align run | show | accept | vocabularies | add-vocab`, `ontosvc eval-align`. `ontosvc demo`
runs the matcher once, so the screen has suggestions when it opens.

Settings: `ONTOSVC_ALIGN_EMBEDDER` = `none` (default) | `auto` | `m2v:<model>` | `st:<model>`.

## Running it

```
ontosvc demo --db sqlite:///standards.db                    # then open http://127.0.0.1:8000/#/standards
ontosvc demo --db sqlite:///ins.db --domain insurance_claims    # the domain where FIBO has more to say
pytest tests/test_align.py
node tests/ui/standards.js http://127.0.0.1:8000 shots/     # fresh demo database; writes the screenshots above
```

## Not built

- The matcher does not run by itself after a discovery run; the screen shows a banner and a button. One call,
  `Aligner(store).refresh()`, is all the upload flow needs to add.
- Accepted mappings are not shown on the Ontology screen or in the glossary yet; they live on the Standards screen
  and in the exports.
- One accepted term per element and vocabulary. A class cannot be both FIBO `Organization` and FIBO `Customer`.
- No model-assisted matching for the pairs words cannot bridge, and no evaluation on a public alignment benchmark.
- Mappings are not used the other way round yet: a standard term's properties are not offered as candidate
  properties for the learned class.
- The alignments table is not projected to Elasticsearch; the screen reads Postgres (59 elements, one query).
