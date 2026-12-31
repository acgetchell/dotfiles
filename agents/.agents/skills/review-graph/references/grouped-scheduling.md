# Grouped Lane Scheduling

Read when selecting adaptive grouped or declared mixed work after routing.
`schedule-ready` selects one coordinator audit alongside available worker lanes.
Add an external `artifact_store`, optional `worker_capacity` (`source`,
`concurrent_worker_limit`, `active_workers`), and pending `reserved_node_ids` to
the lifecycle input. The worker limit excludes the coordinator: four total agent
slots means three worker lanes plus one coordinator lane.

For the initial grouped handoff, pass the bootstrap bundle directly as `--input`.
The materialization receipt supplies `next_command` and the small capacity-file
prerequisite. Write a fresh capacity object there, or use
`--worker-capacity <current-capacity.json>`; `--artifact-store <external-dir>` is
an optional explicit override. The runtime extracts its own retained lifecycle
and plan. Do not copy or edit plan identities. The same capacity flag works with
subsequent `schedule_input_path` requests, preserving their reservations.

After `advance-after-mutation`, use the new epoch's `next_operation_inputs`.
Pass `schedule_input_path` to `schedule-ready --input` with fresh
`--worker-capacity`, `dispatches_path`, `journal_path` and `capture_path`
as `--current-capture`. The request already includes the external artifact
store. Keep `lifecycle_input_path` for compilation, journal updates and delivery.
With an older receipt that supplies only the lifecycle, add an explicit
`--artifact-store` outside the repository for scheduling.

Count completed workers whose slots remain occupied in `active_workers`;
completion alone does not prove release. Use a current authoritative aggregate
surface or exact host occupancy accounting, never task content or throwaway
creation probes. Later lifecycle requests may omit capacity when uncertain;
the initial bootstrap handoff requires the fresh observation described above.
This scheduling metadata does not require the isolated capability gate.

```sh
"$REVIEW_PYTHON" -E -s "$RUNTIME" schedule-ready \
  --input <schedule-request.json> --journal <execution.jsonl> \
  --dispatches <dispatches.json> --current-capture <capture.json> \
  --output <schedule-result.json>
```

The compact receipt supplies selected/deferred/reserved node counts, capacity
state, blockers and waiting prerequisites, one `launch_manifest_reference`, and
one digest-bound continuation. Read the immutable launch manifest for selected
nodes and their execution requirements; full deferred and reservation inventories
remain in the saved result and continuation. Follow all
returned lifecycle/dispatch/journal/capture paths together. Its `schedule_input_path`
carries pending reservations into the next scheduling request; remove only
explicitly canceled reservations. Journal-bound started/accepted work drops out
automatically. Refresh capacity in a new request each time; the generated input
omits the prior snapshot rather than assuming it remains current.

Forward `ready_dispatches[].worker_execution_path` verbatim to each worker;
compact launch manifests expose that same path as `execution_view.path`.
Never construct a schedule-specific execution filename. The execution view's
`self_dispatch_recovery` names its exact execution and canonical input paths.
If either is missing, resend the node's saved ready entry and resolve that
missing artifact; do not direct the worker to another node's contract.

Instruction-reconciliation audits keep a fresh worker lane. They wait for
capacity instead of receiving a coordinator waiver or repeating source reads.
An unexpected creation failure or exhausted capacity retry returns
`fresh-worker-blocked` with a concrete blocker, while other ready nodes may
continue. Retain the failure and stop automatic attempts for that node. An
explicit executor-recovery decision may resume from the returned lifecycle
with a fresh capacity observation and no active `creation_failure`; preserve
the failed scheduling continuation as history. This is a new authorized attempt,
not another automatic retry or a coordinator reconciliation waiver.
If the first creation attempt failed while capacity was known to be exhausted,
the generated scheduling input records `retry_ineligible: true`. This preserves
the block across capacity refreshes until explicit recovery.

Use `preflight_blocked_nodes` for unstarted validators whose execution preflight
is blocked. These holds persist in the continuation and receipt, consume no
capacity, and keep independent audits eligible. They cannot overlap reservations.
The scheduler also records a hold if a previous validator left an overlapping
directory unsafe for the next launch. Preserve the earlier evidence and rerun
preflight before removing the hold.
See [validation preflight](validation-preflight.md) for release and recovery.

Validators additionally require the materialized `timing_prerequisite`. Both
schedulers return the exact preparation command in `waiting` before creating
a validator. Write its operator-selected `shell_argv` policy (absolute shell and
exact invocation flags), then execute `prepare-validation-timing`. This appends
each dispatched command as one unchanged shell argument, writes immutable launch
JSON and a manifest, and names fresh receipt paths. Keep the separate
`*.timing.approval.json` file with them. Scheduling and completion verify the
launches against this original policy and validator identity.
Choose a trusted shell that executes its final argument. Supported command
modes are `-c`, `-lc`, `-l -c`, `--login -c`, `-ec`, `-e -c`, `-e -o pipefail -c`,
`-eo pipefail -c`, `--noprofile --norc -c` and `-fc`. Use only a mode supported
by that shell. Preparation and evidence replay reject other arrangements,
including syntax-only options and an extra operand before the command.
Preparation never chooses a shell or splits command text. The worker reads
the manifest and uses its `execute_command`
under the dispatched environment/permissions. Changed launch bytes and existing
receipts hold scheduling; recover any started attempt instead of rerunning it.
See [execution timing](../../review-validator/references/execution-timing.md).

A reservation is not a creation receipt: append `in-flight` only after a worker
actually starts, or immediately before the selected coordinator audit starts.
At most one coordinator lane runs. Dependency-ready, read-only syntheses share
available worker slots with other read-only nodes. Each surface synthesis waits
for its own predecessors; repository synthesis waits for every required surface
result. Reservations and in-flight syntheses consume capacity without a shared
execution lock. Their bound payloads and journal acceptance retain the ordinary
provenance checks.

Validators and fixes remain serialized against all other work. When no work is
active and host slots remain full, synthesis, validation, or fixes may execute
on the coordinator too. Independent review stays on a fresh worker in every
profile. With no free worker slots, `capacity_blockers` names the deferred
review. Resume with a fresh capacity observation when a slot opens. A failed
creation that cannot be retried returns `fresh-worker-blocked`. Keep the
failure in the continuation and follow the same explicit recovery process
as for instruction-reconciliation audits.

Scheduling preserves every node, dependency, command policy, source identity,
and accepted artifact. Revised dispatches retain immutable ancestry; the
coordinator publication preflight binds its revised input. Coordinator evidence
always records `worker_created: false` and `fresh_context: false`.

Known full capacity returns no worker dispatch and selects a ready coordinator
audit without failed spawns, waits, or fabricated failures. Unknown capacity
permits one speculative worker lane alongside the coordinator. When no eligible
lane is available, preserve deferred work and wait for genuine lifecycle progress.
Follow [creation-failure handling](runtime-safety.md#journal-and-fallback) for
the bounded race/uncertainty retry and unexpected-error fallback.

`schedule-ready` rejects isolated and isolated-only plans; keep their existing
epoch/failure/resume behavior. Explicit coordinator locations are also rejected
during isolated materialization.
