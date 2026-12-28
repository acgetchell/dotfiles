# Compact Graph Validation Dispatch

## Required Dispatch

- accepted validation unit
- expected source, worktree, and repository-state fingerprints
- `validation_observations` captures before and after execution replace `state_verification_command`
- execution location and fresh-context identity
- DOI plan or exact commands, matching directories, environment, toolchain,
  features, executor platform, artifact owner and mutation lock.
  Bind target platform and native/emulated mode in digest-covered environment or features.
- approved artifacts with status provenance; exact effects, absolute isolation
  root, and runtime snapshot policy
- recursive payload shape and exact worker payload path
- dependency policy and elapsed bounds
- execution-tool `executor_requirements.sandbox_permissions` (default `use_default`)

Missing fields require `blocked`. Never switch to standalone discovery.

## Execution

For `doi_plan`, follow [DOI timing](execution-timing.md#doi-validation).
Set `executions[0].command` to `command_policy.operation_id`. Retain denial
receipts and quote `failure.diagnostic` in `evidence`.
Otherwise copy `command_policy.allowed_commands` verbatim into corresponding executions.

1. Run `validation_observations.before.capture_command`, then `workspace_command`
   as argument arrays. Retain immutable outputs. Request missing captures
   and snapshots from the coordinator.
2. Verify every command is non-mutating under repository policy.
3. Require approved tool permissions or report `blocked`. Execute commands once
   in order under `stop-on-failure` or `continue-independent`. Keep isolated
   working directories and external artifacts beneath the isolation root.
4. Copy started commands' exact `elapsed_seconds`. Retain `launch-failed`
   receipts. Omit only trailing unstarted commands. Keep intervening failed
   launches in place as `blocked` with `null` `elapsed` and `exit_code`.
   Supply single-line `executor` and `evidence`.
   Report platform and native/emulated mode. Explain unexecuted
   targets and emulation limits in `limitations`.
   Use `git_dependencies: []` only for verified Git-independent commands.
   Otherwise follow [dependency examples](git-dependencies.md) before execution.
   Set `failure_kind` to `source` (failed assertion or completed DOI disagreement),
   `inconclusive` ([incomplete lookup](execution-timing.md#doi-validation)), `infrastructure` or `timeout`.
   See [macOS Taplo diagnostics](macos-taplo-sandbox.md).
5. Run `validation_observations.after.capture_command`, then its
   `workspace_command`. Preserve executions during [staging races](../../review-graph/references/state-transitions.md#staging-at-the-end-of-a-timed-validation).
   Stream once to `worker_payload_persistence.publish_command` per `worker_prompt`.
   Return only receipt and recovery action.

Omit artifact digests, snapshots, fingerprints and compiler identities.
If nothing started, report `blocked` with empty `executions` and explain launch
denials in `limitations`. For post-launch denials or
[probe timeouts](../../review-graph/references/state-transitions.md#authorized-retry-after-a-tool-probe-timeout),
report `failed`, retain the approved log and quote the denial or exact timeout
diagnostic (deadline, executable, arguments) in `evidence`. Only coordinators request recovery.

For strict Semgrep failures, including `0 findings`, follow
[diagnostic guidance](../../project-tooling-review/references/static-analysis.md#validation).
Request missing diagnostics from the coordinator.

See [asynchronous execution](execution-timing.md).

## ValidationPayload

```json
{
  "schema_version": 4,
  "status": "passed | failed | blocked",
  "git_dependencies": [],
  "executions": [
    {
      "executor": "worker node-id | coordinator",
      "command": "exact command",
      "working_directory": "/absolute/path",
      "result": "passed | failed | blocked | not-run",
      "exit_code": 0,
      "elapsed": "3.2s",
      "evidence": "concise stdout/stderr facts",
      "artifact_paths": []
    }
  ],
  "limitations": []
}
```

`passed` requires exit `0`; `failed` requires a nonzero integer. Both require
finite, nonnegative elapsed seconds, optionally with units. `not-run` requires JSON `null` for both fields. `blocked` allows unavailable timing and a nonzero or
unavailable exit code, with a concrete limitation. `artifact_paths` names exact
`validation_unit.allowed_artifacts[].path` roots, including external logs.
Children belong in evidence text; absent outputs use `[]`. Publication names
permitted roots on rejection. Correct references without reruns; runtime owns
identities/snapshots.

`compile-node` consumes the persisted payload and runtime snapshots, derives
identities, mappings, ledger export and canonical evidence, and checks
native/envelope acceptance. Diagnose with runtime `--help` and operation examples.
