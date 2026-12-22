"""Synthetic history, migration and transactional checkpoint tests."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from threading import Barrier

import pytest

from financial_statement_orchestrator import history, run


def write(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True))
    return path


def source_inventory(root):
    declaration = write(root / "input.json", {"schema_version": "1.0", "files": []})
    run_dir = root / "program"
    snapshot = {
        "rows": [
            {
                "row": 3,
                "cells": {"C": {"effective": "ARS"}, "D": {"effective": "-12.3400"}},
            },
            {
                "row": 4,
                "cells": {"C": {"effective": "USD"}, "D": {"effective": "-1.25"}},
            },
        ]
    }
    relations = [
        {"row": 3, "import_key": "synthetic-a", "allocation": "-12.3400"},
        {"row": 4, "import_key": "synthetic-b", "allocation": "-1.25"},
    ]
    artifacts = {}
    preview = {
        "preview_digest": "a" * 64,
        "proposals": [
            {"import_key": key, "action": "create"}
            for key in ("synthetic-a", "synthetic-b")
        ],
    }
    outcome = {"status": "applied", "rows": {"synthetic-a": [3], "synthetic-b": [4]}}
    for name, value in (
        ("snapshot", snapshot),
        ("relations", relations),
        ("preview", preview),
        ("write_result", outcome),
    ):
        p = write(run_dir / f"{name}.json", value)
        artifacts[name] = {"path": p.name, "sha256": run.file_digest(p)}
    checkpoint = write(
        run_dir / "checkpoint.json",
        {
            "schema_version": "1.0",
            "run_id": "synthetic-run",
            "state": "complete",
            "write": {
                "state": "applied",
                "approval": {
                    "preview_digest": "a" * 64,
                    "keys": ["synthetic-a", "synthetic-b"],
                },
            },
            "artifacts": artifacts,
            "declaration": str(declaration),
            "declaration_sha256": run.file_digest(declaration),
            "sources": {},
            "journal": str(root / "journal.sqlite"),
        },
    )
    assisted = write(root / "assisted/lot.json", {"rows": ["opaque historic intent"]})
    write(assisted.parent / "snapshot-after.json", snapshot)
    write(assisted.parent / "relations-after.json", relations)
    inventory = write(
        root / "inventory.json",
        {
            "schema_version": "1.0",
            "entries": [
                {
                    "kind": "checkpoint",
                    "path": str(checkpoint.relative_to(root)),
                    "sha256": run.file_digest(checkpoint),
                },
                {
                    "kind": "assisted",
                    "path": str(assisted.relative_to(root)),
                    "sha256": run.file_digest(assisted),
                    "artifacts": [
                        {
                            "role": "snapshot_after",
                            "path": "assisted/snapshot-after.json",
                        },
                        {
                            "role": "relations_after",
                            "path": "assisted/relations-after.json",
                        },
                    ],
                },
            ],
        },
    )
    return inventory, checkpoint


def test_readonly_inventory_migration_dedup_restore_and_totals(tmp_path):
    declaration, checkpoint = source_inventory(tmp_path)
    baseline = history.dry_run(declaration)
    database = tmp_path / "history.sqlite"
    assert not database.exists()
    assert len(baseline["entries"]) == 2
    assert history.migrate(declaration, database)["inserted"] == 2
    assert history.migrate(declaration, database)["inserted"] == 0
    report = history.projection(database)
    assert report["latest_states"] == {"complete": 1, "unresolved": 1}
    for entry in baseline["entries"]:
        stored = next(
            row for row in report["events"] if row["entity_id"] == entry["entity_id"]
        )
        assert stored["references"] == entry["references"]
        assert stored["summaries"] == entry["summaries"]
        for summary in entry["summaries"]:
            assert summary["count"] == 2
            assert summary["totals_by_currency"] == {"ARS": "-12.3400", "USD": "-1.25"}
    assert (
        report["blob_count"] == 8
    )  # two payloads, two intents, two shared artifacts and two verification artifacts
    assert (
        report["events"][0]["write"]["approval"] is None
    )  # assisted intent is not approval
    restored = tmp_path / "restored.sqlite"
    history.restore_history(database, restored)
    assert history.projection(restored) == report
    assert history.dry_run(declaration) == baseline
    checkpoint.write_text("{}")
    with pytest.raises(ValueError, match="changed declared history primary"):
        history.migrate(declaration, database)
    assert history.projection(database) == report


def test_interrupted_history_migration_and_corrupted_restore(tmp_path, monkeypatch):
    declaration, _ = source_inventory(tmp_path)
    database = tmp_path / "history.sqlite"
    append = history._append
    calls = 0

    def interrupt(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("synthetic interruption")
        return append(*args)

    with monkeypatch.context() as patch:
        patch.setattr(history, "_append", interrupt)
        with pytest.raises(OSError, match="interruption"):
            history.migrate(declaration, database)
    assert history.projection(database)["events"] == []
    assert history.migrate(declaration, database)["inserted"] == 2
    assert history.migrate(declaration, database)["inserted"] == 0
    with sqlite3.connect(database) as conn:
        conn.execute(
            "UPDATE blobs SET content=? WHERE sha256="
            "(SELECT sha256 FROM blobs LIMIT 1)",
            (b"corrupt",),
        )
    restored = tmp_path / "restored.sqlite"
    with pytest.raises(ValueError, match="digest mismatch"):
        history.restore_history(database, restored)
    assert not restored.exists()


def test_checkpoint_projection_failure_replays_committed_state(tmp_path, monkeypatch):
    checkpoint = tmp_path / "checkpoint.json"
    state = {
        "schema_version": "1.0",
        "run_id": "r",
        "state": "approved",
        "write": {
            "state": "approved",
            "approval": {"preview_digest": "a" * 64, "keys": ["synthetic"]},
        },
        "artifacts": {},
    }
    run._save(checkpoint, state)
    first = checkpoint.read_bytes()
    state["state"] = "uncertain"
    state["write"]["state"] = "uncertain"
    with monkeypatch.context() as patch:

        def fail(*args):
            raise OSError("projection interrupted")

        patch.setattr(run, "save_json", fail)
        with pytest.raises(run.CheckpointProjectionError):
            run._save(checkpoint, state)
    assert checkpoint.read_bytes() == first
    assert run.load_checkpoint(checkpoint) == state
    report = history.projection(tmp_path / history.HISTORY_FILE)
    assert [event["observed_state"] for event in report["events"]] == [
        "approved",
        "uncertain",
    ]
    # Repeating the transition repairs the projection without appending a duplicate.
    run._save(checkpoint, state)
    assert len(history.projection(tmp_path / history.HISTORY_FILE)["events"]) == 2
    with pytest.raises(ValueError, match="immutable prior approval"):
        run._save(
            checkpoint,
            {
                **state,
                "write": {
                    "state": "approved",
                    "approval": {"preview_digest": "b" * 64, "keys": ["synthetic"]},
                },
            },
        )
    checkpoint.write_text("{}")
    with pytest.raises(run.RunError, match="changed outside committed history"):
        run.load_checkpoint(checkpoint)


def test_concurrent_start_claims_one_run_directory(tmp_path, monkeypatch):
    declaration = write(
        tmp_path / "declaration.json", {"schema_version": "1.0", "files": []}
    )
    location = tmp_path / "run"
    monkeypatch.setattr(run, "advance", lambda checkpoint: checkpoint)
    barrier = Barrier(2)

    def start():
        barrier.wait()
        try:
            return str(
                run.start(
                    declaration,
                    tmp_path,
                    tmp_path,
                    location,
                    tmp_path / "journal.sqlite",
                )
            )
        except run.RunError as error:
            return str(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(start) for _ in range(2)]
        outcomes = [future.result(timeout=10) for future in futures]
    assert outcomes.count(str(location / "checkpoint.json")) == 1
    assert outcomes.count("run directory must be empty") == 1
    assert len(history.projection(location / history.HISTORY_FILE)["events"]) == 1


def test_history_loss_cannot_fall_back_to_stale_checkpoint(tmp_path):
    checkpoint = tmp_path / "checkpoint.json"
    state = {
        "schema_version": "1.0",
        "run_id": "r",
        "state": "uncertain",
        "write": {"state": "uncertain"},
        "artifacts": {},
    }
    run._save(checkpoint, state)
    (tmp_path / history.HISTORY_FILE).rename(tmp_path / "isolated.sqlite")
    with pytest.raises(run.RunError, match="history is missing"):
        run.load_checkpoint(checkpoint)
    assert history._exact_sum(
        [Decimal("123456789012345678901234567890.0001"), Decimal("0.0002")]
    ) == Decimal("123456789012345678901234567890.0003")


def test_assisted_attestation_retains_observed_outcome_without_approval(tmp_path):
    declaration, _ = source_inventory(tmp_path)
    payload = json.loads(declaration.read_text())
    assisted = payload["entries"][1]
    assisted["recorded_outcome"] = "verified_readback"
    declaration.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="pinned historical readback"):
        history.dry_run(declaration)
    for role in ("recovery_attestation", "recovery_readback"):
        artifact = write(tmp_path / f"{role}.json", {"synthetic": True})
        assisted["artifacts"].append(
            {"role": role, "path": artifact.name, "sha256": run.file_digest(artifact)}
        )
    declaration.write_text(json.dumps(payload))
    item = history.dry_run(declaration)["entries"][0]
    assert item["kind"] == "assisted"
    assert item["recorded_state"] == "verified_readback"
    assert item["state"] == "unresolved"
    assert item["write"] == {"state": "historically_observed", "approval": None}
