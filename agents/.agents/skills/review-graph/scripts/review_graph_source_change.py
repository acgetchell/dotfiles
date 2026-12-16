"""Observe external content changes without modifying their capture evidence."""

import shutil
import subprocess
from pathlib import Path
from typing import Any

from capture_scope import _scope_data
from research_repo_tools.process import format_exception_diagnostics
from review_graph_results import EvaluationBoundaryError, RejectionKind
from review_graph_reuse import ReviewSourceSnapshot, source_snapshot


def verify_live_snapshot(expected: ReviewSourceSnapshot) -> dict[str, object]:
    """Check all bound source identities even when only a transition snapshot is available."""
    expected.verify()
    git = shutil.which("git")
    if git is None:
        msg = "external source continuation requires Git for a live capture"
        raise ValueError(msg)
    try:
        current = _scope_data(git, Path(expected.repository_root), expected.capture_mode, expected.base_ref, expected.requested_paths)
    except (RuntimeError, subprocess.SubprocessError) as error:
        msg = f"live source capture failed during external reconciliation; recapture the actual state: {format_exception_diagnostics(error)}"
        raise EvaluationBoundaryError(RejectionKind.STALE_CAPTURE, msg) from error
    if source_snapshot(current) != expected:
        msg = "source changed during external reconciliation; retain the attempts and recapture the actual state"
        raise EvaluationBoundaryError(RejectionKind.STALE_CAPTURE, msg)
    return current


def verify_live_source(capture: dict[str, Any]) -> None:
    """Reject edits and stale routing data before publishing a continuation."""
    current = verify_live_snapshot(source_snapshot(capture))
    if current["captured_path_line_bounds"] != capture.get("captured_path_line_bounds") or current.get("captured_python_example_paths", []) != capture.get(
        "captured_python_example_paths", []
    ):
        msg = "source changed during external reconciliation; retain the attempts and recapture the actual state"
        raise EvaluationBoundaryError(RejectionKind.STALE_CAPTURE, msg)
