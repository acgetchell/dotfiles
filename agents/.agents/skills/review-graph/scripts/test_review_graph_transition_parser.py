"""Reject ambiguous transition variants at the retained-document boundary."""

from dataclasses import asdict, replace
from typing import Any

import pytest
from review_graph_reuse import SNAPSHOT_FORMAT, ReviewSourceSnapshot, metadata_transition, regular_file_fingerprint, source_snapshot


def _metadata_change() -> dict[str, Any]:
    """Build a pair of self-consistent snapshots for a Git metadata transition."""
    before = ReviewSourceSnapshot(SNAPSHOT_FORMAT, "/fixture", "baseline", "head", "main", None, None, (), (), "a" * 64, "b" * 64, "", "c" * 64, (), ())
    before = replace(before, repository_state_fingerprint=before.computed_fingerprint())
    after = replace(before, index_fingerprint="d" * 64)
    after = replace(after, repository_state_fingerprint=after.computed_fingerprint())
    return {"before": asdict(before), "after": asdict(after)}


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


def test_saved_capture_cannot_claim_scope_without_a_path_identity() -> None:
    raw = _metadata_change()
    before = replace(source_snapshot(raw["before"]), captured_scope_paths=("unobserved.py",))
    raw["before"] = asdict(replace(before, repository_state_fingerprint=before.computed_fingerprint()))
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
        snapshot = source_snapshot(
            {
                **raw[phase],
                "captured_scope_paths": paths,
                "repository_selection_paths": paths,
                "repository_symlink_paths": [linked_path],
                "repository_path_fingerprints": identities,
            }
        )
        raw[phase] = asdict(replace(snapshot, repository_state_fingerprint=snapshot.computed_fingerprint()))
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
