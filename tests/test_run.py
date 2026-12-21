import json
from pathlib import Path

import pytest

from financial_statement_orchestrator import run
from financial_statement_orchestrator.run import (
    RunError,
    advance,
    approve,
    load_checkpoint,
    start,
    status,
)


def test_approval_requires_exact_preview_and_unique_writable_keys(
    tmp_path: Path,
) -> None:
    checkpoint = tmp_path / "checkpoint.json"
    preview = {
        "preview_digest": "a" * 64,
        "proposals": [
            {"import_key": "charge:one", "action": "create"},
            {"import_key": "charge:two", "action": "pending"},
            {"import_key": "charge:payment", "action": "excluded"},
            {
                "import_key": "charge:three",
                "action": "create",
                "paired_import_key": "charge:four",
            },
            {
                "import_key": "charge:four",
                "action": "create",
                "paired_import_key": "charge:three",
            },
        ],
    }
    (tmp_path / "preview.json").write_text(json.dumps(preview))
    checkpoint.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "synthetic",
                "state": "awaiting_approval",
                "artifacts": {"preview": {"path": "preview.json"}},
                "write": {"state": "not_started"},
                "files": {},
                "steps": {},
                "error": None,
            }
        )
    )
    with pytest.raises(RunError, match="digest"):
        approve(checkpoint, "b" * 64, ["charge:one"])
    with pytest.raises(RunError, match="pending"):
        approve(checkpoint, "a" * 64, ["charge:two"])
    with pytest.raises(RunError, match="non-writable"):
        approve(checkpoint, "a" * 64, ["charge:payment"])
    with pytest.raises(RunError, match="duplicate"):
        approve(checkpoint, "a" * 64, ["charge:one", "charge:one"])
    with pytest.raises(RunError, match="together"):
        approve(checkpoint, "a" * 64, ["charge:three"])
    approve(checkpoint, "a" * 64, ["charge:one"])
    saved = load_checkpoint(checkpoint)
    assert saved["write"]["state"] == "approved"
    assert saved["write"]["approval"] == {
        "preview_digest": "a" * 64,
        "keys": ["charge:one"],
    }
    assert status(checkpoint)["next_step"] == "write"


def test_run_stops_for_incomplete_coverage_and_reports_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.csv"
    source.write_text("synthetic")
    declaration = tmp_path / "declaration.json"
    declaration.write_text(
        json.dumps({"schema_version": "1.0", "files": [{"path": "source.csv"}]})
    )

    def processor(state: dict, args: list[str], **kwargs: object) -> str:
        package = Path(args[-1])
        package.mkdir()
        (package / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "complete": False,
                    "movements": {"sha256": "1" * 64},
                    "expected_files": [
                        {
                            "file_id": "one",
                            "path": "source.csv",
                            "status": "partial",
                            "sha256": "2" * 64,
                            "errors": [{"message": "coverage gap"}],
                        }
                    ],
                }
            )
        )
        return ""

    monkeypatch.setattr(run, "_processor", processor)
    checkpoint = start(
        declaration, tmp_path, tmp_path, tmp_path / "run", tmp_path / "journal"
    )
    assert (checkpoint.parent.stat().st_mode & 0o077) == 0
    assert status(checkpoint)["files"]["one"]["state"] == "pending"
    assert status(checkpoint)["state"] == "awaiting_sources"
    advance(checkpoint)
    assert load_checkpoint(checkpoint)["steps"]["export"] == "complete"


def test_uncertain_write_retries_exact_payload_and_records_readback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.csv"
    source.write_text("synthetic")
    declaration = tmp_path / "declaration.json"
    declaration.write_text(
        json.dumps({"schema_version": "1.0", "files": [{"path": "source.csv"}]})
    )
    config = tmp_path / "copy.json"
    config.write_text("{}")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    preview = {
        "preview_digest": "a" * 64,
        "proposals": [{"import_key": "charge:one", "action": "link"}],
    }
    for name, value in {
        "preview": preview,
        "result": {},
        "rules": {},
        "snapshot": {},
        "relations": [],
        "free_rows": [],
        "choices": {},
        "registry": None,
    }.items():
        run.save_json(run_dir / f"{name}.json", value)
    (run_dir / "package").mkdir()
    checkpoint = run_dir / "checkpoint.json"
    run.save_json(
        checkpoint,
        {
            "schema_version": "1.0",
            "run_id": "synthetic",
            "state": "approved",
            "declaration": str(declaration),
            "declaration_sha256": run.file_digest(declaration),
            "sources": run._sources(declaration),
            "sheet_config": str(config),
            "sheet_config_sha256": run.file_digest(config),
            "synchronizer": str(tmp_path),
            "artifacts": {
                name: {
                    "path": f"{name}.json",
                    "sha256": run.file_digest(run_dir / f"{name}.json"),
                }
                for name in (
                    "preview",
                    "result",
                    "rules",
                    "snapshot",
                    "relations",
                    "free_rows",
                    "choices",
                    "registry",
                )
            },
            "write": {
                "state": "approved",
                "approval": {"preview_digest": "a" * 64, "keys": ["charge:one"]},
            },
            "steps": {},
            "files": {},
            "error": None,
        },
    )
    calls = []

    def sync(state: dict, action: str, payload: dict) -> dict:
        calls.append(payload)
        if len(calls) == 1:
            raise RunError("lost acknowledgement")
        return {"status": "already_applied", "rows": {"charge:one": [3]}}

    monkeypatch.setattr(run, "_sync", sync)
    with pytest.raises(RunError, match="lost acknowledgement"):
        advance(checkpoint)
    assert load_checkpoint(checkpoint)["write"]["state"] == "uncertain"
    advance(checkpoint)
    assert calls[0] == calls[1]
    assert status(checkpoint)["write"]["state"] == "already_applied"
    assert status(checkpoint)["state"] == "complete"


def test_review_decisions_survive_write_interruption_and_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.csv"
    source.write_text("synthetic")
    declaration = tmp_path / "declaration.json"
    declaration.write_text(
        json.dumps({"schema_version": "1.0", "files": [{"path": "source.csv"}]})
    )
    config = tmp_path / "copy.json"
    config.write_text(json.dumps({"controlled_copy": True}))
    journal = tmp_path / "review.sqlite3"
    chosen = [{"case_id": "case:one", "decision": "confirmed"}]
    remote_rows: set[str] = set()
    write_calls = 0

    def processor(state: dict, args: list[str], **kwargs: object) -> str:
        command = args[0]
        if command == "export":
            package = Path(args[-1])
            package.mkdir()
            (package / "manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "complete": True,
                        "movements": {"sha256": "1" * 64},
                        "expected_files": [
                            {
                                "file_id": "one",
                                "path": "source.csv",
                                "status": "complete",
                                "sha256": "2" * 64,
                                "errors": [],
                            }
                        ],
                    }
                )
            )
        elif command == "rules":
            return json.dumps({"version": "1.0"})
        elif command == "review-history":
            Path(args[args.index("--output") + 1]).write_text(
                json.dumps({"schema_version": "1.0", "cases": chosen})
            )
        elif command == "review":
            journal.write_text(json.dumps(chosen))
            Path(args[args.index("--decisions-output") + 1]).write_text(
                json.dumps(chosen)
            )
        else:
            pytest.fail(f"unexpected processor command: {command}")
        return ""

    def sync(state: dict, action: str, payload: dict) -> dict:
        nonlocal write_calls
        if action == "result":
            return {
                "links": [] if payload["decisions"] else [{"status": "pending_review"}],
                "decisions": payload["decisions"],
            }
        if action == "suggestions":
            return {"result_digest": "3" * 64, "history_digest": "4" * 64}
        if action == "preview":
            assert payload["result"]["decisions"] == chosen
            return {
                "preview": {
                    "preview_digest": "5" * 64,
                    "review_inputs_digest": "6" * 64,
                    "inputs_digest": "7" * 64,
                    "proposals": [{"import_key": "charge:one", "action": "create"}],
                },
                "snapshot": {},
                "relations": [],
                "free_rows": [3],
                "choices": {},
                "registry": None,
            }
        assert action == "apply"
        assert payload["result"]["decisions"] == chosen
        assert payload["approval"] == {
            "preview_digest": "5" * 64,
            "keys": ["charge:one"],
        }
        write_calls += 1
        if "charge:one" in remote_rows:
            return {"status": "already_applied", "rows": {"charge:one": [3]}}
        remote_rows.add("charge:one")
        raise RunError("acknowledgement lost after remote write")

    monkeypatch.setattr(run, "_processor", processor)
    monkeypatch.setattr(run, "_sync", sync)
    checkpoint = start(
        declaration, tmp_path, tmp_path, tmp_path / "run", journal, config
    )
    assert status(checkpoint)["state"] == "awaiting_review"
    advance(checkpoint, review=True)
    assert status(checkpoint)["state"] == "awaiting_approval"
    approve(checkpoint, "5" * 64, ["charge:one"])
    with pytest.raises(RunError, match="acknowledgement lost"):
        advance(checkpoint)
    assert status(checkpoint)["write"]["state"] == "uncertain"
    assert json.loads(journal.read_text()) == chosen

    advance(checkpoint)
    assert status(checkpoint)["state"] == "complete"
    assert status(checkpoint)["write"]["state"] == "already_applied"
    assert json.loads(journal.read_text()) == chosen
    assert json.loads((checkpoint.parent / "decisions.json").read_text()) == chosen
    assert write_calls == 2
    assert remote_rows == {"charge:one"}


def test_approved_write_rejects_changed_review_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.csv"
    source.write_text("synthetic")
    declaration = tmp_path / "declaration.json"
    declaration.write_text(
        json.dumps({"schema_version": "1.0", "files": [{"path": "source.csv"}]})
    )
    journal = tmp_path / "journal.sqlite3"
    journal.write_text("original")
    copy = tmp_path / "copy.json"
    copy.write_text("{}")
    folder = tmp_path / "run"
    folder.mkdir()
    checkpoint = folder / "checkpoint.json"
    run.save_json(
        checkpoint,
        {
            "schema_version": "1.0",
            "state": "approved",
            "run_id": "synthetic",
            "declaration": str(declaration),
            "declaration_sha256": run.file_digest(declaration),
            "sources": run._sources(declaration),
            "journal": str(journal),
            "journal_sha256": run.file_digest(journal),
            "sheet_config": str(copy),
            "sheet_config_sha256": run.file_digest(copy),
            "write": {"state": "approved"},
            "steps": {},
            "files": {},
            "artifacts": {},
            "error": None,
        },
    )
    journal.write_text("changed")
    monkeypatch.setattr(run, "_write", lambda *args: pytest.fail("writer called"))
    with pytest.raises(RunError, match="journal"):
        advance(checkpoint)


def test_failed_export_retries_in_fresh_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    declaration = tmp_path / "declaration.json"
    declaration.write_text(json.dumps({"schema_version": "1.0", "files": []}))
    calls: list[Path] = []

    def processor(state: dict, args: list[str], **kwargs: object) -> str:
        package = Path(args[-1])
        calls.append(package)
        package.mkdir()
        if len(calls) == 1:
            raise RunError("interrupted export")
        (package / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "complete": False,
                    "movements": {"sha256": "1" * 64},
                    "expected_files": [],
                }
            )
        )
        return ""

    monkeypatch.setattr(run, "_processor", processor)
    folder = tmp_path / "run"
    with pytest.raises(RunError, match="interrupted export"):
        start(declaration, tmp_path, tmp_path, folder, tmp_path / "journal")
    checkpoint = folder / "checkpoint.json"
    assert status(checkpoint)["steps"]["export"] == "running"
    advance(checkpoint)
    assert calls == [folder / "package", folder / "package-2"]
    assert status(checkpoint)["state"] == "awaiting_sources"


def test_changed_source_is_rejected_before_uncertain_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.csv"
    source.write_text("original")
    declaration = tmp_path / "declaration.json"
    declaration.write_text(
        json.dumps({"schema_version": "1.0", "files": [{"path": "source.csv"}]})
    )
    checkpoint = tmp_path / "checkpoint.json"
    run.save_json(
        checkpoint,
        {
            "schema_version": "1.0",
            "state": "uncertain",
            "run_id": "synthetic",
            "declaration": str(declaration),
            "declaration_sha256": run.file_digest(declaration),
            "sources": run._sources(declaration),
            "sheet_config": None,
            "sheet_config_sha256": None,
            "write": {"state": "uncertain"},
            "steps": {},
            "files": {},
            "artifacts": {},
            "error": None,
        },
    )
    source.write_text("changed")
    monkeypatch.setattr(run, "_write", lambda *args: pytest.fail("writer called"))
    with pytest.raises(RunError, match="source"):
        advance(checkpoint)


@pytest.mark.parametrize(
    ("changed", "message"),
    [("destination", "destination"), ("preview", "preview artifact")],
)
def test_approved_write_rejects_changed_destination_or_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str, message: str
) -> None:
    source = tmp_path / "source.csv"
    source.write_text("synthetic")
    declaration = tmp_path / "declaration.json"
    declaration.write_text(
        json.dumps({"schema_version": "1.0", "files": [{"path": "source.csv"}]})
    )
    config = tmp_path / "copy.json"
    config.write_text("{}")
    preview = tmp_path / "preview.json"
    run.save_json(preview, {"preview_digest": "a" * 64})
    checkpoint = tmp_path / "checkpoint.json"
    run.save_json(
        checkpoint,
        {
            "schema_version": "1.0",
            "state": "approved",
            "run_id": "synthetic",
            "declaration": str(declaration),
            "declaration_sha256": run.file_digest(declaration),
            "sources": run._sources(declaration),
            "sheet_config": str(config),
            "sheet_config_sha256": run.file_digest(config),
            "write": {"state": "approved", "approval": {"preview_digest": "a" * 64}},
            "steps": {},
            "files": {},
            "artifacts": {
                "preview": {
                    "path": "preview.json",
                    "sha256": run.file_digest(preview),
                }
            },
            "error": None,
        },
    )
    if changed == "destination":
        config.write_text('{"spreadsheet_id":"different"}')
    else:
        run.save_json(preview, {"preview_digest": "b" * 64})
    monkeypatch.setattr(run, "_sync", lambda *args: pytest.fail("writer called"))
    with pytest.raises(RunError, match=message):
        advance(checkpoint)


def test_complete_synthetic_run_waits_for_approval_and_does_not_repeat_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.csv"
    source.write_text("synthetic")
    declaration = tmp_path / "declaration.json"
    declaration.write_text(
        json.dumps({"schema_version": "1.0", "files": [{"path": "source.csv"}]})
    )
    config = tmp_path / "copy.json"
    choices = tmp_path / "choices.json"
    choices.write_text("{}")
    config.write_text(json.dumps({"choices_path": str(choices)}))
    calls: list[str] = []

    def processor(state: dict, args: list[str], **kwargs: object) -> str:
        calls.append(args[0])
        if args[0] == "export":
            package = Path(args[-1])
            package.mkdir()
            (package / "manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "complete": True,
                        "movements": {"sha256": "1" * 64},
                        "expected_files": [
                            {
                                "file_id": "one",
                                "path": "source.csv",
                                "status": "complete",
                                "sha256": "2" * 64,
                                "errors": [],
                            }
                        ],
                    }
                )
            )
        if args[0] == "rules":
            return '{"version":"1.0"}'
        return ""

    def sync(state: dict, action: str, payload: dict) -> dict:
        calls.append(action)
        if action == "result":
            return {"links": [], "rules_version": "1.0"}
        if action == "suggestions":
            return {
                "schema_version": "1.1",
                "suggestions": [],
                "result_digest": "3" * 64,
                "history_digest": "4" * 64,
            }
        if action == "preview":
            preview_digest = "a" * 64 if choices.read_text() == "{}" else "d" * 64
            return {
                "preview": {
                    "preview_digest": preview_digest,
                    "review_inputs_digest": "b" * 64,
                    "inputs_digest": "c" * 64,
                    "proposals": [{"import_key": "charge:one", "action": "link"}],
                },
                "snapshot": {},
                "relations": [],
                "free_rows": [],
                "choices": {},
                "registry": None,
            }
        return {"status": "applied", "rows": {"charge:one": [3]}}

    monkeypatch.setattr(run, "_processor", processor)
    monkeypatch.setattr(run, "_sync", sync)
    checkpoint = start(
        declaration, tmp_path, tmp_path, tmp_path / "run", tmp_path / "journal", config
    )
    assert status(checkpoint)["state"] == "awaiting_approval"
    assert calls == ["export", "rules", "result", "suggestions", "preview"]
    choices.write_text('{"charge:one":{"category":"Synthetic"}}')
    advance(checkpoint, rebuild_preview=True)
    assert status(checkpoint)["state"] == "awaiting_approval"
    with pytest.raises(RunError, match="digest"):
        approve(checkpoint, "a" * 64, ["charge:one"])
    approve(checkpoint, "d" * 64, ["charge:one"])
    advance(checkpoint)
    assert status(checkpoint)["state"] == "complete"
    assert calls == [
        "export",
        "rules",
        "result",
        "suggestions",
        "preview",
        "suggestions",
        "preview",
        "apply",
    ]


def test_review_cannot_change_result_after_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.csv"
    source.write_text("synthetic")
    declaration = tmp_path / "declaration.json"
    declaration.write_text(
        json.dumps({"schema_version": "1.0", "files": [{"path": "source.csv"}]})
    )
    checkpoint = tmp_path / "checkpoint.json"
    run.save_json(
        checkpoint,
        {
            "schema_version": "1.0",
            "state": "awaiting_approval",
            "run_id": "synthetic",
            "declaration": str(declaration),
            "declaration_sha256": run.file_digest(declaration),
            "sources": run._sources(declaration),
            "sheet_config": None,
            "sheet_config_sha256": None,
            "write": {"state": "not_started"},
            "steps": {"preview": "complete"},
            "files": {},
            "artifacts": {},
            "error": None,
        },
    )
    monkeypatch.setattr(run, "_processor", lambda *args: pytest.fail("review called"))
    with pytest.raises(RunError, match="preview"):
        advance(checkpoint, review=True)
