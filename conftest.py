"""Isolate test processes and remove their temporary files at teardown."""

import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from scripts.test_support_git import clear_git_locations

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    """Give pytest, its workers and their children a private temporary root through teardown."""
    directory = tempfile.TemporaryDirectory(prefix="df-")
    config.add_cleanup(directory.cleanup)
    environment = pytest.MonkeyPatch()
    config.add_cleanup(environment.undo)
    # Only tests that explicitly opt in may redirect writes or simulate host failures.
    for name in (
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
    ):
        environment.delenv(name, raising=False)
    environment.setattr(tempfile, "tempdir", directory.name)
    # Keep absolute fixture names short in captured dispatches. Respect xdist
    # worker directories and any explicit --basetemp supplied by the caller.
    if config.option.basetemp is None:
        environment.setattr(config.option, "basetemp", str(Path(directory.name) / "cases"))
    for name in ("TMPDIR", "TEMP", "TMP"):
        environment.setenv(name, directory.name)


@pytest.fixture(scope="session", autouse=True)
def isolated_git_config() -> Iterator[None]:
    """Use fixture-local Git settings throughout a test session and its children."""
    with pytest.MonkeyPatch.context() as environment:
        clear_git_locations(environment)
        environment.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        environment.setenv("GIT_CONFIG_NOSYSTEM", "1")
        environment.setenv("GIT_CONFIG_COUNT", "0")
        environment.delenv("GIT_CONFIG_PARAMETERS", raising=False)
        yield
