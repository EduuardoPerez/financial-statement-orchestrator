# Financial statement orchestrator

This independent repository coordinates local runs of the
[processor](https://github.com/EduuardoPerez/financial-statement-processor)
and [Sheets synchronizer](https://github.com/EduuardoPerez/financial-statement-sheets-sync).
It owns explicit paths and configuration, step sequencing, durable checkpoints,
and safe resumption. The processor owns extraction and the human review journal;
the synchronizer owns matching, suggestions, previews, and Sheets writes.

The current [orchestrator boundary](https://github.com/EduuardoPerez/financial-statement-sheets-sync/blob/main/docs/ORCHESTRATOR_BOUNDARY_V1.md)
lists the APIs, versions, digests, failures, and required recovery state.
The [parent workspace](https://github.com/EduuardoPerez/financial-statement-reconciliation)
sets up all three checkouts. [Run and checkpoint v1](docs/RUN_V1.md) defines
the command contract and recovery states.

## Local run

Supply absolute paths. Keep the run directory, journal, configuration, OAuth
files, and all source data in private locations outside Git. Both components
must have their own installed `.venv`.

```sh
python -m financial_statement_orchestrator run \
  --declaration /private/source-declaration.json \
  --processor /path/to/financial-statement-processor \
  --synchronizer /path/to/financial-statement-sheets-sync \
  --run-dir /private/run-001 \
  --journal /private/review.sqlite3 \
  --sheet-config /private/controlled-copy.json
python -m financial_statement_orchestrator status /private/run-001/checkpoint.json
python -m financial_statement_orchestrator resume /private/run-001/checkpoint.json --review
python -m financial_statement_orchestrator resume /private/run-001/checkpoint.json --rebuild-preview
python -m financial_statement_orchestrator approve /private/run-001/checkpoint.json \
  --digest PREVIEW_DIGEST --key charge:SELECTED_KEY
python -m financial_statement_orchestrator resume /private/run-001/checkpoint.json
python -m financial_statement_orchestrator backup \
  --checkpoint /private/run-001/checkpoint.json \
  --output /private/backups/run-001
python -m financial_statement_orchestrator restore \
  --backup /private/backups/run-001 \
  --destination /private/recovered/run-001 \
  --processor /path/to/financial-statement-processor \
  --synchronizer /path/to/financial-statement-sheets-sync \
  --client-secrets /private/oauth-client.json \
  --token-path /private/oauth-token.json
```

`--review` opens the processor's interactive review. Inspect `preview.json`
and its selected proposals before approval. Update private review choices or
allocations, then use `--rebuild-preview` to read the copy again. Each rebuilt
preview needs its own approval. `approve` only saves the exact
digest and keys; `resume` performs the approved write. The destination
configuration must explicitly set `controlled_copy` to `true`.

`backup` captures the declaration and source files, a consistent SQLite review
journal, the package, run artifacts, checkpoint, and private configuration. Its
manifest lists relative paths, sizes, and SHA-256 digests. Both commands require
an empty destination. `restore` validates the backup, relocates local paths,
and returns the restored checkpoint without contacting Sheets. Supply OAuth
files again on the recovery machine. See [backup and restore](docs/BACKUP_V1.md)
before resuming an approved or uncertain write.

## Development

Use Python 3.15 and [uv](https://docs.astral.sh/uv/):

```sh
uv sync --locked --all-groups
uv run pytest
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src
uv run pre-commit run --all-files
```

Install the hook locally with `uv run pre-commit install`. CI runs the same
Python checks in a job named `checks`.

Store statements, snapshots, generated reports, review artifacts, credentials,
and run logs only in ignored private locations such as `.local-notes/`, `input/`,
and `output/`. Commit only synthetic fixtures. A real Sheets write requires a
fresh reviewed preview and separate explicit approval for its digest and
selected import keys.
