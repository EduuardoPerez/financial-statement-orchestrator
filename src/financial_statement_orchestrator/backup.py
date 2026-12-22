"""Private, checked snapshots of a local reconciliation run."""

import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from . import history, run

BACKUP_VERSION = "1.0"


def _empty_directory(path: Path) -> None:
    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        raise run.RunError("destination must be an empty directory")


def _private_directory(path: Path) -> None:
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700)
        directory.chmod(0o700)
    path.chmod(0o700)


def _inside(root: Path, relative: str) -> Path:
    candidate = Path(relative)
    if not relative or candidate.is_absolute() or ".." in candidate.parts:
        raise run.RunError("unsafe relative path in backup")
    return root / candidate


def _checked_file(path: Path) -> Path:
    if path.is_symlink() or not path.is_file():
        raise run.RunError(f"missing or unsafe file: {path}")
    return path


def _validate_state(checkpoint: Path) -> dict[str, Any]:
    state = run.load_checkpoint(checkpoint)
    run._verify_sources(state)
    config_path = state.get("sheet_config")
    if config_path:
        config = _checked_file(Path(config_path))
        if run.file_digest(config) != state["sheet_config_sha256"]:
            raise run.RunError("destination configuration changed")
        if run._external_inputs(config) != state.get("external_inputs", {}):
            raise run.RunError("review choices or registry changed")
    journal = Path(state["journal"])
    if "journal_sha256" in state:
        current = run.file_digest(_checked_file(journal)) if journal.exists() else None
        if current != state["journal_sha256"]:
            raise run.RunError("review journal differs from checkpoint")
    if journal.exists():
        try:
            with sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True) as connection:
                if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                    raise run.RunError("review journal integrity check failed")
        except sqlite3.DatabaseError as exc:
            raise run.RunError("review journal integrity check failed") from exc
    for name, entry in state["artifacts"].items():
        artifact = _checked_file(_inside(checkpoint.parent, entry["path"]))
        if run.file_digest(artifact) != entry["sha256"]:
            raise run.RunError(f"{name} artifact changed")
    if state.get("package"):
        package_dir = Path(state.get("package_path", checkpoint.parent / "package"))
        if not package_dir.is_relative_to(checkpoint.parent):
            raise run.RunError("package must be inside the run directory")
        manifest = json.loads(_checked_file(package_dir / "manifest.json").read_text())
        package = state["package"]
        if (
            manifest.get("schema_version") != package["schema_version"]
            or run.digest(manifest) != package["manifest_digest"]
        ):
            raise run.RunError("package manifest differs from checkpoint")
        movements = _checked_file(_inside(package_dir, manifest["movements"]["path"]))
        if (
            run.file_digest(movements) != manifest["movements"]["sha256"]
            or manifest["movements"]["sha256"] != package["movements_digest"]
        ):
            raise run.RunError("package movements digest differs from checkpoint")
    if state.get("preview_digests"):
        preview = run._artifact(checkpoint.parent, state, "preview")
        for name, value in state["preview_digests"].items():
            if preview.get(name) != value:
                raise run.RunError("preview digest differs from checkpoint")
    if state["write"]["state"] in {"approved", "uncertain"}:
        approval = state["write"]["approval"]
        preview = run._artifact(checkpoint.parent, state, "preview")
        keys = approval["keys"]
        proposals = {item["import_key"]: item for item in preview["proposals"]}
        if (
            approval["preview_digest"] != preview["preview_digest"]
            or not keys
            or len(keys) != len(set(keys))
            or any(
                key not in proposals or proposals[key]["action"] == "pending"
                for key in keys
            )
        ):
            raise run.RunError("approval differs from saved preview")
        config = json.loads(Path(config_path).read_text()) if config_path else {}
        if (
            config.get("spreadsheet_id") != preview.get("sheet_id")
            or config.get("controlled_copy") is not True
        ):
            raise run.RunError("destination sheet differs from preview")
    return state


def _copy_file(source: Path, target: Path) -> None:
    _checked_file(source)
    _private_directory(target.parent)
    shutil.copyfile(source, target)
    target.chmod(0o600)


def backup(checkpoint: Path, output: Path) -> Path:
    """Capture an internally consistent private backup; returns its manifest."""
    if output.resolve().is_relative_to(checkpoint.parent.resolve()):
        raise run.RunError("backup output cannot be inside the run directory")
    _empty_directory(output)
    with run._lock(checkpoint):
        state = _validate_state(checkpoint)
        if not checkpoint.exists() or json.loads(checkpoint.read_text()) != state:
            run.save_json(checkpoint, state)
        source_paths: dict[str, Path] = {}
        root = checkpoint.parent
        for path in root.rglob("*"):
            if path.name == ".run.lock":
                continue
            if path.is_symlink():
                raise run.RunError("run contains a symlink")
            if path.is_file():
                source_paths[str(Path("run") / path.relative_to(root))] = path
        declaration = Path(state["declaration"])
        source_paths["inputs/source-root/declaration.json"] = declaration
        for relative in state["sources"]:
            source_paths[str(Path("inputs/source-root") / relative)] = _checked_file(
                declaration.parent / relative
            )
        if state.get("sheet_config"):
            config = Path(state["sheet_config"])
            source_paths["inputs/sheet-config.json"] = config
            data = json.loads(config.read_text())
            for name in ("choices_path", "registry_path"):
                if name in data:
                    source_paths[f"inputs/{name}.json"] = Path(data[name])
        _private_directory(output)
        for relative, source in source_paths.items():
            if relative == "inputs/journal.sqlite3":
                continue
            target = _inside(output, relative)
            if source == root / history.HISTORY_FILE:
                _private_directory(target.parent)
                history.restore_history(source, target)
            else:
                _copy_file(source, target)
        journal = Path(state["journal"])
        if journal.exists():
            target = output / "inputs/journal.sqlite3"
            with sqlite3.connect(
                journal.as_uri() + "?mode=ro", uri=True
            ) as journal_source:
                with sqlite3.connect(target) as destination:
                    journal_source.backup(destination)
            target.chmod(0o600)
            source_paths["inputs/journal.sqlite3"] = journal
            if (
                state.get("journal_sha256")
                and run.file_digest(journal) != state["journal_sha256"]
            ):
                raise run.RunError("journal changed during backup")
        if run.file_digest(checkpoint) != run.file_digest(
            output / "run/checkpoint.json"
        ):
            raise run.RunError("checkpoint changed during backup")
        for relative, source in source_paths.items():
            if relative not in {
                "inputs/journal.sqlite3",
                f"run/{history.HISTORY_FILE}",
            } and run.file_digest(source) != run.file_digest(output / relative):
                raise run.RunError(f"input changed during backup: {relative}")
        files = {
            name: {
                "size": (output / name).stat().st_size,
                "sha256": run.file_digest(output / name),
            }
            for name in sorted(source_paths)
        }
        manifest_path = output / "manifest.json"
        run.save_json(manifest_path, {"schema_version": BACKUP_VERSION, "files": files})
        manifest_path.chmod(0o600)
        return manifest_path


def _validate_manifest(backup_dir: Path) -> dict[str, Any]:
    manifest = json.loads(_checked_file(backup_dir / "manifest.json").read_text())
    if manifest.get("schema_version") != BACKUP_VERSION or not isinstance(
        manifest.get("files"), dict
    ):
        raise run.RunError("unsupported backup manifest")
    actual = {
        str(path.relative_to(backup_dir))
        for path in backup_dir.rglob("*")
        if path.is_file()
    }
    if actual != set(manifest["files"]) | {"manifest.json"}:
        raise run.RunError("backup file inventory differs from manifest")
    for relative, entry in manifest["files"].items():
        path = _checked_file(_inside(backup_dir, relative))
        if (
            path.stat().st_size != entry["size"]
            or run.file_digest(path) != entry["sha256"]
        ):
            raise run.RunError(f"backup file changed: {relative}")
    return manifest


def restore(
    backup_dir: Path,
    destination: Path,
    processor: Path,
    synchronizer: Path,
    client_secrets: Path,
    token_path: Path,
) -> Path:
    """Restore local state only. A later resume invokes the existing writer."""
    if destination.resolve().is_relative_to(backup_dir.resolve()):
        raise run.RunError("restore destination cannot be inside the backup")
    _empty_directory(destination)
    manifest = _validate_manifest(backup_dir)
    state = run.load_checkpoint(backup_dir / "run/checkpoint.json")
    if not all(
        path.is_absolute()
        for path in (processor, synchronizer, client_secrets, token_path)
    ):
        raise run.RunError("component and OAuth paths must be absolute")
    _private_directory(destination)
    for source in (backup_dir / "run").rglob("*"):
        if source.is_file():
            _copy_file(
                source, destination / "run" / source.relative_to(backup_dir / "run")
            )
    for source in (backup_dir / "inputs").rglob("*"):
        if source.is_file():
            _copy_file(
                source,
                destination / "inputs" / source.relative_to(backup_dir / "inputs"),
            )
    for relative, entry in manifest["files"].items():
        copied = _checked_file(_inside(destination, relative))
        if (
            copied.stat().st_size != entry["size"]
            or run.file_digest(copied) != entry["sha256"]
        ):
            raise run.RunError(f"backup file changed during restore: {relative}")
    checkpoint = destination / "run/checkpoint.json"
    state["declaration"] = str(destination / "inputs/source-root/declaration.json")
    state["processor"] = str(processor)
    state["synchronizer"] = str(synchronizer)
    state["journal"] = str(destination / "inputs/journal.sqlite3")
    state["package_path"] = str(
        destination / "run" / Path(state.get("package_path", "package")).name
    )
    if state.get("journal_sha256") is not None:
        state["journal_sha256"] = run.file_digest(
            destination / "inputs/journal.sqlite3"
        )
    if state.get("sheet_config"):
        config_path = destination / "inputs/sheet-config.json"
        config = json.loads(config_path.read_text())
        for name in ("choices_path", "registry_path"):
            if name in config:
                config[name] = str(destination / "inputs" / f"{name}.json")
        config["client_secrets"] = str(client_secrets)
        config["token_path"] = str(token_path)
        run.save_json(config_path, config)
        config_path.chmod(0o600)
        state["sheet_config"] = str(config_path)
        state["sheet_config_sha256"] = run.file_digest(config_path)
    run._save(checkpoint, state)
    checkpoint.chmod(0o600)
    _validate_state(checkpoint)
    return checkpoint
