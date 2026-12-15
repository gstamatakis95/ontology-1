# Design docs

Markdown snapshots of the three design docs, exported after the correctness review of 15 December 2026. The live, editable versions are linked in each row.

| Doc | Snapshot | Live doc |
| --- | --- | --- |
| Survey and algorithm design | [01-survey-and-algorithm-design.md](01-survey-and-algorithm-design.md) | [link](https://claude.ai/artifact/Sp3aVWZMKSLCFPeVzVeB3A) |
| Formal evaluation criteria (authority on metrics and gates) | [02-evaluation-criteria.md](02-evaluation-criteria.md) | [link](https://claude.ai/artifact/AfTpZnqvtcjXtPfkyFdvry) |
| Architecture | [03-architecture.md](03-architecture.md) | [link](https://claude.ai/artifact/8Yamxr1exRUpgG9oYx8wAi) |
| Review notes: what was checked and changed | [review-2026-12-15.md](review-2026-12-15.md) | |

```mermaid
flowchart LR
  S["01 Survey<br/>literature, candidate algorithm"] -- "algorithm choices" --> A["03 Architecture<br/>service, storage, review workflow"]
  E["02 Evaluation criteria<br/>metric definitions, release gates"] -- "single source of gates" --> S
  E -- "single source of gates" --> A
  A -- "v1 decisions: review every schema op,<br/>Postgres as store" --> S
```

Diagrams in the snapshots are Mermaid redrawings of the diagrams in the live docs.
