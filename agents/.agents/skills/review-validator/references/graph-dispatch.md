# Compact Graph Validation Dispatch

## Required Dispatch

- exact validation unit from the accepted graph plan
- expected source, worktree, and repository-state fingerprints
- exact state-verification command
- execution location and fresh-context identity
- exact commands, matching working directories, environment, toolchain,
  features, executor platform, artifact owner and mutation lock.
  Bind target platform and native/emulated mode in digest-covered environment or features.
- approved artifacts with status provenance; exact effects, absolute isolation
  root, and runtime snapshot policy
- recursive required payload shape and the exact worker payload path
- dependency policy and elapsed bounds
- execution-tool `executor_requirements.sandbox_permissions` (default `use_default`)

Missing fields require `blocked`. Never switch to standalone discovery.

## Execution

1. Run `validation_observations.before.capture_command`, then its
   `workspace_command`. If absent, obtain both phases' captures and workspace
   snapshots from the coordinator.
2. Verify every command is non-mutating under repository policy.
3. Require approved tool permissions or report `blocked`. Execute commands once
   in order under `stop-on-failure` or `continue-independent`. Keep isolated
   working directories and external artifacts beneath the isolation root.
4. Copy `elapsed_seconds` exactly for started commands. Retain `launch-failed`
   receipts. Omit only trailing unstarted commands. Before later independent
   commands, keep failed launches in place as `blocked` with `null` for
   `elapsed` and `exit_code`. Report platform and native/emulated mode. Explain unexecuted
   targets and emulation limits in `limitations`.
   Use `git_dependencies: []` only for verified Git-independent commands.
   Otherwise follow [dependency examples](git-dependencies.md) before execution.
   For failures, classify `failure_kind` as source, infrastructure, timeout or inconclusive.
   macOS Taplo: [sandbox diagnostics](macos-taplo-sandbox.md).
5. Run `validation_observations.after.capture_command`, then its
   `workspace_command`. For [staging races](../../review-graph/references/state-transitions.md#staging-at-the-end-of-a-timed-validation),
   preserve the execution. Stream the payload once to
   `worker_payload_persistence.publish_command` per `worker_prompt`. Return its
   receipt and any recovery action without echoing the payload.

Do not report artifact digests, snapshots, fingerprints, or compiler identities.
For unstarted checks leave `executions` empty and explain why in `limitations`.
Never create placeholders. For executed permission failures or
[probe timeouts](../../review-graph/references/state-transitions.md#authorized-retry-after-a-tool-probe-timeout),
report `failed`, retain the approved log and quote the denial or exact timeout
diagnostic (deadline, executable, arguments) in `evidence`. Only coordinators request recovery.

Success covers only the dispatched environment.

For strict Semgrep failures, including `0 findings`, follow
[diagnostic guidance](../../project-tooling-review/references/static-analysis.md#validation).
Request missing diagnostics through the coordinator.

Before asynchronous execution, read [execution timing](execution-timing.md) for
measurement and recovery.

## ValidationPayload

Supply all applicable fields using version 4 JSON.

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
