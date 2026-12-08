# Repository map

| Repository | Responsibility | Contract |
| --- | --- | --- |
| [Processor](https://github.com/EduuardoPerez/financial-statement-processor) | Statement extraction, versioned package, rules, and human review journal | Package and review contracts under `docs/` |
| [Sheets synchronizer](https://github.com/EduuardoPerez/financial-statement-sheets-sync) | Reconciliation, suggestions, historical/import previews, and approved writer | [Orchestrator boundary](https://github.com/EduuardoPerez/financial-statement-sheets-sync/blob/main/docs/ORCHESTRATOR_BOUNDARY_V1.md) |
| This repository | Local sequencing, paths, checkpoints, and safe resumption | Consume existing versioned outputs; no accounting rules |
| [Parent workspace](https://github.com/EduuardoPerez/financial-statement-reconciliation) | Development setup and editor tasks | Three independent checkouts |

Verify producer output with consumer checks and test recovery against the
writer's existing readback semantics. No complete-run recovery test exists yet.
