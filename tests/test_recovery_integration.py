"""Full-run recovery against the existing writer and a synthetic Sheets gateway.

These integration cases require the sibling synchronizer checkout in the parent
workspace. Standalone orchestrator checks skip them.
"""

import json
import sqlite3
import sys
from copy import deepcopy
from pathlib import Path

import pytest

from financial_statement_orchestrator import run
from financial_statement_orchestrator.__main__ import main
from financial_statement_orchestrator.backup import backup, restore

SYNC = Path(__file__).resolve().parents[2] / "financial-statement-sheets-sync"
if not (SYNC / "src/financial_statement_sheets_sync").is_dir():
    pytest.skip("sibling synchronizer checkout unavailable", allow_module_level=True)
sys.path.insert(0, str(SYNC / "src"))
sys.path.insert(0, str(SYNC / "tests"))

from financial_statement_sheets_sync import build_import_preview  # noqa: E402
from financial_statement_sheets_sync.writer import apply_import_preview  # noqa: E402
from test_historical import result, row, snapshot  # noqa: E402
from test_result import RULES, pair  # noqa: E402
from test_writer import FakeSheet  # noqa: E402

KEY = "charge:observation:bank"
DECISIONS = [{"case_id": "synthetic-case", "decision": "confirmed"}]


class InterruptedSheet(FakeSheet):
    interrupt: str | None = None

    def batch_update(self, requests):
        if self.interrupt == "before":
            self.interrupt = None
            raise OSError("interrupted before batch")
        super().batch_update(requests)
        if self.interrupt == "after":
            self.interrupt = None
            raise OSError("acknowledgement lost after batch")


@pytest.fixture
def case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    source = pair()
    reviewed = result(source)
    reviewed["links"][0]["review_context"]["budget_date"] = "2026-01-12"
    sheet = InterruptedSheet(snapshot())
    choices = {
        "observation:bank": {
            "category": "Groceries",
            "instrument": "Card",
            "cutoff": "January",
        }
    }
    journal = tmp_path / "review.json"
    export_count = 0

    def processor(state, args, **kwargs):
        nonlocal export_count
        if args[0] == "export":
            export_count += 1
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
                                "file_id": "synthetic-file",
                                "path": "source.csv",
                                "status": "complete",
                                "sha256": "2" * 64,
                                "errors": [],
                            }
                        ],
                    }
                )
            )
        elif args[0] == "rules":
            return json.dumps(RULES)
        elif args[0] == "review":
            journal.write_text(json.dumps(DECISIONS))
            Path(args[args.index("--decisions-output") + 1]).write_text(
                json.dumps(DECISIONS)
            )
        elif args[0] == "review-history":
            Path(args[args.index("--output") + 1]).write_text(
                json.dumps({"schema_version": "1.0", "cases": DECISIONS})
            )
        return ""

    def sync(state, action, payload):
        if action == "result":
            current = deepcopy(reviewed)
            if not payload["decisions"]:
                current["links"][0]["status"] = "pending_review"
            return current
        if action == "suggestions":
            return {
                "schema_version": "1.1",
                "suggestions": [],
                "result_digest": "3" * 64,
                "history_digest": "4" * 64,
            }
        if action == "preview":
            current, relations, free_rows = sheet.read()
            preview = build_import_preview(
                source,
                payload["result"],
                current,
                rules_document=RULES,
                choices=choices,
                control_relations=relations,
                free_rows=free_rows,
            )
            return {
                "preview": preview,
                "snapshot": current,
                "relations": relations,
                "free_rows": free_rows,
                "choices": deepcopy(choices),
                "registry": None,
            }
        assert action == "apply"
        approval = payload["approval"]
        return apply_import_preview(
            sheet,
            payload["preview"],
            source,
            payload["result"],
            rules_document=payload["rules"],
            choices=payload["choices"],
            approved_digest=approval["preview_digest"],
            approved_keys=approval["keys"],
        )

    monkeypatch.setattr(run, "_processor", processor)
    monkeypatch.setattr(run, "_sync", sync)
    (tmp_path / "source.csv").write_text("synthetic")
    declaration = tmp_path / "declaration.json"
    declaration.write_text(
        json.dumps({"schema_version": "1.0", "files": [{"path": "source.csv"}]})
    )
    config = tmp_path / "copy.json"
    config.write_text(json.dumps({"controlled_copy": True}))
    checkpoint = run.start(
        declaration, tmp_path, SYNC, tmp_path / "run", journal, config
    )
    assert run.status(checkpoint)["state"] == "awaiting_review"
    run.advance(checkpoint, review=True)
    assert run.status(checkpoint)["state"] == "awaiting_approval"
    return checkpoint, journal, sheet, choices, lambda: export_count


def approve_case(checkpoint: Path) -> str:
    preview = json.loads((checkpoint.parent / "preview.json").read_text())
    digest = preview["preview_digest"]
    run.approve(checkpoint, digest, [KEY])
    return digest


def prepare_backup_state(checkpoint, journal):
    journal.unlink()
    with sqlite3.connect(journal) as connection:
        connection.execute("CREATE TABLE decisions (case_id TEXT, decision TEXT)")
        connection.execute(
            "INSERT INTO decisions VALUES (?, ?)", ("synthetic-case", "confirmed")
        )
    state = run.load_checkpoint(checkpoint)
    state["journal_sha256"] = run.file_digest(journal)
    run._save(checkpoint, state)
    package = checkpoint.parent / "package"
    movements = package / "movements.jsonl"
    movements.write_bytes(b"")
    manifest = json.loads((package / "manifest.json").read_text())
    manifest["movements"] = {
        "path": "movements.jsonl",
        "sha256": run.file_digest(movements),
        "record_count": 0,
    }
    (package / "manifest.json").write_text(json.dumps(manifest))
    state = run.load_checkpoint(checkpoint)
    state["package"] = {
        "schema_version": "1.0",
        "manifest_digest": run.digest(manifest),
        "movements_digest": run.file_digest(movements),
    }
    config = Path(state["sheet_config"])
    preview = json.loads((checkpoint.parent / "preview.json").read_text())
    config.write_text(
        json.dumps({"controlled_copy": True, "spreadsheet_id": preview["sheet_id"]})
    )
    state["sheet_config_sha256"] = run.file_digest(config)
    run._save(checkpoint, state)


@pytest.mark.parametrize("remote_damage", [None, "partial", "conflict"])
def test_restored_uncertain_write_uses_remote_readback(case, tmp_path, remote_damage):
    checkpoint, journal, sheet, _, export_count = case
    approved_digest = approve_case(checkpoint)
    sheet.interrupt = "after"
    with pytest.raises(OSError, match="acknowledgement"):
        run.advance(checkpoint)
    prepare_backup_state(checkpoint, journal)
    archive = tmp_path / "archive"
    backup(checkpoint, archive)
    restored = restore(
        archive,
        tmp_path / "restored",
        tmp_path,
        SYNC,
        tmp_path / "oauth.json",
        tmp_path / "token.json",
    )
    recovered = run.load_checkpoint(restored)
    assert recovered["write"]["approval"] == {
        "preview_digest": approved_digest,
        "keys": [KEY],
    }
    assert json.loads((restored.parent / "decisions.json").read_text()) == DECISIONS
    with sqlite3.connect(recovered["journal"]) as connection:
        assert connection.execute("SELECT * FROM decisions").fetchall() == [
            ("synthetic-case", "confirmed")
        ]
    if remote_damage == "partial":
        sheet.destination["rows"].clear()
    elif remote_damage == "conflict":
        sheet.relations[0]["allocation"] = "-99"
    if remote_damage:
        with pytest.raises(ValueError, match="uncertain|conflict"):
            run.advance(restored)
        assert run.status(restored)["write"]["state"] == "uncertain"
    else:
        run.advance(restored)
        assert run.status(restored)["write"]["state"] == "already_applied"
    assert len(sheet.batches) == 1
    if not remote_damage:
        assert sheet.relations == [
            {"import_key": KEY, "row": 487, "allocation": "-100"}
        ]
    assert export_count() == 1


@pytest.mark.parametrize(
    "damage", ["artifact", "journal", "manifest", "missing_reference", "sheet"]
)
def test_backup_or_restore_rejects_inconsistent_state(case, tmp_path, damage):
    checkpoint, journal, _, _, _ = case
    approve_case(checkpoint)
    prepare_backup_state(checkpoint, journal)
    if damage == "journal":
        journal.write_text("changed")
    elif damage == "artifact":
        (checkpoint.parent / "preview.json").write_text("{}")
    elif damage == "manifest":
        state = run.load_checkpoint(checkpoint)
        state["package"]["manifest_digest"] = "0" * 64
        run.save_json(checkpoint, state)
    elif damage == "missing_reference":
        Path(run.load_checkpoint(checkpoint)["declaration"]).unlink()
    else:
        state = run.load_checkpoint(checkpoint)
        config = Path(state["sheet_config"])
        config.write_text(
            json.dumps({"controlled_copy": True, "spreadsheet_id": "different"})
        )
        state["sheet_config_sha256"] = run.file_digest(config)
        run.save_json(checkpoint, state)
    with pytest.raises((run.RunError, OSError, ValueError)):
        backup(checkpoint, tmp_path / "archive")


def test_backup_rejects_occupied_output(case, tmp_path):
    checkpoint, _, _, _, _ = case
    output = tmp_path / "archive"
    output.mkdir()
    (output / "keep.txt").write_text("keep")
    with pytest.raises(run.RunError, match="empty"):
        backup(checkpoint, output)
    assert (output / "keep.txt").read_text() == "keep"


@pytest.mark.parametrize("damage", ["preview", "journal", "missing"])
def test_restore_rejects_changed_or_missing_backup_file(case, tmp_path, damage):
    checkpoint, journal, _, _, _ = case
    approve_case(checkpoint)
    prepare_backup_state(checkpoint, journal)
    archive = tmp_path / "archive"
    backup(checkpoint, archive)
    target = (
        archive
        / {
            "preview": "run/preview.json",
            "journal": "inputs/journal.sqlite3",
            "missing": "run/result.json",
        }[damage]
    )
    if damage == "missing":
        target.unlink()
    else:
        target.write_bytes(b"changed")
    with pytest.raises(run.RunError, match="backup"):
        restore(
            archive,
            tmp_path / "restored",
            tmp_path,
            SYNC,
            tmp_path / "oauth.json",
            tmp_path / "token.json",
        )
    assert not (tmp_path / "restored").exists()


def test_restore_rejects_occupied_destination(case, tmp_path):
    checkpoint, journal, _, _, _ = case
    approve_case(checkpoint)
    prepare_backup_state(checkpoint, journal)
    archive = tmp_path / "archive"
    backup(checkpoint, archive)
    destination = tmp_path / "restored"
    destination.mkdir()
    (destination / "keep.txt").write_text("keep")
    with pytest.raises(run.RunError, match="empty"):
        restore(
            archive,
            destination,
            tmp_path,
            SYNC,
            tmp_path / "oauth.json",
            tmp_path / "token.json",
        )
    assert (destination / "keep.txt").read_text() == "keep"


def test_backup_and_restore_commands_prepare_local_checkpoint(
    case, tmp_path, monkeypatch, capsys
):
    checkpoint, journal, _, _, _ = case
    approve_case(checkpoint)
    prepare_backup_state(checkpoint, journal)
    archive = tmp_path / "archive"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "orchestrator",
            "backup",
            "--checkpoint",
            str(checkpoint),
            "--output",
            str(archive),
        ],
    )
    assert main() == 0
    assert json.loads(capsys.readouterr().out)["manifest"] == str(
        archive / "manifest.json"
    )
    destination = tmp_path / "restored"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "orchestrator",
            "restore",
            "--backup",
            str(archive),
            "--destination",
            str(destination),
            "--processor",
            str(tmp_path),
            "--synchronizer",
            str(SYNC),
            "--client-secrets",
            str(tmp_path / "oauth.json"),
            "--token-path",
            str(tmp_path / "token.json"),
        ],
    )
    assert main() == 0
    assert json.loads(capsys.readouterr().out)["state"] == "approved"
    assert run.load_checkpoint(destination / "run/checkpoint.json")["write"]["approval"]


def test_backup_and_restore_reject_nested_destinations(case, tmp_path):
    checkpoint, journal, _, _, _ = case
    approve_case(checkpoint)
    prepare_backup_state(checkpoint, journal)
    with pytest.raises(run.RunError, match="inside"):
        backup(checkpoint, checkpoint.parent / "archive")
    archive = tmp_path / "archive"
    backup(checkpoint, archive)
    with pytest.raises(run.RunError, match="inside"):
        restore(
            archive,
            archive / "restored",
            tmp_path,
            SYNC,
            tmp_path / "oauth.json",
            tmp_path / "token.json",
        )


def test_backup_rejects_corrupt_journal_with_current_digest(case, tmp_path):
    checkpoint, journal, _, _, _ = case
    approve_case(checkpoint)
    prepare_backup_state(checkpoint, journal)
    journal.write_bytes(b"not a SQLite database")
    state = run.load_checkpoint(checkpoint)
    state["journal_sha256"] = run.file_digest(journal)
    run._save(checkpoint, state)
    with pytest.raises(run.RunError, match="journal"):
        backup(checkpoint, tmp_path / "archive")


@pytest.mark.parametrize("boundary", ["before", "after"])
def test_interrupted_write_resumes_with_exact_remote_readback(case, boundary):
    checkpoint, journal, sheet, _, export_count = case
    approved_digest = approve_case(checkpoint)
    sheet.interrupt = boundary
    with pytest.raises(OSError, match="interrupted|acknowledgement"):
        run.advance(checkpoint)
    stopped = run.status(checkpoint)
    assert stopped["state"] == "uncertain"
    assert stopped["write"]["approval"] == {
        "preview_digest": approved_digest,
        "keys": [KEY],
    }
    assert stopped["steps"].get("write") != "complete"
    assert json.loads(journal.read_text()) == DECISIONS
    assert len(sheet.batches) == (0 if boundary == "before" else 1)
    assert len(sheet.relations) == (0 if boundary == "before" else 1)
    assert len(sheet.destination["rows"]) == (0 if boundary == "before" else 1)

    run.advance(checkpoint)
    finished = run.status(checkpoint)
    assert finished["state"] == "complete"
    assert finished["write"]["state"] == (
        "applied" if boundary == "before" else "already_applied"
    )
    assert len(sheet.batches) == 1
    assert sheet.relations == [{"import_key": KEY, "row": 487, "allocation": "-100"}]
    assert sheet.destination["rows"][0]["row"] == 487
    assert json.loads(journal.read_text()) == DECISIONS
    assert export_count() == 1


@pytest.mark.parametrize(
    "damage",
    ["missing_cell", "orphan_relation", "conflict", "text_date", "text_amount"],
)
def test_partial_or_conflicting_remote_effect_stays_uncertain(case, damage):
    checkpoint, journal, sheet, _, _ = case
    approve_case(checkpoint)
    sheet.interrupt = "after"
    with pytest.raises(OSError):
        run.advance(checkpoint)
    if damage == "missing_cell":
        sheet.destination["rows"][0]["cells"]["H"]["effective"] = "Changed"
    elif damage == "orphan_relation":
        sheet.destination["rows"].clear()
        sheet.free_rows.append(487)
    else:
        if damage == "conflict":
            sheet.relations[0]["allocation"] = "-99"
        else:
            column = "A" if damage == "text_date" else "D"
            sheet.destination["rows"][0]["cells"][column]["value_type"] = "stringValue"
    with pytest.raises(ValueError, match="uncertain|conflict"):
        run.advance(checkpoint)
    assert run.status(checkpoint)["state"] == "uncertain"
    assert len(sheet.batches) == 1
    assert len(sheet.relations) == 1
    assert json.loads(journal.read_text()) == DECISIONS


def test_stale_preview_requires_rebuild_and_fresh_approval(case):
    checkpoint, journal, sheet, _, _ = case
    old_digest = approve_case(checkpoint)
    sheet.free_rows.remove(487)
    with pytest.raises(ValueError, match="stale|free row"):
        run.advance(checkpoint)
    assert run.status(checkpoint)["state"] == "uncertain"
    assert sheet.batches == []
    with pytest.raises(run.RunError, match="cannot be rebuilt"):
        run.advance(checkpoint, rebuild_preview=True)
    assert json.loads(journal.read_text()) == DECISIONS

    fresh = checkpoint.parent.parent / "fresh-run"
    new_checkpoint = run.start(
        Path(run.load_checkpoint(checkpoint)["declaration"]),
        checkpoint.parent.parent,
        SYNC,
        fresh,
        journal,
        Path(run.load_checkpoint(checkpoint)["sheet_config"]),
    )
    assert run.status(new_checkpoint)["state"] == "awaiting_review"
    run.advance(new_checkpoint, review=True)
    new_preview = json.loads((fresh / "preview.json").read_text())
    assert new_preview["preview_digest"] != old_digest
    with pytest.raises(run.RunError, match="digest"):
        run.approve(new_checkpoint, old_digest, [KEY])
    assert run.status(new_checkpoint)["write"]["state"] == "not_started"
    assert json.loads(journal.read_text()) == DECISIONS


def test_rebuilt_preview_does_not_inherit_old_digest_or_approval(case):
    checkpoint, journal, sheet, _, export_count = case
    old_digest = json.loads((checkpoint.parent / "preview.json").read_text())[
        "preview_digest"
    ]
    sheet.free_rows.remove(487)
    run.advance(checkpoint, rebuild_preview=True)
    fresh = json.loads((checkpoint.parent / "preview.json").read_text())
    assert fresh["preview_digest"] != old_digest
    assert fresh["proposals"][0]["target_row"] == 488
    assert run.status(checkpoint)["write"]["state"] == "not_started"
    with pytest.raises(run.RunError, match="digest"):
        run.approve(checkpoint, old_digest, [KEY])
    assert sheet.batches == []
    run.approve(checkpoint, fresh["preview_digest"], [KEY])
    run.advance(checkpoint)
    assert run.status(checkpoint)["state"] == "complete"
    assert sheet.relations == [{"import_key": KEY, "row": 488, "allocation": "-100"}]
    assert len(sheet.batches) == 1
    assert json.loads(journal.read_text()) == DECISIONS
    assert export_count() == 1


def test_destination_cell_change_after_approval_blocks_batch(case):
    checkpoint, journal, sheet, _, _ = case
    approve_case(checkpoint)
    sheet.destination["rows"].append(row())
    with pytest.raises(ValueError, match="stale|snapshot|changed"):
        run.advance(checkpoint)
    assert run.status(checkpoint)["state"] == "uncertain"
    assert sheet.batches == []
    assert sheet.relations == []
    assert json.loads(journal.read_text()) == DECISIONS


def test_verified_write_outcome_remains_terminal_after_source_drift(case):
    checkpoint, _, sheet, _, _ = case
    approve_case(checkpoint)
    run.advance(checkpoint)
    assert run.status(checkpoint)["state"] == "complete"
    Path(run.load_checkpoint(checkpoint)["declaration"]).write_text("{}")
    with pytest.raises(run.RunError, match="changed"):
        run.advance(checkpoint)
    final = run.status(checkpoint)
    assert final["state"] == "complete"
    assert final["write"]["state"] == "applied"
    assert len(sheet.batches) == 1
