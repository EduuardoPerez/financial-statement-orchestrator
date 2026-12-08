# Repository guidelines

Write all public project content in English. Use synthetic examples only.
Never commit statements, real financial values or identifiers, private sheet
links, credentials, generated reports, or local run artifacts.

This repository owns local sequencing, configuration paths, checkpoints, and
resumption. Keep extraction and review history in the processor; keep matching,
preview, and Sheets writing rules in the synchronizer. Read
[the context](docs/CONTEXT.md) and the synchronizer's versioned boundary before
changing a cross-repository contract. Never replay an uncertain Sheets write
without the existing writer's remote readback, and never transfer approval to
a rebuilt preview.

Use Python 3.15, uv, `src/`, pytest, Ruff, mypy, and pre-commit. Run
`uv sync --locked --all-groups`, `uv run pytest`, `uv run ruff check src tests`,
`uv run ruff format --check src tests`, and `uv run mypy src` from this root.
Check Git status before work and preserve local changes. Do not commit, push,
or open pull requests unless requested.
