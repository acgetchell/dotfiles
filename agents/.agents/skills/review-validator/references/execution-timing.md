# Timing Asynchronous Validation Commands

Use [`scripts/run_timed.py`](../scripts/run_timed.py) under the approved Python
runtime. It measures monotonic time from subprocess creation through exit,
independently of the executor shell and polling. Do not construct a shell
`time -p` wrapper: that syntax does not work consistently across executor shells.

## DOI validation

Before launching, check the [lookup permissions](../../scientific-citation-audit/references/doi-validation.md#before-external-lookups)
for the complete DOI inventory. If any lookup lacks clearance, block the
operation and report the missing authorization without disclosing private data.

Use the generated timing preparation arguments without a shell policy.
The launch contains `schema_version`, `working_directory` and `doi_plan`.
The timing helper runs the Python operation in process. It creates the
report exclusively and records the digest of the emitted bytes alongside
the exit code. Existing reports are never overwritten. An input change or
output collision stops the check before any network request. Use the
operation ID from the dispatch as the execution ledger key.

Report an incomplete lookup as `inconclusive`, including a standard missing
both issuer and year. Keep the failed execution and report so the reviewer
can [verify the issuer and edition](../../review-graph/references/scholarly-doi-reconciliation.md#checks-and-primary-records)
for each occurrence. A transport failure requires a new lookup.

## Prepare A Process Launch

The review graph binds a `write_paths` object to each process launch and
receipt. It maps absolute paths to `file`, `directory` or `log`. An empty
object permits no filesystem outputs. Build, coverage and cache artifacts
authorize dedicated directories. An untyped effect names an exact file
unless it points to an existing directory. Declare a directory artifact for
a new output tree. Isolated relative effects use the isolation root.
Relative artifacts use the checkout. Use private trees without hard links.
For a log symlink inside the isolation root, the planner records both the
link and its destination. The archive retains the link text and the output
bytes separately. Changing the link to an undeclared target requires replanning.
Keep the declared paths and their parents under exclusive control from
preparation through cleanup. The launcher assumes other processes cannot
replace those paths between filesystem checks.
Each attempt also receives a private temporary directory for
`TMPDIR`, `TEMP` and `TMP`, removed after execution. Internal library links and virtual environment interpreter
links do not grant access to additional targets.

Graph validators require the macOS sandbox or Linux Landlock (ABI 3 or
later on x86-64 or arm64) with `libseccomp.so.2`. Linux denies changes to
permissions, ownership, timestamps and extended attributes across the process,
including inside output directories. Creating and writing declared outputs
remains supported. Failure to install either policy blocks launch.
Both platforms create missing exact files before execution and remove
untouched placeholders when the child exits. When setup or exec fails, the parent removes its own
empty placeholders and new empty directories. Standalone receipts without the approved grants cannot
satisfy graph validation. Both compilation interfaces verify the complete
launch and receipt sequence before accepting an execution.

Before dispatch, the coordinator supplies a launch JSON file and a new timing
receipt path as approved ignored/external artifacts. This example shows a
standalone process launch.

```json
{
  "schema_version": 1,
  "argv": ["just", "ci"],
  "working_directory": "/absolute/dispatched/working-directory"
}
```

Use the exact executable and arguments from the dispatch. Do not split a shell
command with whitespace or translate it into a different shell. A command that
requires shell syntax must name the declared shell and its exact invocation
arguments in `argv`. Preserve its existing profile, quoting, and exit-status
policy; the receipt records that process's exit code. Batch files and shell
builtins require an explicit, authorized shell invocation. The helper never
adds a shell, changes shell flags, or retries using a fallback wrapper.

Run the helper in the dispatched environment using the same approved Python
launcher as the other graph helpers. For a repository whose launcher is
`uv run --locked python`, invoke:

```sh
uv run --locked python <review-validator-dir>/scripts/run_timed.py \
  --input <approved-launch.json> --launch-digest <approved-sha256> \
  --receipt <new-absolute-receipt.jsonl>
```

Use the digest in the coordinator's approved argument vector. Never recompute
it from the worker's launch file. The helper checks the digest of the same
bytes it parses before selecting either execution mode. It then validates
the launch shape and directory and reserves the receipt
before starting a child. Unknown fields, including alternate timing-wrapper
options, are rejected before execution. The helper preserves the argument
vector, working directory, environment, stdin, stdout and stderr.
Keep secrets out of command arguments. Environment values stay out of the
receipt. Launch JSON uses host-native absolute paths, including on Windows.
Timing works independently of the operator's shell.

## Interpret The Receipt

The private JSONL receipt starts with `attempt-started` and ends with a
`finished` record. These records are timing evidence, not graph acceptance or a
replacement for source-state verification. Match the recorded command and
directory to the dispatch and retain its source/environment bindings.

| Final status | Interpretation |
| --- | --- |
| `completed`, exit `0` | Command passed; use `elapsed_seconds`. |
| `completed`, nonzero exit | Command ran and failed; retain its exit code and elapsed time. |
| `launch-failed`, `command_started: false` | No command executed; report the launch blocker and leave `executions` empty if no other command ran. |
| `interrupted` | Retain the child exit code and timing. During startup, null `command_started` and `exit_code` mean execution is unconfirmed. Keep publication blocked. |
| Missing, partial, or no `finished` record | Complete timing evidence is unavailable; do not infer success or rerun automatically. |

The helper returns the child process's exit status for completed commands.
On POSIX, signal termination retains the negative subprocess code in the receipt
and returns `128 + signal` to the shell. Exit `2` can mean launch failure or an
actual command exiting `2`; the receipt distinguishes them. Exit `74` indicates
a receipt I/O failure and `130` an interrupted helper; inspect the receipt
rather than classifying execution from the helper's exit code alone. A receipt
failure after execution must not be treated as an unstarted command.
If the DOI report was published but recording its terminal event fails,
retain the `finished` JSON line from stderr with the incomplete receipt.
It carries the report digest, elapsed time and exit code for diagnosis.
An incomplete receipt still blocks automatic publication.

An interrupt observed by the helper terminates and waits for its direct child.
Session cancellation and descendant process cleanup remain the executor's
responsibility. Abrupt termination may leave only the initial record.

## Polling And Recovery

When execution yields a session ID, poll that same session through completion
and retrieve its final exit status and timing record. Polling wait durations,
the first tool call's duration, and the delay before observing completion are
not the command's full elapsed time. For an already completed command, recover
the execution-side timing from the existing session output or log; do not rerun
the check to fill in the payload. If no complete timing was captured and none
can be recovered, report the missing evidence and leave publication blocked.
Do not invent a duration or relabel a completed command as `not-run`.

## Accepted Elapsed Values

Numeric elapsed values represent finite, nonnegative seconds. Duration strings
use an unsigned decimal number (optionally scientific notation) and an optional
`ms`, `s`, `m`, or `h` suffix; no suffix means seconds. Examples include `"3.2s"`,
`"250ms"`, and `"1.5m"`. Arbitrary text, negative durations, NaN, infinity, and
values that overflow when converted to seconds are invalid. Passed and failed
executions cannot use null, `"none"`, or blank elapsed data. Blocked executions
use JSON null for unavailable timing; any supplied duration must still be valid.
Preflight, persistence, and the compiler enforce the same result-dependent rules.
