"""Reject ambiguous transition variants at the retained-document boundary."""

from dataclasses import asdict, replace
from typing import Any

import pytest
from review_graph_reuse import (
    SNAPSHOT_FORMAT,
    CaptureMode,
    ReviewSourceSnapshot,
    StagedIndexSnapshot,
    metadata_transition,
    regular_file_fingerprint,
    snapshot_fingerprint,
    source_snapshot,
)
from test_support_review_graph_integrity import fixture_digest


def _metadata_change() -> dict[str, Any]:
    """Build a pair of self-consistent snapshots for a Git metadata transition."""
    before = ReviewSourceSnapshot(
        SNAPSHOT_FORMAT, "/fixture", CaptureMode.BASELINE, "head", "main", None, None, (), (), "a" * 64, "b" * 64, "c" * 64, (), (), ()
    )
    after = replace(before, index_fingerprint="d" * 64)
    return {"before": asdict(before), "after": asdict(after)}


def test_snapshot_edits_recompute_identity_and_restore_requires_the_original_digest() -> None:
    raw = _metadata_change()["before"]
    before = source_snapshot(raw)
    after = replace(before, branch="review")
    assert after.repository_state_fingerprint != before.repository_state_fingerprint
    assert source_snapshot(asdict(after)) == after
    with pytest.raises(ValueError, match="repository fingerprint"):
        source_snapshot({**raw, "branch": "review"})
    with pytest.raises(ValueError, match="scope requires"):
        replace(before, captured_scope_paths=("missing.py",))
    assert asdict(before) == raw


@pytest.mark.parametrize(
    "extra", [{"repair_paths": []}, {"repair_attribution": "Agent edited content"}, {"staging_attribution": "Staged a repair"}, {"unknown": True}]
)
def test_metadata_parser_does_not_discard_unowned_evidence(extra: dict[str, Any]) -> None:
    raw = _metadata_change()
    assert metadata_transition(raw).before.index_fingerprint == "c" * 64
    with pytest.raises(ValueError, match="transition"):
        metadata_transition({**raw, **extra})


def test_regular_identity_rejects_nul_path() -> None:
    with pytest.raises(ValueError, match="repository path"):
        regular_file_fingerprint("source\0.py", b"source")


def test_source_snapshot_cannot_restore_an_unknown_mode_or_relabel_a_retained_index() -> None:
    before = _metadata_change()["before"]
    with pytest.raises(ValueError, match="CaptureMode"):
        source_snapshot({**before, "capture_mode": "custom"})
    manifest = {
        **before,
        "capture_mode": "staged",
        "index_fingerprint": fixture_digest(b"").removeprefix("sha256:"),
        "repository_selection_paths": [],
        "staged_index_base64": "",
    }
    staged = source_snapshot({**manifest, "repository_state_fingerprint": snapshot_fingerprint(manifest)})
    assert isinstance(staged, StagedIndexSnapshot)
    staged.verify()
    assert staged.capture_mode is CaptureMode.STAGED
    with pytest.raises(ValueError, match="retained index requires a staged selection"):
        replace(staged, capture_mode=CaptureMode.WORKTREE)


def test_saved_capture_cannot_claim_scope_without_a_path_identity() -> None:
    raw = _metadata_change()
    raw["before"]["captured_scope_paths"] = ["unobserved.py"]
    raw["before"]["repository_state_fingerprint"] = snapshot_fingerprint(raw["before"])
    with pytest.raises(ValueError, match="scope requires"):
        metadata_transition(raw)


@pytest.mark.parametrize("changed_path", ["linked/tool.py", "src/tool.py"])
def test_post_handoff_respects_captured_symlink_traversal(changed_path: str) -> None:
    linked_path = "linked/tool.py"
    paths = [linked_path, "src/tool.py"]
    raw = _metadata_change()
    for phase in ("before", "after"):
        identities = {path: regular_file_fingerprint(path, b"old") for path in paths}
        if phase == "after":
            identities[changed_path] = regular_file_fingerprint(changed_path, b"new")
        manifest = {
            **raw[phase],
            "captured_scope_paths": paths,
            "repository_selection_paths": paths,
            "repository_symlink_paths": [linked_path],
            "repository_path_fingerprints": identities,
        }
        raw[phase] = {**manifest, "repository_state_fingerprint": snapshot_fingerprint(manifest)}
    request = {
        **raw,
        "verification_request": "Verify the fix",
        "post_handoff_changes": "Updated the tool",
        "staging_attribution": "Staged the fix",
        "maintainer_reported_ci": None,
    }
    if changed_path == linked_path:
        with pytest.raises(ValueError, match=r"changes through symlinks: linked/tool\.py"):
            metadata_transition(request)
    else:
        assert metadata_transition(request).after.repository_symlink_paths == (linked_path,)
