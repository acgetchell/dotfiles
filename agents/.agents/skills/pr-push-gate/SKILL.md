---
name: pr-push-gate
description: "Gate initial and corrective PR pushes on local security, full CI, and CodeRabbit review. Open or update a PR and, when requested, follow it through merge."
---

# PR Push and Completion

- **`Use $pr-push-gate to open a PR.`** Run the local gates, open or update
  the PR, and inspect hosted checks on its current head. Return the PR link
  and current status, including pending or failed checks. Leave the merge
  decision to the user.
- **`Use $pr-push-gate to open a PR and follow it through merge.`** Open or
  resume the PR and monitor each head through checks, review, and corrections.
  Finish by verifying the merge on the intended base and reporting the PR link
  and merge SHA.

The user's request sets the scope for staging, committing, pushing, and
merging. Carry existing authorization for those actions across corrective
passes. The skill itself grants no Git, repository-settings, or billing
permissions. Paid reviews require the separate consent described below.

## Establish the outgoing scope

- Read repository instructions and inspect the current branch, intended base,
  staged and unstaged changes, and non-ignored untracked files. Preserve user work.
- For an existing PR, confirm its base and remote head SHA. Before a corrective
  push, [reconcile the reports and review threads for that head](#reconcile-each-hosted-head).
- While edits or formatting are pending, defer all three push gates. Run a
  focused check during editing when its result will guide the next change.
- If another edit becomes necessary during local validation, cancel any
  running full CI or security gate and collect the fixes into one batch.
  Cancel an in-flight CodeRabbit review too, unless it is already reviewing a
  fixed snapshot and its remaining findings can guide that batch. In that
  case, use the findings as feedback and verify them against the edited code.

## Complete all three local gates

1. Complete a local CodeRabbit CLI review through the repository's `just review`
   recipe against the actual PR base. Include the outgoing branch changes and
   any intended uncommitted changes. `just review-uncommitted` alone is
   insufficient when outgoing committed changes have not been reviewed.
2. Run `just security` and require a successful exit.
3. Run `just ci` and require a successful exit. Focused tests and `just check`
   support iteration but never replace this gate, even for one-line CI fixes.

Use the existing [research-repo-tools](https://pypi.org/project/research-repo-tools/)
recipes where available to preserve their full orchestration and check coverage.
If a required recipe or tool is missing, report the limitation and hold the push.
When review findings are likely to require edits, run CodeRabbit first and
settle its findings before starting full CI and security. Otherwise,
independent gates may overlap on a stable diff when they do not interfere. Keep the inputs
to each gate stable for its run.

When consumer policy explicitly adopted RRT offline preflight for this
acquisition before collection, follow [verified benchmark payload review](references/benchmark-review.md)
to combine preflight of the single raw payload with local review of every sibling.

Require a complete review result. Authentication failures, missing completion,
unreviewed files, interruptions, and paid-consent requests are not completed
reviews. Reuse or incremental review is acceptable only when its retained
coverage and content identity establish review of the final outgoing diff;
do not claim that a reused result is a fresh review.

Verify local review findings, address valid ones, and explain any rejected
findings. For local or hosted findings about a moved or missing path, apply
the [reviewed-tree and target checks](../review-graph/references/pr-feedback.md#findings-on-renamed-or-deleted-paths).
After edits, formatting, conflict resolution, or rebasing, refresh
the gates for the resulting content before pushing. Never push while a gate
is still running or treat a previous version's successful checks as current.

Carry applicable platform checks into the PR handoff with their commands,
outcomes, and checked commit or working-tree identity. When review or CI edits
change covered source, fixtures, tests, or checker inputs, rerun the affected
checks on the outgoing content. Identify cross-target static checks and native
jobs separately.

## Preserve paid-review consent

Follow the shared [CodeRabbit paid-review rules](../../AGENTS.md#coderabbit-paid-review-consent).
Start without `--use-credits`. Stop on `action_required` or
`awaiting_confirmation`; a requirement to obtain review is not consent to buy it.
Do not add `--fresh` or `--gate` merely to bypass reuse or missing evidence.
Report the provider's actual scope and quote, including unknown terms, and
leave paid execution to the maintainer as required by the shared policy.
While review is blocked, complete independent CI and security work if the
outgoing diff is stable and no edits are pending. Hold the push until review completes.

## Publish once the gates are satisfied

Record the repository, branch/base, reviewed content, commands and outcomes,
and any findings disposition in the task's validation notes. Before pushing,
inspect the intended diff again and confirm that these results cover its final
content and that no intervening edits or base changes invalidated them.
Committing already validated content is not itself a source change.

Push the validated batch once. Open the PR against the intended base or
continue with the existing PR. Inspect hosted checks on the published head.
For an open-only request, report the PR link and current status, including
any missing [hosted review evidence](#reconcile-each-hosted-head).

## Reconcile each hosted head

When authorized to manage the merge, inspect auto-merge and queue state at
takeover and on each new head. Before reconciling an unverified head, disable
any armed auto-merge and remove any active queue entry that could merge it.
Confirm the PR is still open and those requests are cleared. If it merged
concurrently, verify which head landed and report any checks still outstanding.

Track the remote head SHA, its workflow jobs, check runs, commit statuses,
security findings, and unresolved review threads. Investigate findings as
they arrive. Wait for all CI and security reports and in-progress reviews
for that head to finish. Include security-results checks even when their
parent workflows succeeded.

For a hosted CodeRabbit review, read the latest `state` and `description` for
its context in `repos/{owner}/{repo}/commits/{head}/status`. Require evidence
that CodeRabbit finished reviewing this SHA. For a submitted review, verify
CodeRabbit's identity (`user.login`), require `commit_id == head`, and read the
review outcome. A completed CodeRabbit review report explicitly covering the
same SHA also establishes completion. Check the PR's `reviewDecision` and
unresolved threads, including outdated ones. A completed incremental review
can leave an earlier changes request outstanding. Verify required approvals
and reconcile open findings against the current head.

If the status says `success` with `Review rate limited`, the attempt was
skipped. Hold merge and queue submission while current-head completion
evidence is missing, even if `gh pr checks` is green or threads auto-resolved.
If a review is still needed, check included capacity with maintainer
authorization (`@coderabbitai rate limit`). Once available and authorized,
request one ordinary incremental review (`@coderabbitai review`) on the
same head and verify the result. This takes no extra commit or billing
change. If capacity is unavailable, report the blocker and follow the
[paid-review consent rules](#preserve-paid-review-consent).

When the repository publishes coverage to Codecov, use
[codecov-test-gaps](../codecov-test-gaps/SKILL.md) to read the patch report
for the current head SHA, including when its status is green or informational.
If the PR comment still names an earlier commit, use the current run's coverage
artifact or report that current coverage is pending or unavailable. Compare
uncovered changed lines and partial branches with existing tests. Report
meaningful gaps and include their tests in the corrective batch when fixes
are in scope.

Reconcile the final reports and threads against the current code. Explain any
findings that do not warrant a change. When fixes are needed, address valid
issues together, preserve the regression contract, and rerun all three local
gates on the combined fixes. Push one corrective batch unless the user
explicitly requests separate pushes. Whenever the remote head SHA changes,
inspect the new head and repeat.

## Follow the PR through merge

Retain the head SHA whose checks and reviews you reconciled. When requirements
pass, supply it as a precondition on the authorized merge or queue submission.
GitHub CLI accepts `--match-head-commit` for a direct merge. GitHub's GraphQL
`enqueuePullRequest` mutation accepts `expectedHeadOid`. On a mismatch,
reconcile the new head before retrying.

For requested auto-merge or a required merge queue, ensure that a new head
invalidates the pending merge. If auto-merge could carry over to a later head,
wait for the checks and use a SHA-conditional merge. Monitor the queue entry
and its merge-group checks. If the entry is removed, inspect the removal
reason. Respect a manual cancellation. For a failed check, diagnose the
failure, validate and publish any corrections, then reconcile the current
head before requeuing it with its SHA. Report a persistent failure that
requires maintainer action.

Verify that GitHub reports `MERGED`. Read the merge commit SHA from the PR
and confirm it is an ancestor of the intended base branch's current remote
tip, for example with `git merge-base --is-ancestor` after fetching the base.
Return the PR link and verified merge SHA.

If progress requires human approval, a paid-review decision, or another
unavailable prerequisite, finish independent work and report the PR link
(if available), the blocked step, and exactly what is needed to resume.
