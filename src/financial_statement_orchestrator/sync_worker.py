"""Execute synchronizer APIs inside its own installed environment."""

import json
import sys
from pathlib import Path
from typing import Any

from financial_statement_sheets_sync.google_gateway import (
    GoogleSheetsGateway,
    local_oauth_session,
)
from financial_statement_sheets_sync.import_preview import build_import_preview
from financial_statement_sheets_sync.package import load_package
from financial_statement_sheets_sync.result import build_reconciliation_result
from financial_statement_sheets_sync.suggestions import build_suggestions
from financial_statement_sheets_sync.writer import apply_import_preview


def _gateway(config_path: str) -> GoogleSheetsGateway:
    config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    if config.get("controlled_copy") is not True:
        raise ValueError("destination must be marked controlled_copy")
    for key in ("spreadsheet_id", "client_secrets", "token_path"):
        if not isinstance(config.get(key), str) or not config[key]:
            raise ValueError(f"sheet configuration needs {key}")
    session = local_oauth_session(
        Path(config["client_secrets"]), Path(config["token_path"])
    )
    return GoogleSheetsGateway(config["spreadsheet_id"], session)


def perform(action: str, data: dict[str, Any]) -> Any:
    if action == "suggestions":
        return build_suggestions(data["result"], data["history"])
    package = load_package(Path(data["package"]))
    if action == "result":
        return build_reconciliation_result(
            package,
            rules_version=data["rules"]["version"],
            rules_document=data["rules"],
            decisions=data["decisions"],
        )
    gateway = _gateway(data["sheet_config"])
    if action == "preview":
        snapshot, relations, free_rows = gateway.read()
        config = json.loads(Path(data["sheet_config"]).read_text(encoding="utf-8"))
        choices: dict[str, dict[str, Any]] = (
            json.loads(Path(config["choices_path"]).read_text(encoding="utf-8"))
            if "choices_path" in config
            else {}
        )
        registry: dict[str, Any] | None = (
            json.loads(Path(config["registry_path"]).read_text(encoding="utf-8"))
            if "registry_path" in config
            else None
        )
        preview = build_import_preview(
            package,
            data["result"],
            snapshot,
            rules_document=data["rules"],
            registry=registry,
            choices=choices,
            control_relations=relations,
            free_rows=free_rows,
        )
        return {
            "preview": preview,
            "snapshot": snapshot,
            "relations": relations,
            "free_rows": free_rows,
            "choices": choices,
            "registry": registry,
        }
    if action == "apply":
        if data["preview"]["sheet_id"] != gateway.spreadsheet_id:
            raise ValueError("destination differs from preview")
        approval = data["approval"]
        return apply_import_preview(
            gateway,
            data["preview"],
            package,
            data["result"],
            rules_document=data["rules"],
            approved_digest=approval["preview_digest"],
            approved_keys=approval["keys"],
            registry=data["registry"],
            choices=data["choices"],
        )
    raise ValueError(f"unsupported action: {action}")


def main() -> None:
    try:
        result = perform(sys.argv[1], json.load(sys.stdin))
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
