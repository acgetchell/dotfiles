# Verified benchmark payload review

Use the consumer's pinned RRT and its [large payload procedure](https://github.com/acgetchell/research-repo-tools/blob/v0.3.8/docs/REUSING_BENCHMARKS.md#reviewing-a-large-archived-payload).
Confirm the pre-acquisition consumer policy covers this run. Run the documented
offline candidate preflight against the clean preparation commit, original
owner handoff, and independently trusted acquisition and publication digests.
Derive the one raw path from the verified publication receipt's archive and
run identity. Stop if preflight fails.

Record the preparation SHA, base ref, base tip and unique merge base before
starting the local review. Use the supplier's staged inventory comparisons to
verify every sibling matches the preparation and the raw path matches the base.
Materialized siblings must have the exact staged bytes, including line endings,
and the staged executable bit on POSIX. A checkout filter that changes a sibling's
bytes requires a fresh byte-preserving projection or a full local review.
Use full local review for a symbolic link on either side of a changed path,
including a deleted link or one replaced by a regular file. Each materialized
sibling in a benchmark review must be a regular file.
Stop at those staged inventory checks in the supplier's example. Use the helper
below in place of its `just review` line. Retain the receipt and review log
before removing the review worktree.
Use a review worktree only where the consumer's local worktree policy permits
it. If that setup is unavailable, use full local review or hold the push.
If candidate preflight rejects a submodule anywhere in the index or HEAD,
including an unchanged submodule, use a supported full-review path or hold the push.
RRT exports the entire preparation commit during offline preflight.
A symbolic link anywhere in that commit, including an unchanged link, requires ordinary full local review.

Before contacting the provider, RRT observes the materialized index paths,
non-ignored untracked files and applicable instruction files. Its default budget is
64 MiB per file and 256 MiB total. Unchanged files inherited from the merge base
count, including earlier raw benchmark runs still present in the review tree.
If the inventory exceeds either limit, hold the push until a supported review
can cover it. Keep every sibling in scope. A rejected observation produces no receipt.

Keep the review tree exclusive and its comparison branch stable for the whole invocation.
The helper compares staged content, modes and branch identities before and after review.
Worktree timestamps also expose ordinary file edits reverted during the run. A Git stat-cache refresh is allowed.
The provider reports the reviewed paths;
it does not attest the uploaded bytes or freeze a shared checkout.
Run the helper below once in the trusted pinned tooling environment. It runs
the consumer's normal `just review` against the named base branch on the verified staged selection.
It checks the full base tip and available branch reflogs in both checkouts before and after the review
and captures the terminal result and exit status directly. Preserve its stderr as
the review log. The review timeout defaults to 30 minutes. Set
`--review-timeout SECONDS` to change it. A timeout retains available diagnostics
and produces no success receipt. Check the provider status before retrying.
On a consent request, follow the existing paid-review rules
and hold this gate. A separately resumed review cannot produce this helper's
receipt. Wait for included capacity and rerun the helper on the same verified
inputs, or use the ordinary full-diff review path with the required consent.
Resolve findings under the normal gate.

The benchmark receipt requires a fresh terminal result for the staged siblings.
A cached result supplies no independent evidence of the bytes reviewed in the earlier invocation.

Choose an absolute evidence directory outside both the preparation and review
worktrees so creating the output files preserves both clean-checkout checks.
Set `tooling_python` to the absolute Python executable in a trusted, already
installed environment outside both worktrees with the consumer's pinned RRT. Set `SKILLS_ROOT`
to the trusted installed skills directory. The helper still invokes the
consumer's own review recipe in its review worktree. Prepend the tooling
interpreter's directory to `PATH` so the helper finds the pinned `just`.
Prepare the consumer recipe's dependencies before starting the helper. For a
uv-based recipe, set `UV_PROJECT_ENVIRONMENT` to a dedicated absolute path
outside both worktrees and sync the recipe's locked dependency group there.
This keeps first-run environment creation from changing a directory timestamp
that the helper records for a staged deletion.

```sh
checkout=$(git rev-parse --show-toplevel)  # Run from the preparation checkout.
: "${evidence_dir:?Set evidence_dir to an absolute directory outside both worktrees}"
"$tooling_python" -I - "$evidence_dir" "$checkout" "$review_tree" <<'PY' || exit 1
import sys
from pathlib import Path

evidence, preparation, review = map(Path, sys.argv[1:])
if not evidence.is_absolute() or any(evidence.resolve().is_relative_to(root.resolve()) for root in (preparation, review)):
    raise SystemExit("Choose an absolute evidence directory outside both worktrees.")
PY
mkdir -p "$evidence_dir"
run_dir=$(mktemp -d "$evidence_dir/review.XXXXXXXX")
receipt="$run_dir/receipt.json"
review_log="$run_dir/review.log"
PATH="${tooling_python%/*}:$PATH" "$tooling_python" -I "$SKILLS_ROOT/local-validation/scripts/benchmark_review.py" \
  --checkout "$checkout" --preparation "$preparation_commit" --owner "$owner" \
  --acquisition-sha256 "$acquisition_sha256" --publication-sha256 "$publication_sha256" \
  --review-tree "$review_tree" --base "$base_ref" --base-tip "$base_tip" \
  >"$receipt" 2>"$review_log"
```

The helper checks preflight, staged paths, bytes and the base ref in both the preparation checkout
and review tree before and after review. Its receipt binds that invocation to the original comparison. A moved base, changed input, skipped
manifest or report, or missing completion blocks the push. Rerun full-tree
security, CI and required scientific checks on the complete preparation.

For a Gitleaks finding in an acquired Criterion run, keep the original payload
and policy intact. Starting with version 0.3.8, RRT checks matching Tukey statistics against the run
and its evidence. Follow the [acquisition recovery procedure](https://github.com/acgetchell/research-repo-tools/blob/v0.3.8/docs/RUNNING_CHECKS.md#recovering-an-acquired-benchmark-release)
to compare redacted reports with and without `--include-verified-tukey`.
An unresolved finding or scanner error still blocks the push.
