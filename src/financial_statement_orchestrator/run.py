"""Durable local run state and command boundaries."""

import fcntl
import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import history

VERSION = "1.0"


class RunError(ValueError):
    """A run cannot safely advance."""


class CheckpointProjectionError(RunError):
    """History committed but the compatibility JSON could not be published."""


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = stream.name
            stream.write(
                (json.dumps(value, sort_keys=True, ensure_ascii=False) + "\n").encode()
            )
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def load_checkpoint(path: Path) -> dict[str, Any]:
    try:
        state = history.latest_checkpoint(path)
    except (ValueError, sqlite3.DatabaseError) as exc:
        raise RunError(str(exc)) from exc
    if state is None:
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("history_store"):
            raise RunError("committed run history is missing")
    if state.get("schema_version") != VERSION:
        raise RunError("unsupported checkpoint version")
    return state


def _artifact(root: Path, state: dict[str, Any], name: str) -> Any:
    entry = state["artifacts"][name]
    path = root / entry["path"]
    value = json.loads(path.read_text(encoding="utf-8"))
    if entry.get("sha256") and file_digest(path) != entry["sha256"]:
        raise RunError(f"{name} artifact changed")
    return value


def _record(root: Path, state: dict[str, Any], name: str, value: Any) -> None:
    path = root / f"{name}.json"
    save_json(path, value)
    state["artifacts"][name] = {"path": path.name, "sha256": file_digest(path)}


def _save(checkpoint: Path, state: dict[str, Any]) -> None:
    state["history_store"] = history.HISTORY_FILE
    history.record_transition(checkpoint, state)
    try:
        save_json(checkpoint, state)
    except OSError as exc:
        raise CheckpointProjectionError(
            "history committed but JSON projection failed"
        ) from exc


@contextmanager
def _lock(checkpoint: Path) -> Iterator[None]:
    with (checkpoint.parent / ".run.lock").open("a+b") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def _processor(
    state: dict[str, Any], args: list[str], *, interactive: bool = False
) -> str:
    root = Path(state["processor"])
    python = root / ".venv/bin/python"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src")
    if interactive:
        review_process = subprocess.run(
            [str(python), "-m", "cli.main", *args],
            cwd=root,
            env=env,
            check=False,
        )
        if review_process.returncode:
            raise RunError("processor review did not complete")
        return ""
    completed = subprocess.run(
        [str(python), "-m", "cli.main", *args],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise RunError(f"processor {args[0]} failed: {detail}")
    return completed.stdout


def _sync(state: dict[str, Any], action: str, payload: dict[str, Any]) -> Any:
    sync = Path(state["synchronizer"])
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        (str(Path(__file__).resolve().parents[1]), str(sync / "src"))
    )
    completed = subprocess.run(
        [
            str(sync / ".venv/bin/python"),
            "-m",
            "financial_statement_orchestrator.sync_worker",
            action,
        ],
        input=json.dumps(payload),
        cwd=sync,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise RunError(f"synchronizer {action} failed: {detail}")
    return json.loads(completed.stdout)


def _sources(declaration: Path) -> dict[str, str | None]:
    value = json.loads(declaration.read_text(encoding="utf-8"))
    if value.get("schema_version") != "1.0" or not isinstance(value.get("files"), list):
        raise RunError("invalid source declaration")
    result: dict[str, str | None] = {}
    for item in value["files"]:
        relative = Path(item["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise RunError("source paths must stay inside the declaration directory")
        path = declaration.parent / relative
        result[item["path"]] = file_digest(path) if path.is_file() else None
    return result


def _verify_sources(state: dict[str, Any]) -> None:
    declaration = Path(state["declaration"])
    if (
        file_digest(declaration) != state["declaration_sha256"]
        or _sources(declaration) != state["sources"]
    ):
        raise RunError("source declaration or file changed; start a new run")


def _external_inputs(config_path: Path | None) -> dict[str, str]:
    if config_path is None:
        return {}
    config = json.loads(config_path.read_text(encoding="utf-8"))
    inputs: dict[str, str] = {}
    for name in ("choices_path", "registry_path"):
        if name in config:
            path = Path(config[name])
            if not path.is_absolute():
                raise RunError(f"{name} must be absolute")
            inputs[name] = file_digest(path)
    return inputs


def start(
    declaration: Path,
    processor: Path,
    synchronizer: Path,
    run_dir: Path,
    journal: Path,
    sheet_config: Path | None = None,
) -> Path:
    run_dir = run_dir.resolve()
    for path in (declaration, processor, synchronizer, journal):
        if not path.is_absolute():
            raise RunError("all input paths must be absolute")
    if sheet_config is not None and not sheet_config.is_absolute():
        raise RunError("sheet configuration path must be absolute")
    run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    run_dir.chmod(0o700)
    checkpoint = run_dir / "checkpoint.json"
    with _lock(checkpoint):
        if any(path.name != ".run.lock" for path in run_dir.iterdir()):
            raise RunError("run directory must be empty")
        state: dict[str, Any] = {
            "schema_version": VERSION,
            "run_id": str(uuid.uuid4()),
            "state": "running",
            "declaration": str(declaration),
            "declaration_sha256": file_digest(declaration),
            "sources": _sources(declaration),
            "processor": str(processor),
            "synchronizer": str(synchronizer),
            "journal": str(journal),
            "sheet_config": str(sheet_config) if sheet_config else None,
            "sheet_config_sha256": file_digest(sheet_config) if sheet_config else None,
            "external_inputs": _external_inputs(sheet_config),
            "steps": {},
            "files": {},
            "artifacts": {},
            "write": {"state": "not_started"},
            "error": None,
        }
        _save(checkpoint, state)
    return advance(checkpoint)


def approve(checkpoint: Path, preview_digest: str, keys: list[str]) -> None:
    with _lock(checkpoint):
        _approve(checkpoint, preview_digest, keys)


def _approve(checkpoint: Path, preview_digest: str, keys: list[str]) -> None:
    state = load_checkpoint(checkpoint)
    if (
        state["state"] != "awaiting_approval"
        or state["write"]["state"] != "not_started"
    ):
        raise RunError("run is not awaiting approval")
    preview = _artifact(checkpoint.parent, state, "preview")
    if preview_digest != preview["preview_digest"]:
        raise RunError("approval digest differs from preview")
    if not keys or len(keys) != len(set(keys)):
        raise RunError("approval has empty or duplicate keys")
    proposals = {item["import_key"]: item for item in preview["proposals"]}
    if any(key not in proposals for key in keys):
        raise RunError("approval contains an unknown key")
    if any(proposals[key]["action"] == "pending" for key in keys):
        raise RunError("approval contains a pending proposal")
    if any(
        proposals[key]["action"] not in {"create", "link", "correction"} for key in keys
    ):
        raise RunError("approval contains a non-writable proposal")
    if any(proposals[key].get("paired_import_key", key) not in keys for key in keys):
        raise RunError("approve both purchase and rebate together")
    state["write"] = {
        "state": "approved",
        "approval": {"preview_digest": preview_digest, "keys": keys},
    }
    state["state"] = "approved"
    _save(checkpoint, state)


def status(checkpoint: Path) -> dict[str, Any]:
    state = load_checkpoint(checkpoint)
    next_step = history.next_action(state["state"])
    return {
        "schema_version": VERSION,
        "run_id": state["run_id"],
        "state": state["state"],
        "files": state["files"],
        "steps": state["steps"],
        "package": state.get("package"),
        "result_digest": state.get("result_digest"),
        "review_history_digest": state.get("review_history_digest"),
        "preview_digests": state.get("preview_digests"),
        "write": state["write"],
        "next_step": next_step,
        "error": state["error"],
    }


def advance(
    checkpoint: Path, *, review: bool = False, rebuild_preview: bool = False
) -> Path:
    with _lock(checkpoint):
        return _advance(checkpoint, review=review, rebuild_preview=rebuild_preview)


def _advance(
    checkpoint: Path, *, review: bool = False, rebuild_preview: bool = False
) -> Path:
    state = load_checkpoint(checkpoint)
    root = checkpoint.parent
    # A committed transition may outlive an interrupted JSON publication.
    if not checkpoint.exists() or json.loads(checkpoint.read_text()) != state:
        save_json(checkpoint, state)
    try:
        if rebuild_preview:
            if (
                review
                or state["write"]["state"] != "not_started"
                or not state["sheet_config"]
            ):
                raise RunError("approved preview cannot be rebuilt")
            state["external_inputs"] = _external_inputs(Path(state["sheet_config"]))
            state["steps"].pop("preview", None)
            state.pop("preview_digests", None)
            state["state"] = "running"
            _save(checkpoint, state)
        if review and (
            state["steps"].get("preview") == "complete"
            or state["write"]["state"] != "not_started"
        ):
            raise RunError("review after preview requires a new run and approval")
        _verify_sources(state)
        config_path = state["sheet_config"]
        if (
            config_path
            and file_digest(Path(config_path)) != state["sheet_config_sha256"]
        ):
            raise RunError("destination configuration changed; start a new run")
        if config_path and _external_inputs(Path(config_path)) != state.get(
            "external_inputs", {}
        ):
            raise RunError("review choices or allocation registry changed")
        if "journal_sha256" in state:
            journal = Path(state["journal"])
            current = file_digest(journal) if journal.exists() else None
            if current != state["journal_sha256"]:
                raise RunError("review journal changed; rebuild review and preview")
        if state["write"]["state"] in {"approved", "uncertain"}:
            _write(checkpoint, state)
            return checkpoint
        if state["state"] == "complete":
            return checkpoint
        package_dir = Path(state.get("package_path", root / "package"))
        if state["steps"].get("export") != "complete":
            if package_dir.exists():
                attempt = 2
                while (root / f"package-{attempt}").exists():
                    attempt += 1
                package_dir = root / f"package-{attempt}"
            state["package_path"] = str(package_dir)
            state["steps"]["export"] = "running"
            _save(checkpoint, state)
            _processor(
                state,
                ["export", state["declaration"], "--output-dir", str(package_dir)],
            )
            state["steps"]["export"] = "complete"
            _save(checkpoint, state)
        manifest = json.loads((package_dir / "manifest.json").read_text())
        state["files"] = {
            item["file_id"]: {
                "path": item["path"],
                "state": "complete"
                if item["status"] == "complete"
                else ("failed" if item["status"] == "unreadable" else "pending"),
                "source_sha256": item["sha256"],
                "errors": item["errors"],
                "warnings": item.get("warnings", []),
            }
            for item in manifest["expected_files"]
        }
        state["package"] = {
            "schema_version": manifest["schema_version"],
            "manifest_digest": digest(manifest),
            "movements_digest": manifest["movements"]["sha256"],
        }
        _save(checkpoint, state)
        if not manifest["complete"]:
            state["state"] = "awaiting_sources"
            _save(checkpoint, state)
            return checkpoint
        if state["steps"].get("rules") != "complete":
            rules = json.loads(_processor(state, ["rules", "--json"]))
            _record(root, state, "rules", rules)
            state["steps"]["rules"] = "complete"
            _save(checkpoint, state)
        rules = _artifact(root, state, "rules")
        if state["steps"].get("result") != "complete":
            result = _sync(
                state,
                "result",
                {"package": str(package_dir), "rules": rules, "decisions": []},
            )
            _record(root, state, "result", result)
            state["steps"]["result"] = "complete"
            _save(checkpoint, state)
        result = _artifact(root, state, "result")
        if Path(state["journal"]).exists():
            _processor(
                state,
                [
                    "review-history",
                    "--journal",
                    state["journal"],
                    "--result",
                    str(root / "result.json"),
                    "--output",
                    str(root / "history.json"),
                ],
            )
            history = json.loads((root / "history.json").read_text())
        else:
            history = {"schema_version": "1.0", "cases": []}
        _record(root, state, "history", history)
        suggestions = _sync(
            state, "suggestions", {"result": result, "history": history}
        )
        _record(root, state, "suggestions", suggestions)
        state["result_digest"] = suggestions["result_digest"]
        state["review_history_digest"] = suggestions["history_digest"]
        state["steps"]["suggestions"] = "complete"
        _save(checkpoint, state)
        if review:
            _processor(
                state,
                [
                    "review",
                    str(root / "result.json"),
                    "--journal",
                    state["journal"],
                    "--decisions-output",
                    str(root / "decisions.json"),
                    "--suggestions",
                    str(root / "suggestions.json"),
                ],
                interactive=True,
            )
            decisions = json.loads((root / "decisions.json").read_text())
            _record(root, state, "decisions", decisions)
            result = _sync(
                state,
                "result",
                {"package": str(package_dir), "rules": rules, "decisions": decisions},
            )
            _record(root, state, "result", result)
            state["steps"]["review"] = "complete"
            _save(checkpoint, state)
            if any(
                item["status"] in {"pending_review", "pending_re_review"}
                for item in result["links"]
            ):
                state["state"] = "awaiting_review"
                _save(checkpoint, state)
                return checkpoint
        elif state["steps"].get("review") != "complete" and any(
            item["status"] in {"pending_review", "pending_re_review"}
            for item in result["links"]
        ):
            state["state"] = "awaiting_review"
            _save(checkpoint, state)
            return checkpoint
        if not config_path:
            state["state"] = "awaiting_destination"
            _save(checkpoint, state)
            return checkpoint
        if state["steps"].get("preview") != "complete":
            journal = Path(state["journal"])
            state["journal_sha256"] = file_digest(journal) if journal.exists() else None
            _save(checkpoint, state)
            inputs = _sync(
                state,
                "preview",
                {
                    "package": str(package_dir),
                    "result": result,
                    "rules": rules,
                    "sheet_config": config_path,
                },
            )
            for name, value in inputs.items():
                _record(root, state, name, value)
            state["preview_digests"] = {
                name: inputs["preview"][name]
                for name in ("review_inputs_digest", "inputs_digest", "preview_digest")
            }
            state["steps"]["preview"] = "complete"
            _save(checkpoint, state)
        state["state"] = "awaiting_approval"
        state["error"] = None
        _save(checkpoint, state)
    except CheckpointProjectionError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        write_state = state["write"]["state"]
        state["state"] = (
            "complete"
            if write_state in {"applied", "already_applied"}
            else "uncertain"
            if write_state == "uncertain"
            else "failed"
        )
        state["error"] = str(exc)
        _save(checkpoint, state)
        raise
    return checkpoint


def _write(checkpoint: Path, state: dict[str, Any]) -> None:
    root = checkpoint.parent
    approval = state["write"]["approval"]
    preview = _artifact(root, state, "preview")
    if preview["preview_digest"] != approval["preview_digest"]:
        raise RunError("preview differs from approved digest")
    payload = {
        "package": state.get("package_path", str(root / "package")),
        "result": _artifact(root, state, "result"),
        "rules": _artifact(root, state, "rules"),
        "preview": preview,
        "snapshot": _artifact(root, state, "snapshot"),
        "relations": _artifact(root, state, "relations"),
        "free_rows": _artifact(root, state, "free_rows"),
        "choices": _artifact(root, state, "choices"),
        "registry": _artifact(root, state, "registry"),
        "sheet_config": state["sheet_config"],
        "approval": approval,
    }
    if state["write"]["state"] == "approved":
        state["write"]["state"] = "uncertain"
        state["state"] = "uncertain"
        _save(checkpoint, state)
    outcome = _sync(state, "apply", payload)
    if outcome["status"] not in {"applied", "already_applied"}:
        raise RunError("writer returned an unsupported outcome")
    _record(root, state, "write_result", outcome)
    state["write"]["state"] = outcome["status"]
    state["steps"]["write"] = "complete"
    state["state"] = "complete"
    state["error"] = None
    _save(checkpoint, state)
