"""Transactional local run history and read-only legacy inventory."""

import hashlib
import json
import os
import sqlite3
import tempfile
from collections import Counter
from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any

VERSION = 1
HISTORY_FILE = ".run-history.sqlite3"


def canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def next_action(state: str) -> str:
    return {
        "awaiting_sources": "resolve source coverage and start a new run",
        "awaiting_review": "review",
        "awaiting_destination": "provide a controlled-copy configuration in a new run",
        "awaiting_approval": "approve the exact preview digest and keys",
        "approved": "write",
        "uncertain": "investigate or resume the exact write",
        "complete": "none",
        "failed": "resolve the failure and resume",
        "unresolved": "investigate historical evidence",
    }.get(state, "resume")


@contextmanager
def connect(path: Path, *, writable: bool = False):
    if writable:
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)
        connection = sqlite3.connect(path, timeout=30)
    else:
        if path.is_symlink():
            raise ValueError("unsafe history path")
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    with closing(connection):
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if writable and version == 0:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                # Another process may have initialized while we waited for the lock.
                if connection.execute("PRAGMA user_version").fetchone()[0] == 0:
                    if connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchone():
                        raise ValueError("unrecognized unversioned history database")
                    connection.execute(
                        "CREATE TABLE blobs (sha256 TEXT PRIMARY KEY, "
                        "size INTEGER NOT NULL, content BLOB NOT NULL)"
                    )
                    connection.execute(
                        "CREATE TABLE events (event_id INTEGER PRIMARY KEY, "
                        "mode TEXT NOT NULL, "
                        "entity_id TEXT NOT NULL, payload_sha256 TEXT NOT NULL "
                        "REFERENCES blobs(sha256), "
                        "recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
                    )
                    connection.execute(
                        "CREATE INDEX event_entity ON events(mode, entity_id, event_id)"
                    )
                    connection.execute(
                        "CREATE TABLE refs (event_id INTEGER NOT NULL "
                        "REFERENCES events(event_id), "
                        "role TEXT NOT NULL, path TEXT NOT NULL, expected_sha256 TEXT, "
                        "actual_sha256 TEXT REFERENCES blobs(sha256), issue TEXT, "
                        "PRIMARY KEY(event_id,role,path))"
                    )
                    connection.execute(f"PRAGMA user_version={VERSION}")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version != VERSION:
            raise ValueError("unsupported history schema version")
        yield connection


def _blob(connection: sqlite3.Connection, data: bytes) -> str:
    key = sha256(data)
    connection.execute(
        "INSERT OR IGNORE INTO blobs VALUES (?, ?, ?)", (key, len(data), data)
    )
    if _read_blob(connection, key) != data:
        raise ValueError("history blob content differs from digest")
    return key


def _read_blob(connection: sqlite3.Connection, key: str) -> bytes:
    row = connection.execute(
        "SELECT size, content FROM blobs WHERE sha256=?", (key,)
    ).fetchone()
    if (
        row is None
        or row["size"] != len(row["content"])
        or sha256(row["content"]) != key
    ):
        raise ValueError("history blob digest mismatch")
    return bytes(row["content"])


def _reference(
    root: Path, role: str, relative: str, expected: str | None = None
) -> tuple[dict[str, Any], bytes | None]:
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError("unsafe evidence path")
    candidate = root / path
    if not candidate.resolve().is_relative_to(root.resolve()) or candidate.is_symlink():
        raise ValueError("unsafe evidence path")
    try:
        content = candidate.read_bytes()
    except OSError:
        content = None
    actual = sha256(content) if content is not None else None
    issue = (
        "unreadable"
        if content is None
        else "digest_mismatch"
        if expected and expected != actual
        else None
    )
    return {
        "role": role,
        "path": path.as_posix(),
        "expected_sha256": expected,
        "actual_sha256": actual,
        "issue": issue,
    }, content


def _append(
    connection: sqlite3.Connection,
    mode: str,
    entity: str,
    payload: dict[str, Any],
    references: list[tuple[dict[str, Any], bytes | None]],
) -> bool:
    document = {"payload": payload, "references": [ref for ref, _ in references]}
    key = sha256(canonical(document))
    existing = connection.execute(
        "SELECT payload_sha256 FROM events WHERE mode=? AND entity_id=? "
        "ORDER BY event_id DESC",
        (mode, entity),
    ).fetchall()
    if (existing and existing[0][0] == key) or (
        mode == "archive" and any(row[0] == key for row in existing)
    ):
        return False
    if mode == "live" and existing:
        prior = json.loads(_read_blob(connection, existing[0][0]))["payload"]
        approval = prior["write"].get("approval")
        if approval is not None and approval != payload["write"].get("approval"):
            raise ValueError("immutable prior approval changed")
        previous_outcome = prior["write"]["state"]
        if (
            previous_outcome in {"applied", "already_applied"}
            and payload["write"]["state"] != previous_outcome
        ):
            raise ValueError("verified write outcome cannot regress")
    _blob(connection, canonical(document))
    cursor = connection.execute(
        "INSERT INTO events(mode,entity_id,payload_sha256) VALUES (?,?,?)",
        (mode, entity, key),
    )
    for ref, data in references:
        if data is not None:
            _blob(connection, data)
        connection.execute(
            "INSERT INTO refs VALUES (?,?,?,?,?,?)",
            (
                cursor.lastrowid,
                ref["role"],
                ref["path"],
                ref["expected_sha256"],
                ref["actual_sha256"],
                ref["issue"],
            ),
        )
    return True


def checkpoint_references(
    root: Path, state: dict[str, Any]
) -> list[tuple[dict[str, Any], bytes | None]]:
    root = root.resolve()
    refs = [
        _reference(root, name, item["path"], item.get("sha256"))
        for name, item in sorted(state.get("artifacts", {}).items())
    ]
    if state.get("package"):
        location = Path(state.get("package_path", root / "package"))
        if not location.is_relative_to(root):
            # Restored and archived copies may retain an old absolute path.
            # Read only a local candidate and explicitly check its pinned digest.
            location = root / location.name
        if location.is_relative_to(root):
            relative = location.relative_to(root)
            manifest_ref, manifest_data = _reference(
                root, "package_manifest", str(relative / "manifest.json")
            )
            if manifest_data is not None:
                try:
                    manifest = json.loads(manifest_data)
                    if (
                        sha256(canonical(manifest))
                        != state["package"]["manifest_digest"]
                    ):
                        manifest_ref["issue"] = "manifest_digest_mismatch"
                    movement = manifest["movements"]["path"]
                    refs.append(
                        _reference(
                            root,
                            "package_movements",
                            str(relative / movement),
                            state["package"]["movements_digest"],
                        )
                    )
                except ValueError, KeyError, TypeError:
                    manifest_ref["issue"] = "invalid_manifest"
            refs.append((manifest_ref, manifest_data))
    return sorted(refs, key=lambda item: (item[0]["role"], item[0]["path"]))


def record_transition(checkpoint: Path, state: dict[str, Any]) -> None:
    store = checkpoint.parent / HISTORY_FILE
    with connect(store, writable=True) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute("SELECT 1 FROM events WHERE mode='archive'").fetchone():
            raise ValueError("archive cannot be used as a live run history")
        if connection.execute(
            "SELECT 1 FROM events WHERE mode='live' AND entity_id<>?",
            (state["run_id"],),
        ).fetchone():
            raise ValueError("history belongs to another run")
        if (
            checkpoint.is_file()
            and not connection.execute("SELECT 1 FROM events LIMIT 1").fetchone()
        ):
            old = json.loads(checkpoint.read_text())
            if old["run_id"] != state["run_id"]:
                raise ValueError("run identity differs from prior checkpoint")
            _append(
                connection,
                "live",
                old["run_id"],
                old,
                checkpoint_references(checkpoint.parent, old),
            )
        _append(
            connection,
            "live",
            state["run_id"],
            state,
            checkpoint_references(checkpoint.parent, state),
        )


def latest_checkpoint(checkpoint: Path) -> dict[str, Any] | None:
    store = checkpoint.parent / HISTORY_FILE
    if not store.exists():
        return None
    with connect(store) as connection:
        rows = connection.execute(
            "SELECT payload_sha256 FROM events WHERE mode='live' ORDER BY event_id DESC"
        ).fetchall()
        if not rows:
            if checkpoint.is_file():
                return None
            raise ValueError("history has no committed checkpoint")
        latest = json.loads(_read_blob(connection, rows[0][0]))["payload"]
        if checkpoint.exists():
            projection = json.loads(checkpoint.read_text())
            if projection != latest and not any(
                projection == json.loads(_read_blob(connection, row[0]))["payload"]
                for row in rows[1:]
            ):
                raise ValueError(
                    "checkpoint projection changed outside committed history"
                )
        if checkpoint.exists() and projection.get("run_id") != latest.get("run_id"):
            raise ValueError("checkpoint projection belongs to another run")
        return latest


def _exact_sum(values: list[Decimal]) -> Decimal:
    # Source precision can exceed the default Decimal context. Use enough
    # digits for every coefficient and the possible carry from summation.
    if any(not value.is_finite() for value in values):
        raise ValueError("nonfinite monetary evidence")
    exponents = [value.as_tuple().exponent for value in values]
    minimum = min(exponent for exponent in exponents if isinstance(exponent, int))
    maximum = max(value.adjusted() for value in values)
    with localcontext() as context:
        context.prec = max(1, maximum - minimum + len(str(len(values))) + 2)
        return sum(values, Decimal(0))


def _amount_summary(
    role: str, content: bytes | None, snapshot: bytes | None = None
) -> dict[str, Any] | None:
    if content is None or role not in {
        "snapshot",
        "snapshot_after",
        "relations",
        "relations_after",
        "package_movements",
    }:
        return None
    try:
        amounts: dict[str, list[Decimal]] = {}
        if role == "package_movements":
            records = [
                json.loads(line) for line in content.splitlines() if line.strip()
            ]
            identities = [record["observation_id"] for record in records]
            for record in records:
                parsed = record["parsed"]
                currency = parsed["currency"] or "unknown"
                amounts.setdefault(currency, []).append(Decimal(parsed["amount"]))
        elif role.startswith("snapshot"):
            records = json.loads(content)["rows"]
            identities = [row["row"] for row in records]
            for row in records:
                cells = row["cells"]
                currency = cells["C"]["effective"]
                amounts.setdefault(currency, []).append(
                    Decimal(cells["D"]["effective"])
                )
        else:
            records = json.loads(content)
            identities = [(row["import_key"], row["row"]) for row in records]
            currencies = (
                {
                    row["row"]: row["cells"]["C"]["effective"]
                    for row in json.loads(snapshot)["rows"]
                }
                if snapshot
                else {}
            )
            for row in records:
                currency = currencies.get(row["row"], "unknown")
                amounts.setdefault(currency, []).append(Decimal(row["allocation"]))
        totals = {currency: _exact_sum(values) for currency, values in amounts.items()}
        return {
            "count": len(records),
            "identities_sha256": sha256(canonical(sorted(identities))),
            "totals_by_currency": {
                key: str(value) for key, value in sorted(totals.items())
            },
        }
    except ValueError, KeyError, TypeError, InvalidOperation:
        return None


def _external_checks(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Verify external owner references without ingesting their file bodies."""
    checks = []
    declaration = Path(state["declaration"])
    paths = [("declaration", declaration, state["declaration_sha256"])]
    for relative, expected in sorted(state.get("sources", {}).items()):
        candidate = Path(relative)
        if candidate.is_absolute() or ".." in candidate.parts:
            raise ValueError("unsafe checkpoint source path")
        paths.append(("source", declaration.parent / candidate, expected))
    if "journal_sha256" in state:
        paths.append(("journal", Path(state["journal"]), state["journal_sha256"]))
    if state.get("sheet_config"):
        paths.append(
            ("sheet_config", Path(state["sheet_config"]), state["sheet_config_sha256"])
        )
    for role, path, expected in paths:
        try:
            actual = sha256(path.read_bytes())
        except OSError:
            actual = None
        checks.append(
            {
                "role": role,
                "path": str(path),
                "expected_sha256": expected,
                "current_sha256": actual,
                "issue": "missing"
                if actual is None
                else "digest_mismatch"
                if expected != actual
                else None,
            }
        )
    if state.get("external_inputs") and state.get("sheet_config"):
        config_path = Path(state["sheet_config"])
        try:
            config = json.loads(config_path.read_bytes())
        except OSError, ValueError:
            config = {}
        for name, expected in sorted(state["external_inputs"].items()):
            if name not in {"choices_path", "registry_path"}:
                raise ValueError("unsupported external input role")
            input_path = (
                Path(config[name])
                if isinstance(config, dict)
                and name in config
                and isinstance(config[name], str)
                else None
            )
            actual = None
            if input_path is not None and input_path.is_absolute():
                try:
                    actual = sha256(input_path.read_bytes())
                except OSError:
                    pass
            checks.append(
                {
                    "role": name,
                    "path": str(input_path) if input_path else None,
                    "expected_sha256": expected,
                    "current_sha256": actual,
                    "issue": "missing"
                    if actual is None
                    else "digest_mismatch"
                    if expected != actual
                    else None,
                }
            )
    return checks


def _legacy_write_issues(
    state: dict[str, Any], role_data: dict[str, bytes | None]
) -> list[str]:
    write = state["write"]
    status = write["state"]
    if status not in {"approved", "uncertain", "applied", "already_applied"}:
        return ["terminal_outcome_missing"] if state["state"] == "complete" else []
    issues = []
    approval = write.get("approval")
    try:
        preview_bytes = role_data.get("preview")
        preview = json.loads(preview_bytes) if preview_bytes is not None else {}
        keys = approval["keys"]
        proposals = {item["import_key"]: item for item in preview["proposals"]}
        if (
            approval["preview_digest"] != preview["preview_digest"]
            or not keys
            or len(set(keys)) != len(keys)
            or any(
                key not in proposals
                or proposals[key]["action"] not in {"create", "link", "correction"}
                for key in keys
            )
            or any(
                proposals[key].get("paired_import_key", key) not in keys for key in keys
            )
        ):
            issues.append("approval_not_verified")
    except KeyError, TypeError, ValueError:
        issues.append("approval_not_verified")
    if status in {"applied", "already_applied"}:
        try:
            result_bytes = role_data.get("write_result")
            result = json.loads(result_bytes) if result_bytes is not None else {}
            if result["status"] != status or set(result["rows"]) != set(
                approval["keys"]
            ):
                issues.append("verification_not_verified")
        except KeyError, TypeError, ValueError:
            issues.append("verification_not_verified")
    return issues


def inventory(
    declaration: Path,
) -> list[tuple[dict[str, Any], list[tuple[dict[str, Any], bytes | None]]]]:
    document = json.loads(declaration.read_text())
    if document["schema_version"] != "1.0" or not isinstance(document["entries"], list):
        raise ValueError("unsupported history inventory declaration")
    root = declaration.parent
    output = []
    seen = set()
    for item in document["entries"]:
        kind = item["kind"]
        if kind not in {"checkpoint", "assisted"} or item["path"] in seen:
            raise ValueError("invalid or duplicate history entry")
        seen.add(item["path"])
        primary, data = _reference(
            root,
            "intent" if kind == "assisted" else "checkpoint",
            item["path"],
            item.get("sha256"),
        )
        if primary["issue"]:
            raise ValueError("missing or changed declared history primary")
        assert data is not None
        parsed = json.loads(data)
        refs: list[tuple[dict[str, Any], bytes | None]] = [(primary, data)]
        if kind == "checkpoint":
            if parsed["schema_version"] != "1.0":
                raise ValueError("unsupported checkpoint version")
            run_root = (root / item["path"]).parent.resolve()
            for ref, content in checkpoint_references(run_root, parsed):
                ref["path"] = (
                    (run_root / ref["path"]).relative_to(root.resolve()).as_posix()
                )
                refs.append((ref, content))
            state = parsed["state"]
            write = parsed["write"]
            run_id = parsed["run_id"]
            external = _external_checks(parsed)
        else:
            state, write, run_id = (
                "unresolved",
                {"state": "unknown", "approval": None},
                None,
            )
            external = []
        for reference in item.get("artifacts", []):
            ref, content = _reference(
                root, reference["role"], reference["path"], reference.get("sha256")
            )
            if reference.get("sha256") and ref["issue"]:
                raise ValueError("declared history artifact digest mismatch")
            refs.append((ref, content))
        refs = sorted(refs, key=lambda item: (item[0]["role"], item[0]["path"]))
        if len({(ref["role"], ref["path"]) for ref, _ in refs}) != len(refs):
            raise ValueError("duplicate history evidence reference")
        issues = [ref for ref, _ in refs if ref["issue"]] + [
            ref for ref in external if ref["issue"]
        ]
        role_data = {ref["role"]: content for ref, content in refs}
        validation_issues = (
            _legacy_write_issues(parsed, role_data) if kind == "checkpoint" else []
        )
        # The archive may carry a previously verified assisted readback only
        # as a historical attestation, never as a program approval or fresh proof.
        if kind == "assisted" and item.get("recorded_outcome") is not None:
            if item["recorded_outcome"] != "verified_readback" or not all(
                any(
                    ref["role"] == role and ref["expected_sha256"] and not ref["issue"]
                    for ref, _ in refs
                )
                for role in ("recovery_attestation", "recovery_readback")
            ):
                raise ValueError(
                    "assisted outcome needs pinned historical readback and attestation"
                )
            state = "verified_readback"
            write = {"state": "historically_observed", "approval": None}
        payload = {
            "path": primary["path"],
            "kind": kind,
            "run_id": run_id,
            "recorded_state": state,
            "write": write,
            "state": "unresolved"
            if issues or validation_issues or kind == "assisted"
            else state,
            "validation_issues": validation_issues,
            "evidence_type": "assisted" if kind == "assisted" else "legacy_checkpoint",
            "external_checks": external,
            "summaries": [
                {"role": ref["role"], "path": ref["path"], **summary}
                for ref, content in refs
                if (
                    summary := _amount_summary(
                        ref["role"],
                        content,
                        role_data.get(
                            "snapshot_after"
                            if ref["role"] == "relations_after"
                            else "snapshot"
                        ),
                    )
                )
                is not None
            ],
        }
        payload["next_action"] = next_action(payload["state"])
        entity = sha256(
            canonical({"root": str(root.resolve()), "path": item["path"], "kind": kind})
        )
        output.append(({"entity_id": entity, **payload}, refs))
    return sorted(output, key=lambda pair: pair[0]["path"])


def dry_run(declaration: Path) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "entries": [
            {**payload, "references": [ref for ref, _ in refs]}
            for payload, refs in inventory(declaration)
        ],
    }


def migrate(declaration: Path, database: Path) -> dict[str, Any]:
    entries = inventory(declaration)
    database.parent.mkdir(parents=True, exist_ok=True)
    with connect(database, writable=True) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute("SELECT 1 FROM events WHERE mode='live'").fetchone():
            raise ValueError("migration destination is a live run history")
        inserted = sum(
            _append(connection, "archive", payload["entity_id"], payload, refs)
            for payload, refs in entries
        )
    return {"schema_version": "1.0", "entries": len(entries), "inserted": inserted}


def projection(database: Path) -> dict[str, Any]:
    with connect(database) as connection:
        if (
            connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
            or connection.execute("PRAGMA foreign_key_check").fetchall()
        ):
            raise ValueError("history database integrity failure")
        connection.execute("BEGIN")
        for row in connection.execute("SELECT sha256 FROM blobs"):
            _read_blob(connection, row[0])
        entries = []
        for row in connection.execute("SELECT * FROM events ORDER BY event_id"):
            doc = json.loads(_read_blob(connection, row["payload_sha256"]))
            refs = [
                dict(item)
                for item in connection.execute(
                    "SELECT role,path,expected_sha256,actual_sha256,issue FROM refs "
                    "WHERE event_id=? ORDER BY role,path",
                    (row["event_id"],),
                )
            ]
            if refs != doc["references"]:
                raise ValueError("history references differ from event")
            payload = doc["payload"]
            identity = (
                payload.get("run_id")
                if row["mode"] == "live"
                else payload.get("entity_id")
            )
            if identity != row["entity_id"]:
                raise ValueError("history event identity differs from payload")
            entries.append(
                {
                    "event_id": row["event_id"],
                    "mode": row["mode"],
                    "entity_id": row["entity_id"],
                    "observed_state": payload.get("state"),
                    "recorded_state": payload.get(
                        "recorded_state", payload.get("state")
                    ),
                    "run_id": payload.get("run_id"),
                    "path": payload.get("path"),
                    "evidence_type": payload.get("evidence_type", "program_checkpoint"),
                    "write": payload.get("write"),
                    "next_action": next_action(payload.get("state")),
                    "references": refs,
                    "summaries": payload.get("summaries", []),
                    "external_checks": payload.get("external_checks", []),
                    "validation_issues": payload.get("validation_issues", []),
                    "payload_sha256": row["payload_sha256"],
                }
            )
        latest = {entry["entity_id"]: entry for entry in entries}
        return {
            "schema_version": "1.0",
            "events": entries,
            "latest": [latest[key] for key in sorted(latest)],
            "latest_states": dict(
                Counter(e["observed_state"] for e in latest.values())
            ),
            "blob_count": connection.execute("SELECT count(*) FROM blobs").fetchone()[
                0
            ],
            "states": dict(Counter(e["observed_state"] for e in entries)),
        }


def restore_history(source: Path, destination: Path) -> None:
    before = projection(source)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("history restore destination exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=destination.parent)
    os.close(descriptor)
    staged = Path(temporary)
    try:
        with connect(source) as original, closing(sqlite3.connect(staged)) as target:
            original.backup(target)
        if projection(staged) != before:
            raise ValueError("restored history differs from source")
        os.link(staged, destination)
    finally:
        staged.unlink(missing_ok=True)
