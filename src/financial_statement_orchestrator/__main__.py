"""Local run, resume, approval, and status commands."""

import argparse
import json
from pathlib import Path

from .backup import backup, restore
from .run import advance, approve, start, status


def main() -> int:
    parser = argparse.ArgumentParser(prog="financial-statement-orchestrator")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    for option in ("declaration", "processor", "synchronizer", "run-dir", "journal"):
        run.add_argument(f"--{option}", type=Path, required=True)
    run.add_argument("--sheet-config", type=Path)
    resume = commands.add_parser("resume")
    resume.add_argument("checkpoint", type=Path)
    resume.add_argument(
        "--review", action="store_true", help="Open processor human review"
    )
    resume.add_argument(
        "--rebuild-preview",
        action="store_true",
        help="Read the current copy after changing review choices",
    )
    approval = commands.add_parser("approve")
    approval.add_argument("checkpoint", type=Path)
    approval.add_argument("--digest", required=True)
    approval.add_argument("--key", action="append", required=True)
    show = commands.add_parser("status")
    show.add_argument("checkpoint", type=Path)
    create_backup = commands.add_parser("backup")
    create_backup.add_argument("--checkpoint", type=Path, required=True)
    create_backup.add_argument("--output", type=Path, required=True)
    recover = commands.add_parser("restore")
    for option in (
        "backup",
        "destination",
        "processor",
        "synchronizer",
        "client-secrets",
        "token-path",
    ):
        recover.add_argument(f"--{option}", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "run":
            checkpoint = start(
                args.declaration,
                args.processor,
                args.synchronizer,
                args.run_dir,
                args.journal,
                args.sheet_config,
            )
        elif args.command == "resume":
            checkpoint = advance(
                args.checkpoint,
                review=args.review,
                rebuild_preview=args.rebuild_preview,
            )
        elif args.command == "approve":
            approve(args.checkpoint, args.digest, args.key)
            checkpoint = args.checkpoint
        elif args.command == "backup":
            manifest = backup(args.checkpoint, args.output)
            print(json.dumps({"manifest": str(manifest)}))
            return 0
        elif args.command == "restore":
            checkpoint = restore(
                args.backup,
                args.destination,
                args.processor,
                args.synchronizer,
                args.client_secrets,
                args.token_path,
            )
        else:
            checkpoint = args.checkpoint
        print(json.dumps(status(checkpoint), indent=2))
        return 0
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"Error: {exc}\n")
        raise AssertionError("unreachable") from exc


if __name__ == "__main__":
    raise SystemExit(main())
