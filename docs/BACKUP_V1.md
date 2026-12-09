# Local backup and restore v1.0

Run `backup --checkpoint CHECKPOINT --output DIRECTORY` after the checkpoint
reaches a stable state. The command locks the run, checks pinned sources,
configuration, artifacts, package and approval, and copies the SQLite review
journal through SQLite's backup API. The backup contains the source declaration
and its files, journal, exported package, run directory, choices and registry.
`manifest.json` records version `1.0`, relative file paths, byte sizes, and
SHA-256 digests. Directories and files are restricted to the local owner. Keep
the backup outside Git, and protect it as you would the original statements.
The manifest detects accidental loss or alteration; it does not authenticate a
backup against someone able to replace both files and manifest.

Restore to an empty, isolated directory with `restore --backup DIRECTORY
--destination DIRECTORY --processor PATH --synchronizer PATH --client-secrets
PATH --token-path PATH`. The component and OAuth paths must be absolute. The
OAuth files are supplied anew; they are never copied into the backup. Restore
checks the inventory and digests, rebinds declaration, journal, package,
configuration and component paths, and checks the restored checkpoint against
its files and the preview's sheet identifier. The exact approved preview digest
and selected import keys remain unchanged. Restore performs no Sheets read or
write. Review `status` and the saved preview before invoking `resume`.

For an approved or uncertain write, obtain exclusive access to the same
controlled copy, then run `resume` on the restored checkpoint. The existing
writer reads current control relations and destination cells. If the complete
approved effect already exists, it returns `already_applied` without another
batch. A partial or contradictory effect stays uncertain; inspect the rows,
cell types, allocations and control relations manually. Do not edit a
checkpoint to force completion or transfer an approval to a rebuilt preview.

Reject a backup or restore when a referenced file is missing, its digest has
changed, the SQLite journal fails integrity checks, the package or artifact
digests disagree, the preview or approval differs, or the destination sheet
identifier differs from the saved preview. A backup cannot prove whether an
uncertain remote write occurred; only the writer's remote readback can do so.
If the original source, review inputs, destination, or free-row inventory has
changed, start a new run and obtain a new explicit approval. The real backup
location, retention period and recovery target remain private operational
decisions.
