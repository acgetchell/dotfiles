---
name: pr-push-gate
description: "Gate initial and corrective PR pushes on local security, full CI, and CodeRabbit review. Open or update a PR and, when requested, follow it through merge."
---

# PR Push and Completion

- **`Use $pr-push-gate to open a PR.`** Run the local gates, open or update
  the PR, and inspect hosted checks on its current head. Return the PR link
  and current status, including pending or failed checks. Leave the merge
  decision to the user. Never enable auto-merge or submit to a queue for this request.
- **`Use $pr-push-gate to enable auto-merge and follow the PR through merge.`**
  [Enable and verify the request](#manage-requested-auto-merge) while required
  checks and reviews run. Continue reviewing each head through merge.
  Permission to enable auto-merge does not authorize a direct merge.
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

## Manage requested auto-merge

At takeover and after every corrective push or other head change, read the
PR state, `baseRefName`, `headRefOid`, `autoMergeRequest` and `mergeQueueEntry`.
Check the effective branch protection and rulesets on that base, including
required checks, security results, approvals and thread resolution for each
new head.

If a previously active request disappeared, check for a merge or queue entry
first. Inspect the latest `AutoMergeDisabledEvent`, its actor, reason and
timing relative to the push. A new SHA alone cannot explain the removal.
Respect manual cancellation across later pushes.

Only enable or restore [auto-merge](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/automatically-merging-a-pull-request)
on explicit request for an open, eligible PR on the authorized base. If a
queue is required, follow the [queue instructions](#follow-the-pr-through-merge).
Identify any mandatory conditions GitHub cannot enforce and satisfy them
before enabling auto-merge. If an active request could bypass a requirement,
suspend it when authorized and verify the hold. Record why you suspended it
so you can restore it once safe. Alert the maintainer immediately if you
cannot prevent an unsafe merge.

Apply the first matching row after these checks.

| Situation | Auto-merge | Next step |
| --- | --- | --- |
| Open only | Leave unchanged | Report status and leave merge controls alone. |
| Manual cancellation or unclear cause | Stop | Do not re-enable, enqueue or merge. Report the cancellation or uncertainty. |
| Unprotected base or unknown rules | Hold | Report the missing protection. Never bypass or change the rules. |
| Already active, including after a corrective push | Preserve | Reconcile the current SHA without toggling the request. |
| Confirmed automatic reset or resolved safety hold | Re-enable | Recheck eligibility under the original authorization on the same base. |
| Required checks pending or a blocking `CHANGES_REQUESTED` review | Enable now | Let GitHub block completion. Investigate the review and monitor the builds. |

Use the [GraphQL mutation](https://docs.github.com/en/graphql/reference/pulls#enablepullrequestautomerge)
`enablePullRequestAutoMerge` with the PR ID, permitted merge method and
`expectedHeadOid` set to the observed SHA. This checks the head at activation
only. With permission for auto-merge alone, do not use
[`gh pr merge --auto`](https://github.com/cli/cli/blob/trunk/pkg/cmd/pr/merge/merge.go)
because it can merge immediately. If the PR is already mergeable or activation
is unavailable, report the state. Never substitute a direct merge.

Read back `autoMergeRequest` and its method on the same base and head, even
after an ambiguous response. Report whether it is active. If the head changed,
reassess it before retrying. If the PR merged concurrently,
[verify what landed](#follow-the-pr-through-merge).

## Reconcile each hosted head

Continue this review while auto-merge is active. On each new head, recheck
[merge controls](#manage-requested-auto-merge) and start fresh evidence for
that SHA. Never disable auto-merge solely because the head changed.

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
Treat a skipped required review as an unmet condition GitHub may let through.
Suspend unsafe auto-merge or queue entries when authorized and verify the hold.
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
gates on the combined fixes. Before pushing, confirm the base rules will
protect the next head if auto-merge carries over. Push one authorized
corrective batch unless the user explicitly requests separate pushes.
Whenever the remote head SHA changes, inspect the new head and repeat.

## Follow the PR through merge

Retain the reconciled head SHA. Keep monitoring active auto-merge through
completion. For a separately authorized direct merge, wait for all requirements
and pass that SHA to `--match-head-commit`. On a mismatch, reconcile the new
head before retrying.

Never bypass a required merge queue. For an authorized submission, reconcile
the head first and use `enqueuePullRequest` with its SHA as `expectedHeadOid`.
Verify the entry covers that head and monitor merge-group checks. If the head
changes, confirm the old entry cannot merge another head unchecked. Inspect
removal reasons and respect manual cancellation. For a failed check, diagnose
it, repeat all three local gates before pushing corrections, then reconcile
the new head before requeuing with its SHA.

Verify `MERGED` on the intended base. Compare the merged PR's `headRefOid`
with the reconciled SHA. If they differ or a merge raced review, identify
the actual merged head, reconcile its reports and flag any outstanding gaps.
Read `mergeCommit.oid` separately and verify that it is an ancestor of the
intended base's current remote tip, for example with `git merge-base --is-ancestor`
using current local objects. Return the PR link, merged head and verified
merge SHA. Report any mismatch or unverified ancestry explicitly.

If progress requires human approval, a paid-review decision, or another
unavailable prerequisite, finish independent work and report the PR link
(if available), the blocked step, and exactly what is needed to resume.
