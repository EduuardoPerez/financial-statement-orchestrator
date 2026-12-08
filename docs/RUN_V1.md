# Local run and checkpoint contract v1.0

`checkpoint.json` has `schema_version: "1.0"`, a UUID `run_id`, absolute
references to the declaration, component roots, processor journal and optional
controlled-copy configuration, and SHA-256 digests of the declaration, each
source file and configuration. `steps` records completion per stage. `files`
maps the processor's file IDs to `complete`, `pending`, or `failed`, with the
processor's diagnostics. `artifacts` maps names to paths inside the private run
directory and SHA-256 file digests. `package` records the producer's schema,
canonical manifest digest and movement byte digest. JSON artifacts written by
the orchestrator and the checkpoint are replaced atomically. The processor owns
the review journal;
this file only references it and records its digest at preview time.
`status` returns a v1.0 JSON run result with the run state, file and step states,
package and review digests, preview digests, write status, error, and next step.

The run stops for incomplete source coverage, pending human review, missing
destination configuration, and preview approval. `resume --review` invokes the
processor's existing interactive review and rebuilds the result from its saved
decisions. Suggestions are advisory. A canceled review remains incomplete.
Before building a preview, the synchronizer reads the current controlled copy.
The preview and its snapshot, control relations, free-row inventory, choices,
and registry are saved separately. A pending proposal cannot be approved.
Before approval, `resume --rebuild-preview` may refresh the current copy and
changed choices or registry without repeating completed extraction and review.
It replaces the preview digests and requires a new exact approval. Review after
preview creation requires a new run.

The private copy configuration is JSON with `controlled_copy: true`,
`spreadsheet_id`, `client_secrets`, and `token_path`. Optional `choices_path`
and `registry_path` name private JSON files. Their content digests are pinned
at run creation. The copy must be exclusively available during a write because
the Sheets API cannot compare and swap the read and batch update.

`approve` stores the literal `preview_digest` and selected import keys in the
checkpoint. The next `resume` first verifies source, configuration, journal,
and artifact digests, then persists `write.state: "uncertain"` before calling
`apply_import_preview`. On interruption or a failed remote result, `status`
shows `uncertain`. Resuming uses the original approved preview and inputs.
The writer performs remote readback and may return `applied` or
`already_applied`; only then does the run become `complete`. A conflict remains
uncertain and requires investigation. Any changed source, review input,
destination or rebuilt preview requires a new run and a new approval. Real
workbook pilot writes are outside this contract.
