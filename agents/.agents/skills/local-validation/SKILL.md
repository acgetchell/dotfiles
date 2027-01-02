---
name: local-validation
description: "Run local CodeRabbit CLI review, security and full CI. Fix valid findings and repeat until the same changes pass all three gates. Use for standalone local validation and before each PR push."
---

# Local Validation

Use `$local-validation` to validate and fix the intended changes in the
visible checkout. Stop at a local report. Do not stage, commit, push, open a
PR or change merge settings. Leave Git operations to an authorized caller.

## Establish the outgoing scope

Read repository instructions. Inspect the branch, intended base and its tip,
outgoing commits, staged and unstaged changes, and non-ignored untracked files.
For an existing PR use its actual base. Identify the content being checked,
including new files, deletions and modes. A dirty tree needs more than a HEAD SHA.
Preserve user edits and staging. If unrelated changes prevent isolating the
requested scope, report the conflict before submitting a review.

Use focused tests during edits and `just check` when the batch is ready.
Finish pending edits and formatting before starting the gates. Keep unpublished
research and secrets out of third-party review. If the selected changes cannot
be shared, hold review and explain why.

## Complete all three local gates

1. Run the repository's `just review` against the intended base. Include outgoing
   commits and intended local edits. Use `just review-uncommitted` only when it
   covers the entire requested change. Confirm CodeRabbit completed the review
   and covered the selection. Verify findings before starting expensive checks.
2. Run `just security` and require a successful exit.
3. Run `just ci` and require a successful exit. Focused tests and `just check`
   support iteration and cannot replace this gate, even for one-line CI fixes.

Use the repository's pinned [research-repo-tools](https://pypi.org/project/research-repo-tools/)
recipes where available. When consumer policy explicitly adopted RRT offline
preflight for this acquisition before collection, follow
[verified benchmark payload review](references/benchmark-review.md) to combine
preflight of the single raw payload with local review of every sibling.

Require a complete review result. Authentication failures, missing completion,
unreviewed files, interruptions and paid-consent requests leave the gate open.
Accept incremental or reused results only when retained evidence establishes
review of the final content and scope. Identify reused results in the report.
Follow the [paid-review rules](#preserve-paid-review-consent) on every pass.

## Verify retained coverage

Where available, run `just review-coverage <base>` after staging or committing
and before pushing. Check upstream freshness separately. This offline check
compares the local base and final files with retained review evidence. It
cannot establish a completed review, resolve findings or clear a consent stop.
Hold the push for any uncovered paths, even after a zero-finding reuse.

For moves, rely on the repository's coverage checker. A fresh destination
review can cover a verified one-to-one Git rename when the checker binds both
paths, modes and contents. Never infer coverage from a matching filename or
manually credit a missing source. Require explicit evidence for unpaired
deletions and ambiguous moves.

If an included review returns stale reuse, verify the intended upstream tip
and outgoing diff again. For `origin/main`, use `just review main` only if
local `main` resolves to that same fresh commit and the selected changes
are identical. An explicit local base skips RRT's remote check. Use
`just review-uncommitted` only when HEAD is the intended base and the entire
change is uncommitted. Require evidence for every remaining path. If coverage
is still missing, wait for included capacity. Keep billing settings unchanged
and stop immediately on a consent request, including during recovery.

## Fix and repeat

Verify each finding against the code. For moved or missing paths apply the
[reviewed-tree and target checks](../review-graph/references/pr-feedback.md#findings-on-renamed-or-deleted-paths).
Batch valid fixes within scope, preserve regression inputs and assertions,
and explain rejected findings. Respect a review-only request by reporting
needed fixes and leaving the gate open.

If the content or base changes, cancel running CI and security checks.
Cancel a running review unless it covers a fixed snapshot whose remaining
findings can guide the batch. Use those findings as feedback only.
After corrections, run focused regressions, refresh applicable platform checks,
then repeat all three gates on the stable batch. Compare the final selection
and base with the inputs to each gate. Repeat until all three pass on the
same content or a concrete blocker remains.

If a command is missing, a service is unavailable, progress needs a human
decision or a failure persists without a viable fix, finish independent
checks on stable content. Report the blocker and what would unblock it.
Never count a pending, skipped, failed or stale gate as passing.

## Preserve paid-review consent

Follow the shared [CodeRabbit paid-review rules](../../AGENTS.md#coderabbit-paid-review-consent).
Start without `--use-credits`. Stop on `action_required` or
`awaiting_confirmation`. Never purchase a review.
Do not add `--fresh` or `--gate` merely to bypass reuse or missing evidence.
Report the provider's actual scope and quote, including unknown terms, and
leave paid execution to the maintainer as required by the shared policy.
While review is blocked, complete independent CI and security work if the
outgoing diff is stable and no edits are pending. Hold the push until review completes.

## Report the result

Return **passed** only when all three gates cover the same final changes
and valid findings are resolved. Otherwise return **blocked**. Include the
repository, branch, base and tip, checked commit or working-tree identity,
commands and outcomes, fixes, rejected findings with reasons and remaining gaps.
Distinguish cross-target checks from native jobs. An authorized
[PR workflow](../pr-through-merge/SKILL.md) can use this report after verifying
that the exact content and base still match.
