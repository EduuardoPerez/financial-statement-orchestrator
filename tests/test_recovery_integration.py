"""Full-run recovery against the existing writer and a synthetic Sheets gateway.

These integration cases require the sibling synchronizer checkout in the parent
workspace. Standalone orchestrator checks skip them.
"""

import json
import sys
from copy import deepcopy
from pathlib import Path

import pytest

from financial_statement_orchestrator import run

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
