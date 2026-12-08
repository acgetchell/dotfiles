# Verified benchmark payload review

Use the consumer's pinned RRT and its [large payload procedure](https://github.com/acgetchell/research-repo-tools/blob/v0.3.6/docs/REUSING_BENCHMARKS.md#reviewing-a-large-archived-payload).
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
Use full local review for a changed symbolic link. The benchmark projection
requires each materialized sibling to be a regular file.
Stop at those staged inventory checks in the supplier's example. Use the helper
below in place of its `just review` line. Retain the receipt and review log
before removing the review worktree.
Use a review worktree only where the consumer's local worktree policy permits
it. If that setup is unavailable, use full local review or hold the push.
RRT 0.3.6 rejects submodules anywhere in the index or HEAD during its own
preflight, including unchanged submodules. Such a checkout requires another
supported full-review path or the push must wait.
Keep the review tree exclusive and its comparison branch stable for the whole invocation. The helper checks
file and index change timestamps as well as Git identities to catch ordinary
edits that are reverted during review. The provider reports the reviewed paths;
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
installed environment outside both worktrees with RRT 0.3.6. Set `SKILLS_ROOT`
to the trusted installed skills directory. The helper still invokes the
consumer's own review recipe in its review worktree.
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
"$tooling_python" -I "$SKILLS_ROOT/pr-push-gate/scripts/benchmark_review.py" \
  --checkout "$checkout" --preparation "$preparation_commit" --owner "$owner" \
  --acquisition-sha256 "$acquisition_sha256" --publication-sha256 "$publication_sha256" \
  --review-tree "$review_tree" --base "$base_ref" --base-tip "$base_tip" \
  >"$receipt" 2>"$review_log"
```

The helper checks preflight, staged paths, bytes and the base ref in both the preparation checkout
and review tree before and after review. Its receipt binds that invocation to the original comparison. A moved base, changed input, skipped
manifest or report, or missing completion blocks the push. Rerun full-tree
security, CI and required scientific checks on the complete preparation.
