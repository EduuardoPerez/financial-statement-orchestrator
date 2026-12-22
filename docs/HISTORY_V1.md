# Local run history and migration v1

This implements ORCH-07 under the parent persistence ownership contract. The orchestrator owns run transitions, approval intent, outcomes, artifact references and recovery. The processor journal, original source files and optional mail cache remain under their respective owners. All real history and inventory reports are private.

## Live run history

The existing `run`, `resume`, `approve`, `status`, `backup` and `restore` CLI and checkpoint v1 remain supported. A run records committed state transitions in owner-only `.run-history.sqlite3` in its private run directory (`PRAGMA user_version=1`). The `history_store` checkpoint field identifies the store. A legacy JSON checkpoint without the field is supported. On its next committed transition the existing projection is captured before the new transition. This does not infer missing historical intermediate states. New runs claim the run directory under the run lock, so concurrent starts for the same directory cannot create two runs.

The SQLite transaction stores a canonical state document and references to exact artifact bytes. `events` identifies the owning run and preserves ordered transitions, `blobs` stores byte content once per SHA-256, and `refs` records role, path, expected/actual digests and issues per transition. Repeated identical current transitions do not duplicate history; later distinct transitions, including ones with similar states, retain their ordering. The approved digest and selected keys cannot be replaced by a later transition. Verification IDs/rows remain in the writer result artifact, and the run's committed write state and error remain explicit. Unavailable references remain visible. Original source data and journals are pinned by digest and path, not ingested into the run history as a second writable authority.

After committing SQLite, the orchestrator atomically publishes the compatible `checkpoint.json` projection. An interrupted publication can leave a previously committed JSON generation or no JSON file; status reads the newest committed state, and a subsequent locked resume/backup repairs the projection. An unrelated edited JSON projection or a missing committed history store is rejected. Committed history cannot be rolled back by replacing the JSON pointer. Referenced runtime artifacts retain their existing integrity checks. A file overwritten or changed before a transition commits is not silently accepted as the prior artifact; investigate or restore the verified evidence in isolation.

The synchronizer writer still sets the actual remote result through readback, with uncertain state committed before invoking it. A SQLite history record is not permission to write or proof of a remote effect. Approved/uncertain resume uses the original exact preview and keys, and partial or conflicting remote effects stay uncertain. An already-applied write keeps its terminal outcome; no new approval inherits its digest. The existing backup includes the history database using SQLite backup and verification while holding the run lock; restore preserves old transitions and records path rebinding without altering the approved preview. Existing legacy backups without a history database can also be restored. Neither command performs a remote write.

Inspect a live store or historical archive with:

```sh
financial-statement-orchestrator history-status PATH/TO/HISTORY.sqlite3
```

The v1 JSON projection contains all event references and verification summaries, latest event per entity, latest state counts, historical counts, next actions, recorded write outcome and evidence type. It checks SQLite integrity, foreign-key references, blob sizes and SHA-256, and stored document/reference equality. Use this as input to REC-09, ORCH-02 and ORCH-06; never use a generated summary as a remote authority.

## Historical inventory and isolated archive

Create a private, UTF-8 declaration relative to its owning private evidence directory. Include the intended checkpoint and assisted batch paths explicitly; preserve older backup copies in their existing retention location. No recursive automatic promotion of backups or unrelated files occurs. Example (synthetic paths):

```json
{"schema_version":"1.0","entries":[
  {"kind":"checkpoint","path":"run-1/checkpoint.json"},
  {"kind":"assisted","path":"assisted-1/lot.json","artifacts":[
    {"role":"snapshot_after","path":"assisted-1/snapshot-after.json"},
    {"role":"relations_after","path":"assisted-1/relations-after.json"}
  ]}
]}
```

Optional `sha256` fields on each declared primary and artifact pin the inventory input; a missing or changed pinned item aborts migration. A checkpoint's own artifact and package digests are checked against its local files. A relocated package may be located in the checkpoint's relative directory only if its pinned digests establish identity. Source declaration, configured sources, external review inputs and journal/configuration references are compared read-only to pinned hashes, without archiving original bytes or credentials. The archived approval must match its preview and paired writable keys, and a recorded terminal outcome must have a matching writer result. Historical mismatches and unavailable references are recorded as unresolved, retaining both the original recorded state and evidence of the discrepancy. Do not interpret absent evidence as no activity.

Assisted artifacts preserve raw intent and any available before/after snapshots, allocations, readbacks, verification records and other explicitly declared evidence. A historical `recorded_outcome: "verified_readback"` requires both `recovery_attestation` and `recovery_readback` references with verified declared SHA-256 values, and is recorded as a historically observed effect. It remains an assisted record with unknown program approval and no proof of current destination freshness. An arbitrary lot's preview digest or selected keys do not constitute durable approved intent. Ambiguous records stay unresolved. Actual current effects must still be read from the authorized destination before dependent writes.

```sh
financial-statement-orchestrator inventory-history DECLARATION.json
financial-statement-orchestrator migrate-history DECLARATION.json --database PRIVATE_HISTORY.sqlite3
financial-statement-orchestrator history-status PRIVATE_HISTORY.sqlite3
financial-statement-orchestrator restore-history PRIVATE_HISTORY.sqlite3 ISOLATED_COPY.sqlite3
```

The dry-run inventories references and exact pre-migration counts, identity-set/multiplicity digests and Decimal totals per currency when a supported package, snapshot or allocation structure is available. Allocation currency comes from the corresponding snapshot row; unknown currency is separate. Unsupported or incomplete summaries remain absent, not zero. The migration inserts an immutable inventory entry and its referenced bytes in one SQLite transaction, with exact archive identity and content deduplication. Repeating the same input inserts zero events; changed evidence creates a distinct archived event. Interrupted insertion rolls the transaction back; retry reuses the initialized versioned store. Migration rejects a live history database as a destination. A live run cannot adopt an archive as its execution history. `restore-history` uses SQLite backup into a new isolated file, verifies an identical projection, and never replaces an existing destination. Keep the original declaration, source evidence and prior store for rollback; archive restoration does not rewrite a checkpoint or transmit a financial reversal.

For an independent migration check compare dry-run `entries[*]` by `entity_id` with post-migration and restored projections: count, stable identity, exact references, recorded state/approval, external checks, identity digest and signed totals. No new source identities or financial allocations are created. Run the existing recovery and new synthetic history tests from the orchestrator root with the current sync sibling present. Tests exercise actual writer readback via a fake gateway, interrupted migration, corrupted input/blob, identical replay, exact decimal precision, concurrent starts and interrupted checkpoint publication. Historical archived data and prior assisted work do not establish end-to-end autonomous reconciliation.
