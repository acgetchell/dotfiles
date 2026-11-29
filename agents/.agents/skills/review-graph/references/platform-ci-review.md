# Platform Coverage And Native CI

Apply the discovery, CI inspection, and closure checks below to PR reviews and
changes whose behavior depends on a supported operating system. In a standalone
Python review, the coordinator records them in the existing cross-skill
validation ledger. An active graph run also follows
[graph dispatch and delivery](#graph-dispatch-and-delivery).

## Discover Before Routing

Read the repository's support policy and CI workflows, including unchanged
workflows that execute changed code or tests. Record the supported OS, Python,
shell, and relevant dependency combinations. Distinguish the local executor
from the target matrix. `package = false` does not remove portability concerns.

When changed Python scripts, tests, fixtures, or command configuration run on
Windows, select these existing owners as applicable, even without packaging
or workflow edits:

| Owner | Required review |
|---|---|
| `python-build-portability` | Platform-sensitive source and fixture assumptions; read its `references/windows-boundaries.md` |
| `python-support-scripts` | Support-script and shell/subprocess boundaries; read its `references/platform-subprocess-evidence.md` |
| `python-test-quality` | Changed tests/fixtures or a native regression; read its `references/platform-regression-evidence.md` |
| `project-tooling-review` | Workflow, shell, environment, or command wiring when those contracts are implicated |

An unchanged workflow may supply context without broadening the change scope.
For each applicable owner, read the skill and relevant platform references
before inspecting the boundary. Record the paths actually read and what the
review established about source portability, fixtures, or command wiring.
Complete any missed pass before crediting it.

## Inspect Native CI At Start And Before Closure

Resolve an associated PR for branch reviews; absence of a supplied PR number
does not establish that no PR exists. For a PR, actively retrieve its current
head and check results; do not wait for the user to point out a failing job.
At intake, read all pages of PR review bodies, inline threads and replies
(including resolved or outdated threads), and issue-level discussion. Verify
actionable feedback against the reviewed source. In a standalone review, record
each finding's link and disposition in the ledger, along with any feedback
that could not be retrieved.
Read-only GitHub CLI examples:

```sh
gh pr view <PR> --repo <owner/repo> --json url,headRefOid,statusCheckRollup
gh run view <run-id> --repo <owner/repo> --json headSha,event,attempt,status,conclusion,jobs,url
gh run view <run-id> --repo <owner/repo> --attempt <attempt> --job <job-id> --log-failed
```

Inspect every failing job, explicitly including Windows when it is in the
supported matrix. Fetch the relevant failed-step logs; a red summary alone
does not explain the failure. Include required jobs and jobs exercising the
changed surfaces, even if branch protection does not require them. Check
legacy status contexts through their provider when they are not Actions jobs.

Record retrieval time, PR URL and head, tested SHA (and head/merge-ref
relationship), run attempt, job URL, actual runner OS/shell, conclusion, failed
step, and the owning reviewer's disposition. For a failed or missing matrix
cell, record which native check is still required and on which source.
Refreshing status is not permission to push, rerun CI, or modify workflow policy.

Uncommitted fixes have no remote result for their exact bytes. Older CI is
diagnostic history, not validation of those fixes. Likewise, when the PR head
changes, reconcile the new source and refresh evidence before closure. A PR
merge-ref run must be related to the reviewed head and base before reuse.

If authentication, network, missing runs, pending jobs, cancelled jobs, or
unavailable logs prevent inspection, retain a concrete gap. Do not call an
empty check list a pass. For a local-only review without a PR, record that
remote CI is not applicable and retain any required native platform gaps.

## Close Only With Reconciled Evidence

Refresh PR checks and feedback before completion. Reconcile new or edited
comments against the current source. Route each failure to its source, test,
or tooling owner. Preserve it until a diagnosis and current native result
reconcile it. An unrelated failure needs an evidence-backed disposition and
remains visible as a failed CI result.

In a standalone ledger, identify the reviewed commit and any staged, unstaged,
or untracked contents covered by the local results. Record each command, the
host that ran it, its target and result. A Windows-targeted type check on macOS
supplies static evidence. Credit native Windows execution only to the tests
that actually ran there on matching source. Carry failed, stale, pending,
unavailable, and unexecuted cells and their dispositions into the final report.

A review-only report may finish with diagnosed findings and a `not-ready`
verdict. Missing inspection or required evidence means `blocked`. In
review-and-fix work, keep a locally corrected native failure open until native
CI passes on the corrected source.

## Graph Dispatch And Delivery

These additional obligations apply within an active `review-graph` run.

- **Routing.** Use semantic overrides for relevant paths outside catalog patterns.
  Put platform reference paths in routing records' `static_references` so they
  reach the materialized dispatch. Workers record actual reads in
  `nearby_contract_owners`. Before accepting reports, verify those reads and
  concrete boundary evidence in findings or reviewed files/coverage units.
- **Intake.** Collect [existing PR feedback](pr-feedback.md) alongside initial CI
  inspection before the first `begin-repair` and refresh it at delivery.
  Keep raw results and logs in the external proof store. Record failed or
  missing cells in `validation_limits` with explicit native validation requirements.
- **Reconciliation.** Supply CI observations through accepted owning review
  and validation records before repository synthesis. Dispatch exact commands
  and target obligations to validators. Preserve failed, stale, pending,
  unavailable, and unexecuted cells in `validation_reconciliation` when accepted
  validator evidence exists. Keep remaining gaps in `cross_surface_risks` and
  `verdict_reasons`. A status observation cannot supply a validator evidence ID.
- **Delivery.** Use `report-delivery` to retain hosted observations, tested target
  cells, observed head SHAs, immutable commit-tree identities, and worker
  limitations separately from `observer_platform`. `status` describes the accepted
  observation. `delivered_source_status` describes coverage of the captured
  bytes. Green baseline CI with a dirty repair remains in `outstanding_hosted_ci`.
  Required pending coverage blocks readiness even when a narrower graph proof
  is structurally complete. Follow the authorized commit handoff and obtain
  matching hosted results.
