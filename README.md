# Financial statement orchestrator

This independent repository will coordinate local runs of the
[processor](https://github.com/EduuardoPerez/financial-statement-processor)
and [Sheets synchronizer](https://github.com/EduuardoPerez/financial-statement-sheets-sync).
It owns explicit paths and configuration, step sequencing, durable checkpoints,
and safe resumption. The processor owns extraction and the human review journal;
the synchronizer owns matching, suggestions, previews, and Sheets writes. This
initial scaffold has no runnable orchestration or external write command.

The current [orchestrator boundary](https://github.com/EduuardoPerez/financial-statement-sheets-sync/blob/main/docs/ORCHESTRATOR_BOUNDARY_V1.md)
lists the APIs, versions, digests, failures, and required recovery state.
[Implementation](https://github.com/EduuardoPerez/financial-statement-processor/issues/21)
and [full-run recovery tests](https://github.com/EduuardoPerez/financial-statement-processor/issues/22)
are later work. The [parent workspace](https://github.com/EduuardoPerez/financial-statement-reconciliation)
sets up all three checkouts.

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
