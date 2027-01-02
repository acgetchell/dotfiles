"""Explicitly selected pytest cases and collection hook for the policy suite."""

import json
import os
import subprocess
import sys
import tempfile
from importlib import import_module
from pathlib import Path

import pytest


def pytest_collection_finish(session: pytest.Session) -> None:
    """Record the actual pytest selection at the end of collection."""
    unexpected = [name for name in sys.modules if name.startswith("test_review_graph_") and name != "test_review_graph_contracts"]
    items = [(str(item.path), item.name) for item in session.items]
    Path(os.environ["COLLECTION_REPORT"]).write_text(json.dumps([unexpected, items]))


def test_regression(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the actual early gate with a failing budget."""
    monkeypatch.syspath_prepend(os.environ["GRAPH_SCRIPTS"])
    monkeypatch.syspath_prepend(str(Path(os.environ["GRAPH_SCRIPTS"]).parents[4] / "tests/skills/review-graph"))
    contracts = import_module("test_review_graph_contracts")
    monkeypatch.setattr(contracts, "ORDINARY_PROMPT_WORD_BUDGET", 0)
    contracts.test_ordinary_validator_and_all_surface_prompt_budgets()


@pytest.mark.parametrize("case", range(8))
def test_case(case: int) -> None:
    """Leave one worker marker before the assertion."""
    Path(__file__).with_name(f"executed-{case}").write_text(os.environ["PYTEST_XDIST_WORKER"])
    assert case != 3, "intentional parallel regression"  # noqa: S101 - nested pytest case


_INHERITED_CONTROLS = {
    "REVIEW_GRAPH_USAGE_LEDGER",
    "CHILD_PID",
    "REPAIR_MARKER",
    "BLOCK_NETWORK",
    "FAKE_LIBC",
    "PLUGIN_CHECK_EXIT_CODE",
    "FAIL_COMMAND",
    "MUTATE_SOURCE",
    "FORBID_INSTALL",
    "OVERRIDE_PATH",
}


def test_scratch() -> None:
    """Report both directories before optional failure and teardown."""
    assert _INHERITED_CONTROLS.isdisjoint(os.environ)  # noqa: S101 - nested pytest case
    local = tempfile.mkdtemp(prefix="review-graph-control-")
    child = subprocess.check_output([sys.executable, __file__], text=True, timeout=10).strip()  # noqa: S603 - local child
    assert Path(local).is_dir()  # noqa: S101 - nested pytest case
    assert Path(child).is_dir()  # noqa: S101 - nested pytest case
    Path(__file__).with_suffix(".json").write_bytes(json.dumps([local, child]).encode())
    assert os.environ["SCRATCH_FAILURE"] == "0"  # noqa: S101 - intentional pytest failure


if __name__ == "__main__":
    if not _INHERITED_CONTROLS.isdisjoint(os.environ):
        msg = "unexpected inherited test controls"
        raise SystemExit(msg)
    print(tempfile.mkdtemp())
