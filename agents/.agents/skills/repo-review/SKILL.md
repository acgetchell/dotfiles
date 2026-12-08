---
name: repo-review
description: "Review the current branch or the whole repository through review-graph. Use a focused skill for a single contract."
---

# Repo Review

Read [review-graph](../review-graph/SKILL.md) and run its selected profile once.
Pass through the request, authorization, scope, base, exclusions, deadline and
isolation preference. Preserve its repair budget, stop reason and native result.

Default to the current branch, including local changes. “Review this repo”,
“the entire repo” and similar requests for the codebase select whole-repository
baseline scope. “Review the changes in this repo” selects branch scope.
Before dispatch, report the mode, base, selected path count and omitted
implementation. Distinguish specialist inspection, manifest review and tests.

## Behavioral Equivalence

Cover every applicable leaf skill on one capture, then validate and synthesize
its accepted results. Parallelism, evidence reuse and coordinator fallback must
preserve findings, coverage, validation attribution and completion status.

Routine delivery reports fixes, affected verification and pending CI. Explicit
[certification](../review-graph/references/run-profiles.md) requires a verified
`RepositoryReviewProof`. Consult the evidence specification on verifier
rejection. Missing evidence stays blocked under the [typed outcome contract](../review-graph/references/typed-results.md).
