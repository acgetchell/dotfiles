---
name: pr-through-merge
description: "Deliver a PR with auto-merge by default. Monitor CI, CodeRabbit and Codecov, fix and revalidate each head, and verify the merge. For a draft PR, publish the draft and report checks without merging."
---

# PR Through Merge

- **`Use $pr-through-merge to open a PR.`** Default to auto-merge for a
  ready PR. Validate and publish the changes, [enable and verify auto-merge](#manage-requested-auto-merge),
  and follow each head through checks, fixes and merge. Report the PR link
  and verified merge SHA. Resume existing PRs under the same policy.
- **`Use $pr-through-merge to open a draft PR.`** Validate and publish a
  draft, report its link and current checks, then stop. Keep it in draft.
  Never mark it ready, enable auto-merge, enqueue or merge it.

An authorized request to deliver a ready PR includes auto-merge by default.
Respect narrower instructions such as open only, no auto-merge or monitor only.
Reading this skill or discussing a PR grants no authority to publish.
Permission to enable auto-merge does not authorize a direct merge.
Carry the user's authorization for Git operations across corrective passes.
Keep repository settings unchanged and follow the
[paid-review policy](../../AGENTS.md#coderabbit-paid-review-consent).

## Validate and publish each batch

Read repository instructions and confirm the intended branch, base and scope.
On an existing PR, check its state, `isDraft`, base, remote head SHA and merge
controls before acting. Preserve an existing draft unless the user asks to
mark it ready. If a draft request conflicts with a ready PR or active merge
controls, resolve the conflict before pushing. Resume monitoring a published
head without an unnecessary push. Before preparing corrections,
[reconcile that head](#reconcile-each-hosted-head).

Before every initial or corrective push, run
[`$local-validation`](../local-validation/SKILL.md) on the complete outgoing
changes against the actual PR base. Require a passing report. Reuse an existing
report only after verifying the same base tip, scope and content. Hold the push
on any failed, missing, stale or incomplete gate.

For linked issues, apply the [implementation and release handoff rules](../issue-planning-to-release/SKILL.md#keep-ownership-and-availability-explicit)
to outgoing commits and the PR description. Use qualified references for
other repositories. Keep references non-closing until implementation and
any required handoff are complete. Once verified, add the closing reference
to the PR description within authorization. Earlier `Refs` commits can stand.

Stage and commit only authorized changes. Inspect the final outgoing diff,
including file modes and new files. Compare it with the validated content.
Where available, [recheck retained review coverage](../local-validation/SKILL.md#verify-retained-coverage)
with `just review-coverage <base>` before pushing.
Committing identical content preserves the result. Any difference, including
a hook edit, conflict resolution or changed base, requires fresh validation.
For a correction, refresh all hosted results and threads immediately before
pushing. If the head moved or new findings arrived, reconcile them first.

Push the validated batch once. Open or update the PR against the intended base,
include validation evidence and verify the published SHA. Create a requested
draft with `gh pr create --draft` and verify `isDraft` is true. For a draft
or open-only request, report the PR link and current checks, including any
missing [hosted review evidence](#reconcile-each-hosted-head), then stop.
Otherwise manage authorized merge controls and monitor through completion.

## Manage requested auto-merge

At takeover and after every corrective push or other head change, read the
PR state, `isDraft`, `baseRefName`, `headRefOid`, `autoMergeRequest` and `mergeQueueEntry`.
Check the effective branch protection and rulesets on that base, including
required checks, security results, approvals and thread resolution for each
new head.

For issues that must stay open, check Development links and closing keywords
in the PR, commits and proposed merge or squash message. Repeat this check
while monitoring active auto-merge or a queue entry, including after edits
to those links or messages even when the head SHA is unchanged. Hold the merge if
any closure path remains or cannot be verified. Change links or messages
only when authorized.

If a previously active request disappeared, check for a merge or queue entry
first. Inspect the latest `AutoMergeDisabledEvent`, its actor, reason and
timing relative to the push. A new SHA alone cannot explain the removal.
Respect manual cancellation across later pushes.

Enable or restore [auto-merge](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/automatically-merging-a-pull-request)
by default for authorized delivery of an open, eligible, ready PR on the
intended base. If a queue is required, follow the
[queue instructions](#follow-the-pr-through-merge).
Identify any mandatory conditions GitHub cannot enforce and satisfy them
before enabling auto-merge. If an active request could bypass a requirement,
suspend it when authorized and verify the hold. Record why you suspended it
so you can restore it once safe. Alert the maintainer immediately if you
cannot prevent an unsafe merge.

Apply the first matching row after these checks.

| Situation | Auto-merge | Next step |
| --- | --- | --- |
| Draft | Leave unchanged | Verify draft status and report checks. Never mark ready or enqueue. |
| Open only | Leave unchanged | Report status and leave merge controls alone. |
| Auto-merge excluded | Do not enable | Respect the user's limit. Report any existing request or queue entry. |
| Manual cancellation or unclear cause | Stop | Do not re-enable, enqueue or merge. Report the cancellation or uncertainty. |
| A closure path remains or is unverified for an issue that must stay open | Hold | Do not enable or enqueue. Suspend active controls when authorized, verify the hold and report the risk. |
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
security findings, annotations and unresolved review threads. Investigate findings as
they arrive. Wait for all CI and security reports and in-progress reviews
for that head to finish. Include security-results checks even when their
parent workflows succeeded.

Where hosted CodeRabbit is configured, let automatic review start or request
an included review when authorized. Read the latest `state` and `description` for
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
[paid-review consent rules](../local-validation/SKILL.md#preserve-paid-review-consent).

When the repository publishes coverage to Codecov, use
[`$codecov-test-gaps`](../codecov-test-gaps/SKILL.md) to read the patch report
for the current head SHA, including when its status is green or informational.
If the PR comment still names an earlier commit, use the current run's coverage
artifact or report that current coverage is pending or unavailable. Compare
uncovered changed lines and partial branches with existing tests. Report
meaningful gaps and include their tests in the corrective batch when fixes
are in scope.

Reconcile the final reports and threads against the current code. For moved
or missing paths apply the [reviewed-tree and target checks](../review-graph/references/pr-feedback.md#findings-on-renamed-or-deleted-paths).
Explain any findings that do not warrant a change. Report missing evidence
explicitly. Hold merge while required evidence is missing.

Fix valid issues together, preserve regression contracts and confirm the base
rules will protect the next head if auto-merge carries over. Return to
[validation and publication](#validate-and-publish-each-batch) for one authorized
corrective batch unless the user explicitly requests separate pushes. Repeat
the full hosted review for each new SHA until merge or a concrete blocker.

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
it, [validate and publish corrections](#validate-and-publish-each-batch), then
reconcile the new head before requeuing with its SHA.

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
