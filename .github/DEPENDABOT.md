# Dependabot approval rollout

The [approval job](workflows/dependabot-auto-merge.yml) pins the shared workflow
to the commit for the RRT release selected in [dependency-sources.toml](../dependency-sources.toml).
The initial rollout included shared-tools PR #54; its prerequisite pilot
[PR #52](https://github.com/acgetchell/research-repo-tools/pull/52) merged on
September 26, 2026.

The `supplier-workflows` entry in [pyproject.toml](../pyproject.toml) assigns
this job to RRT. Verify the current pin with `just shared-python-workflows-check`.
If routine maintenance encounters a workflow change, review
`just shared-python-plan` and the upstream workflow, then run
`just shared-python-update auto PLAN_ID` with the printed ID. See the
[upgrade guide](../docs/shared-tooling.md#python-authority-and-upgrades)
for exact-version adoption.

## Contract

The trusted `main` caller uses `pull_request_target` and `GITHUB_TOKEN`, with
write permissions confined to its approval job. It never checks out PR code,
executes PR scripts, or forwards personal tokens. The shared workflow verifies
same-repository Dependabot identity, signed commits, current head, metadata,
complete changed-file lists, and effective branch rules before approving.

The caller permits only `pyproject.toml` and `uv.lock` for `uv`, and the exact
three workflow paths for `github_actions`. Review the allowlist when workflows
or composite actions are added or renamed. Added, removed, renamed, or
unexpected files require manual review. Dependency names and version eligibility
belong to `.github/dependabot.yml`: patch, minor, major, grouped, and security
updates are eligible. Python version-update PRs are temporarily paused with
`open-pull-requests-limit: 0` while the hosted uv updater rejects Python 3.15.
The Python security-update group remains configured, but shares that runtime
limitation; the required OSV audit remains available. Manual Python updates use
`just update-python-dependencies`, which selects Homebrew-managed uv and runs the
published `deps update-python --all-projects --adopt-supplier tooling` command.
It updates root development pins, checks for a newer compatible
[research-repo-tools](https://pypi.org/project/research-repo-tools/) release,
and synchronizes the root lock, shared Python 3.15 environment, and Rust channel.
Semgrep and its compatibility overrides belong to the root manifest and lock;
the obsolete separate Python 3.14 scanner project has been removed. Review the manifest, source policy, lock, and `rust-toolchain.toml`,
then run `just ci` and `just security`.
Restore the uv limit to 10 after a hosted update resolves the committed 3.15
lockfile successfully. GitHub Actions updates continue on Mondays with their
seven-day cooldown and existing groups. CodeRabbit remains a separate required
status check.

A verified GitHub base merge is eligible only when its parents form the expected
chain and its changed paths, statuses, and blob IDs match the original Dependabot
update exactly. Dependency conflict resolutions require manual review or a fresh
Dependabot rebase. Approval names the current head; a changed head requires a
fresh approval and stale reviews must be dismissed. Native squash auto-merge
still waits for strict `verify`, `CodeRabbit`, and `Linux portable review`
checks and resolved threads.
The optional approval job must never become an ordinary PR's required check.

`just actions-check` checks every occurrence of `actions/checkout`,
`actions/setup-python` and `astral-sh/setup-uv` for consistent SHAs and version
comments across jobs and workflows. Its scope
matches Dependabot's root GitHub Actions inventory: `.github/workflows`, with no
local composite actions. Dependabot remains the sole routine update path for
this group; `.github/action-updates.toml` declares consistency without selecting
upstream versions or enabling a second updater. A partial update must reconcile
all occurrences before the ordinary required checks can pass. If composites are
introduced, extend the checker inputs and approval file policy together.

## Deploy and verify settings

Merge the caller and CI dispatch change to `main` before rollout. These payloads
record the desired settings, not a live-state claim. Read the live settings
again before applying them; preserve any intervening changes.
`main-ruleset.json` requires one approval, stale review dismissal, resolved
threads, and strict `verify`, `CodeRabbit`, and `Linux portable review` checks,
while preserving the existing deletion, force-push, and bypass policies.

```sh
gh api repos/acgetchell/dotfiles/actions/permissions
gh api repos/acgetchell/dotfiles/actions/permissions/workflow
gh api repos/acgetchell/dotfiles/actions/permissions/selected-actions
gh api repos/acgetchell/dotfiles/rulesets/17625990
gh api repos/acgetchell/dotfiles --jq '{allow_auto_merge,allow_squash_merge}'

gh api --method PUT repos/acgetchell/dotfiles/actions/permissions/selected-actions --input .github/settings/actions-selected.json
gh api --method PUT repos/acgetchell/dotfiles/actions/permissions/workflow --input .github/settings/actions-workflow-permissions.json
gh api --method PUT repos/acgetchell/dotfiles/rulesets/17625990 --input .github/settings/main-ruleset.json
```

Repeat the GETs and also inspect `repos/acgetchell/dotfiles/rules/branches/main`.
Require read-only Actions defaults, approval enabled, selected actions only,
full SHA pinning, the existing action entries plus the two additions, auto-merge
and squash enabled, and the preserved effective main rules. Do not replace the
whole Actions permissions policy to add allowlist entries.

## Hosted acceptance evidence

After deployment, use a new Dependabot PR or a fresh reopen/synchronize event.
Rerunning an old workflow run retains its original revision and cannot prove
that the new caller is deployed. Record evidence here or in issue #85 for each
of `uv` and `github_actions`:

| Evidence | Required record |
|---|---|
| Approval | PR URL, exact head SHA, `github-actions[bot]` review URL and matching `commit_id` |
| Workflow | Successful approval run URL using the deployed caller and pinned reusable workflow |
| Merge | Native squash auto-merge enabled; merge URL only after required checks and threads clear |
| Base update | Verified preserving base merge accepted; dependency-changing base merge rejected |
| Changed head/files | Stale approval dismissed; unexpected paths receive no new approval |
| Default branch | CI run URL with `headSha` equal to the actual merge commit |

A `GITHUB_TOKEN` merge may not trigger push workflows. Dispatch CI with a branch
name and verify its exact SHA:

```sh
gh workflow run ci.yml --ref main
gh run list --workflow ci.yml --event workflow_dispatch --json databaseId,headSha,status,conclusion,url
gh run view RUN_ID --json headSha,status,conclusion,url
```

If `main` advances before dispatch, that run does not validate the earlier merge.
Do not close #85 until both ecosystems and the hosted protections are evidenced.

### Verified rollout: September 28, 2026

The caller was deployed by [PR #86](https://github.com/acgetchell/dotfiles/pull/86)
at `43ea646a2f526c8ba1545bed01b9070a314d0701`. Its ordinary-PR
[CI](https://github.com/acgetchell/dotfiles/actions/runs/36279915632) and
[default-branch CI](https://github.com/acgetchell/dotfiles/actions/runs/36280315217)
passed. Live settings were read again on September 28 (Pacific time):

- Actions defaults remain read-only; Actions approval, native auto-merge, and
  squash merging are enabled.
- Selected actions and full SHA pinning remain enforced. The allowlist matches
  `.github/settings/actions-selected.json`, including the two shared-workflow entries.
- Ruleset `17625990` and the effective `main` rules require one approval, stale
  review dismissal, resolved threads, and strict `verify` and `CodeRabbit`
  checks. The existing administrator bypass remains unchanged; the approval
  job is optional.

The first consumer pilot was
[PR #92](https://github.com/acgetchell/dotfiles/pull/92), a GitHub Actions minor
update of `astral-sh/setup-uv` from 10.1.0 to 10.2.0:

| Evidence | Verified record |
|---|---|
| Head | `9c824763bf7472abb45fc3295bc066c67371451a`, authored by `dependabot[bot]`, committed by `web-flow`, with a verified signature |
| Approval | [Bot review](https://github.com/acgetchell/dotfiles/pull/92#pullrequestreview-5341429584) at 16:08:47 UTC on September 28; `commit_id` matches the head |
| Workflow | [Successful approval run](https://github.com/acgetchell/dotfiles/actions/runs/36448882262); `referenced_workflows` confirms shared SHA `0a02204d4a889dfc97f55286c008397ced05d6ad` |
| Merge gates | [PR CI](https://github.com/acgetchell/dotfiles/actions/runs/36448881588) passed at 16:17:38 UTC; `CodeRabbit` also succeeded |
| Auto-merge | `github-actions[bot]` enabled native `SQUASH` at 16:08:49 UTC and merged at 16:23:45 UTC, after required checks passed |
| Merge commit | [`e656bc4fbfd37e7c0b429b6a02923b9c627b47e3`](https://github.com/acgetchell/dotfiles/commit/e656bc4fbfd37e7c0b429b6a02923b9c627b47e3) |
| Default branch | [Dispatched CI](https://github.com/acgetchell/dotfiles/actions/runs/36516931876) passed on that exact merge SHA on September 29 UTC (September 28 Pacific) |

### Remaining hosted evidence

The September 28 [uv updater run](https://github.com/acgetchell/dotfiles/actions/runs/36449870462)
failed before creating a PR. While updating `nbformat`, Dependabot reported
`tool_version_not_supported`: the repository required uv `==0.12.19`, but the
hosted updater supported `0.12.18`. This is an updater/runtime mismatch; the
approval workflow was not reached. Request a fresh check from the repository's
Dependabot updates page once the hosted image supports the required version.
The failed dynamic run cannot be retried with `gh run rerun`.

A [manual uv check](https://github.com/acgetchell/dotfiles/actions/runs/36526883205)
on September 29 at 05:35 UTC (September 28 Pacific) succeeded against
`abcb359bedc1769cd823e4414df23c6577316ca4`, but created no PR. Every direct
dependency needed no update under the existing seven-day cooldown policy after
the maintainer's dependency refresh. The log still reported hosted uv `0.12.18`;
without an eligible dependency update, this run does not establish that the
required-version mismatch is resolved. It also provides no approval or merge
evidence. Repeat the manual check when an eligible update is available.

Issue #85 remains open until a real dotfiles `uv` PR receives current-head bot
approval and native auto-merge, followed by CI on its actual merge commit.
Hosted evidence is also still needed for a preserving base merge, rejection of
a dependency-changing base merge or unexpected file, and dismissal of stale
approval after a changed head. PR #92 had a single commit and does not establish
those mutation cases. Keep generic regression tests in `research-repo-tools`;
the four local consumer tests cover the caller and repository policy only.

## Retired credential

The September 28 inventory confirmed that the deployed caller uses no personal
token, the repository Actions and Dependabot secret stores are empty, and no
repository environments exist. `CODERABBIT_REVIEW_TOKEN` is therefore already
absent from the applicable dotfiles stores. No credential deletion or revocation
was needed during this verification. Credentials belonging to other repositories
are outside this retirement; CodeRabbit remains a required status check.
