# Ontology extraction: state of the art survey and algorithm design

Dec 15, 2026 · @George Stamatakis

## Summary

Build a guided-open extraction pipeline with EDC-style canonicalization against a versioned ontology, where every schema change, whether proposed by an agent or made by a human, is an operation in one append-only log. No open source framework does ontology induction, instance extraction, entity resolution and durable human curation together, so the core loop should be our own, in Python, borrowing proven pieces.

- **Schema loop:** EDC's extract, define, canonicalize (on WebNLG the self-canonicalized schema has 200 relations at 0.956 precision, against 529 at 0.982 uncanonicalized), plus AutoSchemaKG's multi-level conceptualization for proposing parent classes.
- **Instances:** schema-guided extraction where every type carries a written definition and examples (GoLLIE: +13 F1 zero-shot from guidelines), with events as first-class nodes and polarity, modality and time on every fact.
- **Entity resolution:** blocking, then LLM set clustering (12 to 108 times fewer calls than pairwise at equal accuracy).
- **Human in the loop:** typed, locked operations that later runs cannot undo; corrections stored as examples that steer future extraction; a review queue ranked by uncertainty.
- **Evaluation:** OLLM's graph metrics for the ontology, WebNLG-style strict F1 and faithfulness for facts, B-cubed for entity resolution, and hard CI gates for edit durability and schema validity, all on a double-annotated in-domain gold set.

The biggest risk is that published numbers come from prose benchmarks; on dialogue, direct prompting drops to about 59 F1 on DialogRE, so the gold set is the first thing to build.

## Problem framing

The system has to learn two things at once: the schema (TBox: classes, relation types, attributes, constraints) and the facts that conform to it (ABox: instances, their attributes, and relations between them). Both change as new transcripts and Confluence pages arrive, and a human can override either.

| Dimension | What we are dealing with | Why it matters for the algorithm |
| --- | --- | --- |
| Call transcripts | Speaker turns, disfluencies, ASR errors, coreference across many turns, hedged or negated claims ("we don't use Salesforce anymore") | Needs speaker-aware chunking, negation and temporal handling, and provenance down to the utterance |
| Confluence pages | Semi-structured: headings, tables, macros, links, page hierarchy, versions | Structure gives free schema hints (tables are attribute lists, page trees are taxonomies) |
| TBox output | Classes with is-a hierarchy, typed relations with domain and range, attributes with datatypes and cardinality | Must be exportable as OWL or SHACL and kept small and non-redundant |
| ABox output | Resolved entities with stable IDs, typed relations, attribute values, each linked to source spans | Entity resolution across documents is where most quality is won or lost |
| Human in the loop | Rename, merge, split, reparent, delete classes; approve or reject facts; add constraints | Every edit must be a durable, replayable operation that steers future extraction, not a one-off patch |
| Service | Go or Python, multi-tenant, incremental | Stages must be idempotent and versioned so a schema change can re-type old instances |

The working definition used below: given a corpus D and an optional seed ontology O0, produce a versioned ontology O\_t and knowledge graph K\_t such that every fact in K\_t conforms to O\_t, every element has provenance in D, and human edits H are never silently undone by later runs.

## LLM-based ontology learning

Ontology learning research splits into subtask pipelines (term typing, taxonomy discovery, relation extraction) and end-to-end generation; taxonomy discovery is consistently the weakest link, and the evaluation metrics from OLLM are the most reusable artefact for us.

| Work | Approach | What it shows | Use for us |
| --- | --- | --- | --- |
| [LLMs4OL 2025 challenge](https://www.tib-op.org/ojs/index.php/ocp/article/view/2913) | Shared task: Text2Onto, term typing, taxonomy discovery, non-taxonomic relations | Best systems are hybrids: commercial LLM plus domain-tuned embeddings, RAG and ensembles | Task decomposition and benchmark splits to test our components |
| [OLLM, NeurIPS 2024](https://arxiv.org/pdf/2410.23584) | Fine-tuned LLM generates whole taxonomy subgraphs, with a regulariser against frequent-concept overfitting | Best on most metrics on Wikipedia and arXiv. Wikipedia Graph F1 0.644 vs 0.544 for Hearst and 0.639 for zero-shot prompting; the clearer gain over prompting is structural (motif distance 0.080 vs 0.341) | Its metric suite (Fuzzy, Continuous and Graph F1, Motif distance) for TBox evaluation |
| [OntoLearner, 2026](https://arxiv.org/pdf/2607.01977) | MIT-licensed Python library, 180 ontologies in 22 domains | Term typing is easy (median recall above 95%); taxonomy discovery is hard (9 to 37% recall with retrievers, about 69% with LLM-augmented retrieval) | Off-the-shelf benchmark harness; tells us to spend effort on hierarchy induction |
| [Ontogenia and Memoryless CQbyCQ](https://arxiv.org/abs/2503.05388) | Prompting strategies that draft OWL from user stories and competency questions | o1-preview with Ontogenia beat novice ontology engineers in expert review | Competency questions as the requirement spec and a test oracle |
| [OntoChat](https://arxiv.org/html/2408.15256v3) | Conversational agent that elicits user stories and competency questions | LLM-assisted requirements engineering speeds up the human side | Pattern for the human guidance UI |
| [NeOn-GPT](https://eprints.soton.ac.uk/511839/1/neon_gpt_2_final.pdf) | LLM pipeline mapped onto the NeOn ontology engineering method, with checkpoints | Process scaffolding reduces modelling errors | Staged pipeline with review gates |

The [LLM-empowered KG construction survey (2025)](https://arxiv.org/pdf/2510.20345) frames this as top-down (LLM assists an ontology engineer, driven by competency questions) versus bottom-up (schema induced from data, as in EDC and AutoSchemaKG). Our setting needs both: bottom-up induction from transcripts, with top-down competency questions from the human to steer and to test.

Guess, not verified: none of these were evaluated on conversational transcripts, so expect lower precision than the reported numbers until we build our own gold set.

## KG construction and schema induction

The strongest recent pattern is extract openly first, then canonicalize against a growing schema. EDC is the cleanest formulation of it, AutoSchemaKG shows it scales, and KGGen and KARMA add the clustering and verification stages we need.

| Work | Core idea | Reported result | Use for us |
| --- | --- | --- | --- |
| [EDC, EMNLP 2024](https://arxiv.org/pdf/2404.03868) ([code](https://www.github.com/clear-nus/edc)) | Open IE, then the LLM writes a definition per relation, then definitions are embedded and matched to the schema; the LLM picks from top-5 candidates or "none". Target-alignment mode drops unmatched relations; self-canonicalization mode grows the schema. A trained Schema Retriever feeds relevant relations back into a refinement pass (EDC+R) | EDC+R with GPT-4: WebNLG partial F1 0.820 vs 0.767 (REGEN); REBEL 0.601 vs 0.385 (GenIE). Self-canonicalized WebNLG schema: 200 relations at 0.956 precision, vs 529 at 0.982 uncanonicalized and 280 at 0.724 for CESI | Backbone of our schema loop. The two modes map directly to "frozen" and "open" parts of the ontology |
| [AutoSchemaKG, ACL 2026](https://arxiv.org/pdf/2505.23628) ([code](https://github.com/HKUST-KnowComp/AutoSchemaKG)) | Three extraction passes: entity-entity, entity-event, event-event. Conceptualization asks the LLM for at least 3 abstract phrases per node at varied abstraction levels, giving types bottom-up | ATLAS: built from 50M documents; the largest of its three graphs has 937M nodes and 5.96B edges. Triple precision 95.7 to 100%, recall 85 to 94% (LLM judge). Induced types against existing schema types: BERTScore recall 81 to 99% depending on dataset | Events as first-class nodes fit calls well ("customer escalated after outage"). Multi-level conceptualization gives candidate superclasses |
| [KGGen, NeurIPS 2025](https://arxiv.org/html/2502.09956v2) ([code](https://github.com/stair-lab/kg-gen)) | Entities first, then triples, then iterative LLM clustering of entities and relations (S-BERT plus BM25 retrieval, LLM picks canonical alias) | MINE-1 fact retention 66.1% vs 47.8% GraphRAG; 98% valid triples; relations reused about 10 times vs 2 | Dedup design for entities and relation labels; MINE as a retention metric |
| [iText2KG, WISE 2024](https://arxiv.org/pdf/2409.03284) ([code](https://github.com/AuvaLab/itext2kg)) | Incremental: each new document's entities and relations are matched by embedding to the existing graph before insertion | Fewer duplicates than naive per-document extraction | Incremental ingestion for a stream of calls |
| [KARMA, NeurIPS 2025](https://arxiv.org/html/2502.06472v2) | Nine specialised agents: ingestion, reader, summariser, entity and relation extraction, schema alignment, conflict resolution (LLM debate), evaluator | 83.1% LLM-verified correctness, 18.6% fewer conflict edges on 1,200 PubMed papers | Agent roles and a conflict-resolution step that routes low-confidence contradictions to humans |
| [GraphRAG](https://microsoft.github.io/graphrag/prompt_tuning/auto_prompt_tuning) | Entity and relation extraction plus community summaries; optional entity-type discovery during prompt tuning | KGGen's manual check found its triples rarely clean | Good for retrieval, weak as a schema learner; not recommended as the core |

What none of them do well, and where our design has to add something: entity resolution across documents (EDC lists it as a limitation), hierarchy (is-a) induction, and durable human edits.

Two 2026 papers that the [architecture doc](https://claude.ai/artifact/8Yamxr1exRUpgG9oYx8wAi) builds on belong in this family. [SCOPE and SCION (ICML 2026)](https://arxiv.org/pdf/2607.21610) is a schema-induction benchmark over 24 public extraction datasets plus a reference pipeline whose LLM calls may only pick from mined candidates and must cite evidence: literal edge F1 0.75 against 0.68 for an LLM-only baseline on the same model. [AutoOntic (2026 preprint)](https://arxiv.org/pdf/2611.15467) covers the hierarchy gap: it orders types by a generality score, inserts each top-down with LLM parent and child checks into a single-parent forest, and sets domain and range to the lowest common ancestor of observed types.

## Entity and relation extraction, entity resolution

Schema-guided extraction with written definitions per type is the best-supported way to fill an ontology, and set-based LLM clustering is the cheapest accurate way to resolve entities.

- **Guidelines beat labels.** [GoLLIE (ICLR 2024)](https://arxiv.org/html/2310.03668v5) writes each type as a Python dataclass with a docstring guideline; guidelines lift zero-shot F1 from 42.3 to 55.3. Implication: every class and relation in our ontology carries a definition, positive and negative examples, and that text is what the extractor sees.
- **Schema-as-code, recursive filling.** [SPIRES / OntoGPT](https://arxiv.org/html/2304.02711v2) turns a LinkML schema into prompts, recurses into nested classes, and grounds values to identifiers; grounding to GO IDs went from 3/100 correct to 98/100. LinkML is a good canonical schema format for us because it compiles to OWL, SHACL, JSON Schema and Pydantic.
- **Dialogue is harder than prose.** On [DialogRE](https://arxiv.org/html/2404.17802v1), fine-tuned LLaMA-7B reaches 79.0 F1 and zero-shot GPT-3.5 reaches 74 to 75 with restrictive or yes-no prompts per candidate relation, at higher cost, but vanilla direct prompting drops to 58.9. The earlier fine-tuned state of the art, HiDialog, is 77.1. Guess, not from the paper: speaker arguments and fine-grained social relations will stay error-prone.
- **Cheap extractors for recall.** [GLiREL (NAACL 2025)](https://arxiv.org/html/2501.03172) and the GLiNER family do zero-shot NER and relation classification with small encoders. Guess: useful as a high-recall, low-cost first pass that the LLM then verifies, not as the main extractor.
- **Entity resolution by clustering, not pairs.** [In-context clustering ER (2025)](https://arxiv.org/html/2506.02509v1) gives the LLM sets of about 9 records from about 4 entities and asks for clusters: 12 to 108 times fewer API calls than pairwise matching, with equal or better accuracy (Cora 0.90 vs 0.88). KGGen's iterative clustering is the same idea applied to relation labels. Classical blocking (embeddings plus BM25, or Splink-style rules on attributes like domain names and emails) feeds candidates into it.

Transcript-specific steps none of the papers cover, all marked as design guesses: speaker diarisation labels mapped to people entities, negation and modality tagging ("we might move off Jira"), temporal scoping of facts to the call date, and filtering of small talk before extraction.

## Open source frameworks

No framework covers ontology induction, instance extraction, entity resolution and human curation together. The recommendation is to build the core loop ourselves in Python, borrowing EDC's canonicalization, KGGen's clustering and Graphiti's temporal fact model, and to treat the rest as reference code.

| Framework | Language, license | Schema handling | Entity resolution | Temporal / provenance | Verdict |
| --- | --- | --- | --- | --- | --- |
| [EDC](https://www.github.com/clear-nus/edc) | Python, MIT | Grows or aligns to a relation schema via definitions | None | None | Port the algorithm, not the code (research repo) |
| [AutoSchemaKG](https://github.com/HKUST-KnowComp/AutoSchemaKG) | Python, MIT | Bottom-up concepts per node, entities plus events | Limited | Source links | Borrow conceptualization prompts |
| [KGGen](https://github.com/stair-lab/kg-gen) | Python, MIT | Free-form; custom types not documented | Iterative LLM clustering of entities and relations | Chunk-level | Borrow the clustering stage |
| [iText2KG / ATOM](https://github.com/AuvaLab/itext2kg) | Python, Apache-2.0 | Incremental matching to existing graph | Embedding match on insert | ATOM adds dual-time temporal KG | Reference for incremental merge |
| [Graphiti (Zep)](https://github.com/getzep/graphiti) | Python, Apache-2.0 | Pydantic entity and edge types, or learned | LLM-driven node dedupe and edge resolution | Bi-temporal, facts invalidated not deleted; MCP server | Strong candidate for the ABox store and fact lifecycle |
| [Neo4j GraphRAG Python](https://neo4j.com/docs/neo4j-graphrag-python/current/user_guide_kg_builder.html) | Python, Neo4j-backed | Node types, relation types, patterns; can extract a schema from text; flags to keep or prune off-schema output | Exact name merge, spaCy and fuzzy resolvers | Lexical graph links entities to chunks | Good pipeline scaffolding if Neo4j is the store |
| [cognee](https://docs.cognee.ai/core-concepts/further-concepts/ontologies.md) | Python | Grounds extracted entities to an OWL file by fuzzy name match (0.8 cutoff); annotate or strict mode | Name-based | Chunk-level | Too shallow for schema learning |
| [TrustGraph](https://docs.trustgraph.ai/guides/ontology-rag/) | Python, Apache-2.0 | Imports OWL (Turtle); extraction conforms to it | Not documented | Not documented | Consumer of a finished ontology, not a learner |
| [OntoGPT / SPIRES](https://arxiv.org/html/2304.02711v2) | Python, LinkML | LinkML schema drives recursive prompts; grounding to ontology IDs | Grounding, not clustering | Source spans | Borrow LinkML as the schema format |
| [OntoLearner](https://arxiv.org/pdf/2607.01977) | Python, MIT | Benchmarks for term typing, taxonomy, relations | N/A | N/A | Use as the TBox test harness |
| [GraphRAG](https://microsoft.github.io/graphrag/prompt_tuning/auto_prompt_tuning) | Python, MIT | Entity types optionally discovered at prompt tuning | Name-based | Community summaries | Retrieval layer at most |

Go option: Go has no mature equivalents; the realistic split is Python for the extraction and learning workers, with Go for the API, job orchestration and ontology store if you prefer it there. Guess: LLM SDKs and embedding tooling in Go are adequate for calling models but not for the ML pieces (clustering, retriever training).

## Schema evolution and human feedback

The literature handles evolution as "propose an edit, validate it, then apply it", and human feedback as either schema review gates or labelled examples. Nobody publishes a full system where human edits are durable, replayable operations; that is our main design contribution.

**How schema change is handled today**

- **Grow-only canonicalization.** EDC self-canonicalization adds a relation only when the LLM cannot merge it into an existing one. Simple, but it never merges or splits after the fact.
- **Propose, validate, apply.** [Evo-DKD (2025)](https://arxiv.org/html/2507.21438v1) has the LLM propose subclass and relation edits with a natural-language justification, checks domain and range consistency and duplicates, and either applies or flags the edit. Small evaluation (40 pairs per domain) and a simulated architecture, so treat it as a pattern, not evidence.
- **Conflict debate.** KARMA's conflict-resolution agent runs an LLM debate on contradicting triples and sends low-confidence cases to experts.
- **Temporal invalidation.** Graphiti never deletes a contradicted fact; it closes its validity window, so history and audit survive.
- **Version diffing.** [OM4OV](https://arxiv.org/html/2409.20302v9) reuses ontology matching (an LLM multi-agent matcher) to detect what changed between two ontology versions, useful for re-mapping instances after a schema change; it is weak at detecting updated (versus added or removed) entities.

**How human feedback is used today**

- **Iterative schema review.** [SCHEMA-MINER (LLMs4SchemaDiscovery)](https://arxiv.org/pdf/2504.00752) drafts a schema from a domain spec, refines it on 1 to 10 expert-chosen documents, then on 100+ uncurated ones, with expert review each round. Experts gave both free-text feedback (merge, group, missing, unclear) and direct edits; the two combined worked best.
- **Competency questions.** Ontogenia and OntoChat use human-written competency questions as the spec. They double as regression tests: the ontology must be able to answer them.
- **Active example selection.** [APIE (2025)](https://arxiv.org/html/2508.10036v1) ranks unlabelled inputs by disagreement across sampled outputs, format failures and content variance, sends the top ones to a human, and uses the labels as few-shot examples: +6 to +12 average F1 over zero-shot. [APE](https://arxiv.org/pdf/2408.04637) does the same for entity matching with self-consistency entropy.

**What this means for the design**

1. Human edits are first-class operations in an append-only log (rename, merge, split, reparent, deprecate, add constraint, approve or reject fact), and the current ontology is a fold over that log. Re-running extraction can never undo a human operation because the canonicalizer reads the log as hard constraints.
2. Human corrections become few-shot examples and negative examples on the type's definition, so feedback changes future extraction, not just the current graph.
3. Uncertainty (self-consistency disagreement, low canonicalization margin, ER clusters near threshold) decides what reaches the human queue, so review effort goes where the model is unsure.

## Recommended algorithm design

Recommendation: a guided-open extraction pipeline with EDC-style canonicalization against a versioned ontology, where every schema change (from the evolution agent or a human) is an operation in one append-only log. Working name: Curated Canonicalization Loop (CCL).

```mermaid
flowchart LR
  subgraph DOC["Per-document pipeline"]
    direction TB
    S1["1 Ingest and segment"] --> S2["2 Extract candidates<br/>(guided-open, k=3 samples)"]
    S2 --> S3["3 Define and canonicalize<br/>(EDC, top-5 or none)"]
    S3 --> S4["4 Resolve entities<br/>(blocking + set clustering)"]
    S4 --> S5["5 Verify facts<br/>(entailment, SHACL, conflicts)"]
    S5 --> S6["6 Commit<br/>(bi-temporal store)"]
  end
  subgraph ONT["Ontology loop (batch)"]
    direction TB
    EV["Evolution agent<br/>cluster, conceptualize, propose ops"]
    RV["Human review queue"]
    LOG[("Append-only op log<br/>ontology = fold over log")]
    EV -- "every op in v1" --> RV
    RV -- "typed, locked ops" --> LOG
    EV -. "after v1: confident additive ops" .-> LOG
  end
  S3 -- "unmatched types" --> EV
  S5 -- "contradictions, low confidence" --> RV
  LOG -- "definitions, examples, hard constraints" --> S2
  LOG --> S3
```

The left column runs per document; the right column is the ontology loop that runs in batches. Unmatched types from step 3 feed the evolution agent, proposals go to a human (after version 1, confident additive ones can apply automatically), whose edits land in the same log that guides the next run.

**Per-document pipeline**

1. **Ingest and segment.** Confluence via its REST API, keeping page tree, headings and tables; transcripts as speaker turns with timestamps and the call date. Chunk on turn and section boundaries, filter small talk, and keep character offsets for provenance. Free schema hints: Confluence tables become attribute candidates and page trees become taxonomy candidates.
2. **Extract candidates (guided-open).** One structured-output LLM call per chunk, prompted with the retrieved relevant slice of the ontology (EDC Schema Retriever idea), each type shown with its definition and examples (GoLLIE). The output schema allows an "other" slot so new types can surface. Every item carries: span, speaker, polarity, modality (stated, planned, hypothetical), and time. Events are first-class (AutoSchemaKG). Run k=3 samples on a cheap model and keep agreement as an uncertainty signal (APIE).
3. **Define and canonicalize.** For each novel type or relation label, the LLM writes a one-line definition; embed it, retrieve top-5 ontology elements, and have the LLM pick one or "none" (EDC). Approved (human-locked) parts of the ontology run in target-alignment mode: no new siblings without review. Open parts run in self-canonicalization mode: "none" becomes a pending type.
4. **Resolve entities.** Block by embedding plus BM25 plus deterministic keys (email, domain, account ID), then in-context set clustering of about 9 candidates per call. Each entity gets a stable ID; merges and splits are logged operations, so a human can revert one.
5. **Verify facts.** An LLM entailment check of each fact against its source span (drop or downgrade unsupported ones), SHACL validation of domain, range and cardinality, and conflict detection against current facts. Contradictions close the old fact's validity window (Graphiti model) when the newer source is authoritative, otherwise go to review (KARMA).
6. **Commit.** Write to a bi-temporal store: valid time from the source, transaction time from ingestion, provenance to document, chunk and span.

**Ontology loop (batch, for example nightly or every N documents)**

- **Cluster pending types** across documents (KGGen-style iterative clustering), require minimum support (for example 3 or more documents) before proposing anything.
- **Conceptualize** each cluster at several abstraction levels (AutoSchemaKG) to propose a parent class, then check placement with an LLM is-a judgement plus the hierarchy metrics in the next section.
- **Propose operations** with evidence: add class, add relation, merge, split, reparent, deprecate, add attribute. Each carries a justification, support count and confidence (Evo-DKD pattern).
- **Validate** against an OWL reasoner or SHACL for consistency, and run the competency-question suite; a proposal that breaks a passing question is never auto-applied.
- **Route.** In version 1 every schema op goes to the review queue, ranked by uncertainty times the number of instances affected, as the architecture doc specifies. Later, additive, high-support, high-confidence ops in open regions can auto-apply once the sampled auto-apply error rate is at most 5%. Destructive ops (merge, split, reparent, deprecate) and anything touching a locked region always go to review.
- **Migrate instances** after an applied op: deterministic for rename and merge, LLM re-classification for split, run as a background job over affected entities only.

**Human in the loop**

- Edits are typed operations in the same log as the agent's, with author and reason; the current ontology is a fold over the log, so it is replayable, diffable and auditable.
- Human-touched elements become locked: later runs treat them as hard constraints and cannot rename, merge or delete them.
- Rejected facts and corrected types are stored as negative and positive examples on the type definition, which steps 2 and 3 retrieve. This is how feedback changes future behaviour without fine-tuning.
- Humans can also add competency questions in natural language; these become regression tests (next section).

**Representation and service shape**

- Schema stored as typed records plus the op log in Postgres, as the architecture doc specifies, with LinkML as the interchange format (it compiles to OWL, SHACL, JSON Schema and Pydantic); instances in a property graph (Neo4j or FalkorDB via Graphiti) or Postgres tables if scale is modest. Guess: Postgres alone is enough for a first version.
- Workers in Python (extraction, clustering, ER, evaluation); the API, job orchestration and ontology service can be Go if you prefer. Every stage idempotent and keyed by (document version, ontology version) so re-runs are cheap and deterministic.
- Cost control: cheap model for step 2 sampling, stronger model for canonicalization ties, evolution proposals and verification of low-agreement items only.

## Formal evaluation criteria

Evaluate four things separately, each against a fixed gold set and with hard pass or fail gates: the ontology (TBox), the instances (ABox), entity resolution, and the human-in-the-loop contract. All targets below are proposed starting gates, not numbers from the literature; calibrate them once the gold set's inter-annotator agreement is known, since that agreement is the ceiling.

The project's dedicated [formal evaluation criteria doc](https://claude.ai/artifact/AfTpZnqvtcjXtPfkyFdvry) is the authority on metrics and gates; this section is the literature view of the same question, and its gates were aligned to that doc on 15 December 2026.

**Gold set and benchmarks**

- In-domain gold: 50 to 100 transcripts and 30 to 50 Confluence pages per domain, double-annotated with a reference ontology and facts; report inter-annotator F1 per layer. Split 60/20/20 into dev, test and a locked holdout that is scored only at release time.
- Public component benchmarks for regression: [OntoLearner](https://arxiv.org/pdf/2607.01977) / LLMs4OL tasks (term typing, taxonomy, non-taxonomic relations), [DialogRE](https://arxiv.org/html/2404.17802v1) for dialogue relations, WebNLG and REBEL as used by [EDC](https://arxiv.org/pdf/2404.03868), and MINE-1 from [KGGen](https://arxiv.org/html/2502.09956v2) for fact retention.

**Ontology (TBox)**

Graph similarity to the gold ontology uses OLLM's soft matching, so a class named "Client" can match gold "Customer". With NodeSim the cosine similarity of label-plus-definition embeddings and M the optimal one-to-one edge assignment (Hungarian algorithm):

```math
\mathrm{ContF1} = \frac{2PR}{P+R},\quad P = \frac{s}{|E'|},\quad R = \frac{s}{|E|},\quad s = \max_{M} \sum_{(e,e') \in M} \min\big(\mathrm{NodeSim}(u,u'),\, \mathrm{NodeSim}(v,v')\big)
```

| Metric | Definition | Proposed gate |
| --- | --- | --- |
| Continuous F1 | Above; E = gold is-a and relation edges, E' = generated. OLLM defines it on is-a edges with name embeddings only; relation edges and definitions are our extension | At least 0.6 |
| Graph F1 | OLLM: node embeddings smoothed by 2 graph-convolution layers, one-to-one node matching | At least 0.6 |
| Motif distance | Total variation distance between 3-node subgraph distributions | At most 0.15 |
| Taxonomic F1 | Dellschaft-Staab taxonomic F1: overlap of the common semantic cotopy (ancestors and descendants) of matched classes, so a class placed one level off is partly right | At least 0.6 |
| Redundancy | Mean cosine similarity of each relation or class to its nearest neighbour (EDC); lower is better | At most 0.75, and no pair above 0.9 unreviewed |
| Competency coverage | Share of competency questions answerable by a query over the ontology and graph, with the correct answer | At least 80%, and no regression on any previously passing question |
| Logical validity | OWL reasoner consistency and SHACL shape validation of the schema | Zero errors (hard gate) |
| Stability | Jaccard similarity of class sets across 3 runs with different seeds on the same corpus | At least 0.85 |

**Instances (ABox)**

| Metric | Definition | Proposed gate |
| --- | --- | --- |
| Triple F1, strict | Subject, relation and object each match gold exactly and in the right role, after entity alignment (WebNLG strict mode) | At least 0.65 in the gold-schema setting, or within 0.05 of inter-annotator F1 |
| Triple F1, partial | Partial string overlap with the gold element, role ignored (WebNLG partial mode) | Reported, not gated |
| Faithfulness | Share of committed facts entailed by their cited span, by human audit of 200 sampled facts | At least 95% |
| Polarity and modality accuracy | Negated or hypothetical statements labelled correctly | At least 90% |
| Fact retention | MINE-1 style: share of known facts per document recoverable from the graph | At least 70% |
| Schema conformance | Committed facts that violate SHACL domain, range or cardinality | Zero (hard gate) |

**Entity resolution**

B-cubed is the standard cluster metric because it penalises both over-merging and over-splitting per mention. With C(m) the predicted cluster and G(m) the gold cluster of mention m over N mentions:

```math
P_{B^3} = \frac{1}{N}\sum_{m} \frac{|C(m) \cap G(m)|}{|C(m)|},\qquad R_{B^3} = \frac{1}{N}\sum_{m} \frac{|C(m) \cap G(m)|}{|G(m)|}
```

Gates: B-cubed F1 of at least 0.9, and a false-merge rate under 1% for entity types marked high-stakes (customers, accounts), since a wrong merge corrupts every downstream fact.

**Human-in-the-loop contract**

| Metric | Definition | Proposed gate |
| --- | --- | --- |
| Edit durability | Share of human operations still in effect after a full re-run | 100% (hard gate, a property test in CI) |
| Feedback uptake | Error rate on a corrected error class, before and after the correction, on held-out documents | At least 50% relative reduction |
| Review precision | Share of queued items where the reviewer changed something | At least 50%, otherwise the queue wastes time |
| Auto-apply error rate | Share of auto-applied schema ops a reviewer would reverse, by sampled audit | At most 5% |
| Review load | Human minutes per 100 documents, tracked over time | Falling month over month |

**Operational**

Cost per document, p95 latency per document, and re-run cost after a schema change, all tracked per release. Every metric runs in CI on the frozen gold set, and a release fails if any hard gate fails or any gated metric drops by more than 2 points.

## Open questions and guesses

These answers change the design; each has the default this doc currently assumes.

- [ ] **Domain and seed ontology.** Is there an existing schema (CRM objects, a product catalogue, a support taxonomy) to seed from, or is it truly from scratch? Default assumed: partial seed from CRM objects, rest induced.
- [ ] **Transcript format.** Do transcripts come diarised with speaker roles (agent vs customer) and timestamps? Default assumed: yes, from the call platform.
- [ ] **Volume and latency.** Roughly how many calls and pages per day, and must facts appear within minutes or is nightly fine? Default assumed: thousands per day, nightly ontology loop, per-document extraction within minutes.
- [ ] **Model constraints.** Any restriction on hosted LLM APIs (data residency, PII in calls)? This decides whether step 2 can use a hosted model or needs a self-hosted one. Default assumed: hosted models allowed after PII redaction.
- [ ] **Graph store.** Preference between Neo4j, FalkorDB, or Postgres only? Default assumed: Postgres first, graph DB later.
- [ ] **Who reviews.** Are reviewers ontology-literate engineers or business users? This decides whether the review UI shows ops in OWL terms or plain language. Default assumed: business users, plain language.
- [ ] **Go vs Python split.** Is Python acceptable for the workers with Go for the API, or must it be single-language? Default assumed: split.
- [ ] **Gold set budget.** Can someone annotate about 100 documents twice? Without it, the gates in the evaluation section cannot be enforced.

Guesses made in this doc, in one place: dialogue precision will be below the published prose-benchmark numbers; GLiNER-family models help recall but not as the main extractor; Postgres suffices for version one; every numeric gate in the evaluation section.

## Sources

Pages opened for this survey, as of 15 December 2026.

- [EDC: Extract, Define, Canonicalize (EMNLP 2024)](https://arxiv.org/pdf/2404.03868) and [code](https://www.github.com/clear-nus/edc)
- [AutoSchemaKG (ACL 2026)](https://arxiv.org/pdf/2505.23628)
- [OLLM: End-to-End Ontology Learning with LLMs (NeurIPS 2024)](https://arxiv.org/pdf/2410.23584)
- [LLMs4OL 2025 challenge overview](https://www.tib-op.org/ojs/index.php/ocp/article/view/2913)
- [OntoLearner](https://arxiv.org/pdf/2607.01977)
- [Ontology Generation using LLMs (Ontogenia, CQbyCQ)](https://arxiv.org/abs/2503.05388)
- [LLM-empowered knowledge graph construction: a survey](https://arxiv.org/pdf/2510.20345)
- [KGGen (NeurIPS 2025)](https://arxiv.org/html/2502.09956v2) and [code](https://github.com/stair-lab/kg-gen)
- [KARMA (NeurIPS 2025)](https://arxiv.org/html/2502.06472v2)
- [iText2KG / ATOM code](https://github.com/AuvaLab/itext2kg)
- [Graphiti](https://github.com/getzep/graphiti)
- [GraphRAG auto prompt tuning](https://microsoft.github.io/graphrag/prompt_tuning/auto_prompt_tuning)
- [Neo4j GraphRAG Python KG builder](https://neo4j.com/docs/neo4j-graphrag-python/current/user_guide_kg_builder.html)
- [cognee ontologies](https://docs.cognee.ai/core-concepts/further-concepts/ontologies.md)
- [TrustGraph ontology RAG](https://docs.trustgraph.ai/guides/ontology-rag/)
- [Ontology learning approaches and RAG performance](https://arxiv.org/html/2511.05991v1)
- [GoLLIE (ICLR 2024)](https://arxiv.org/html/2310.03668v5)
- [SPIRES / OntoGPT](https://arxiv.org/html/2304.02711v2)
- [Dialogue relation extraction with LLMs](https://arxiv.org/html/2404.17802v1)
- [In-context clustering entity resolution](https://arxiv.org/html/2506.02509v1)
- [SCHEMA-MINER (LLMs4SchemaDiscovery)](https://arxiv.org/pdf/2504.00752)
- [Evo-DKD](https://arxiv.org/html/2507.21438v1)
- [OM4OV ontology versioning](https://arxiv.org/html/2409.20302v9)
- [APIE active prompting for IE](https://arxiv.org/html/2508.10036v1)
- [APE active few-shot selection for entity matching](https://arxiv.org/pdf/2408.04637)

Cited from search results only, not opened: [GLiREL (NAACL 2025)](https://arxiv.org/html/2501.03172), [OntoChat](https://arxiv.org/html/2408.15256v3), [NeOn-GPT](https://eprints.soton.ac.uk/511839/1/neon_gpt_2_final.pdf), [iText2KG paper](https://arxiv.org/pdf/2409.03284).
