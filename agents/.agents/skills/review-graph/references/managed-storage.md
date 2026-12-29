# Managed Review Storage

Use one private run for routine reviews and for formal proof. From the physical
checkout root, [select and probe the review interpreter](python-environment.md#select-the-review-interpreter).
Keep the same RRT home throughout the run. Start once in that shell.

```sh
REVIEW_STORE="$GRAPH_SCRIPTS/review_graph_store.py"
REVIEW_LEASE="$("$REVIEW_PYTHON" -E -s "$REVIEW_STORE" start --repo "$PWD")" || exit 1
REVIEW_PROOF="${REVIEW_LEASE%/lease/*}/proof"
```

Save the proof path, original interpreter and script paths, pins and RRT
home with your private resume instructions. Keep the returned lease
receipt path private and use it only for this acquisition. RRT uses
`$RESEARCH_REPO_TOOLS_HOME/review-runs`, defaulting to
`$HOME/.cache/research-repo-tools/review-runs`. Each run starts with an
exclusive directory lease. Keep the capture, operator choices, frozen runtime,
journal, dispatches and every continuation under `$REVIEW_PROOF`.
Use its existing `validation` child for logs and required private outputs.
Reserve `validation/uv-cache` and `validation/xdg-cache` for disposable
starter caches. Keep all evidence and resume inputs outside these two
directories. The store pins both directories by device and inode. Follow
[cache recovery](validation-preflight.md#existing-outputs) if their contents
block preflight. Preserve the directories themselves through completion.
Never grant the entire proof directory to a validator.

For disposable Cargo products prefer the project's ignored `target/` when
the gate permits it. Inspect the recipe, tracked ignore rule, existing tree
and exclusive access first. Include `{"path": "target", "kind": "build"}`
in the starter's `ignored_outputs` to set `CARGO_TARGET_DIR` explicitly.
Use general planning for required isolation or narrower grants. Keep evidence
out of project clean paths. Wait until validators finish and consume any
needed products before cleaning them.

## Before An Authorized Commit

Decide how to handle the run while HEAD still matches its starting commit.
If paused, resume first. If the review is complete, finish it before committing.
To continue the same run across one explicitly authorized commit, keep the
lease through the [commit handoff](state-transitions.md#authorized-commit-and-native-ci-handoff).

1. Stop workers and check handoff eligibility before committing. Staged
   comparisons require replanning. Capture immediately before and after the
   commit. The checkout must end clean on a named branch with one direct
   child of the original HEAD and the same reviewed content.
2. Run `resume-after-authorized-commit` with a fresh `artifact_store` under
   `$REVIEW_PROOF`. Save its returned `lifecycle_input_path` as
   `HANDOFF_LIFECYCLE` and keep the adjacent `commit-history` intact.
3. Add `--handoff "$HANDOFF_LIFECYCLE"` to the first `pause` or `finish`
   below. The store verifies the authorization, history and live child
   commit, then remembers the path for subsequent checks.

## Pause, Resume And Close

Keep the lease while anyone writes, reads, reuses or hands off evidence.
After all workers and readers stop, pause for later follow-up. If a commit
is imminent, follow the [commit steps](#before-an-authorized-commit) first.

```sh
"$REVIEW_PYTHON" -E -s "$REVIEW_STORE" pause --lease "$REVIEW_LEASE" --quiescent
```

Before using saved files again, restore the saved environment, including
`REVIEW_PYTHON`, `REVIEW_STORE` and `REVIEW_PROOF`. Reacquire the lease
from the same checkout without selecting a newer helper. Each resume returns a
fresh receipt. Resume from the last accepted lifecycle.

```sh
REVIEW_LEASE="$("$REVIEW_PYTHON" -E -s "$REVIEW_STORE" resume --proof "$REVIEW_PROOF")" || exit 1
```

Stop on a changed checkout, unexpected HEAD, directory identity change or
busy lease. Never break a lease or substitute another proof path.
If acquisition stopped before issuing a receipt, retry `resume`. Under the
store lock it can reuse an empty private lease on an unfinished run. Any
entry in the lease keeps it busy. Never remove entries to force recovery.
If synchronization fails after the receipt is issued, keep the diagnostic
private. Resolve the storage error, stop all users and run the same helper
with the reported `pause` arguments. Save the proof path it returns and
resume from that path.

If HEAD changed while paused, `resume` can accept
`--handoff "$HANDOFF_LIFECYCLE"` only for an existing verified transition
from the original HEAD to the current child under this proof. Without a
matching handoff, leave the paused evidence untouched and report the
blocker. Never create a handoff without the lease or reset HEAD to resume.
Use a separate authorized run for further work at the new HEAD.

If HEAD moves again after you resume a verified handoff, stop all users and
run `pause` with the current receipt and `--quiescent`, omitting `--handoff`.
This releases only the lease. It preserves the proof and caches and leaves
the run ineligible for cleanup. If already paused, the lease is released.
Neither `resume` nor `finish` accepts a second commit.

After the final handoff, with the lease held and no remaining users,
close the run permanently.

```sh
"$REVIEW_PYTHON" -E -s "$REVIEW_STORE" finish --lease "$REVIEW_LEASE" --quiescent
```

Finish empties only the two pinned starter caches without following links.
It publishes `finished.json` and releases the lease. Pause keeps both
caches intact. Preview from
dotfiles with `just clean --dry-run` or use
`uv run --locked research-repo-tools clean --dry-run`. Review the entire
preview because this command also covers other cleanup categories.
Only closed runs whose checkout HEAD has moved are eligible. RRT rechecks
the lease, ownership, checkout and file inventory before removal. Active,
paused, current and unsafe runs stay in place. Review cleanup only considers
the managed store. Leave older temporary runs alone.
