"""Keep disposable Git repositories independent of the developer's configuration."""

import os
from typing import TYPE_CHECKING

import pytest
from scripts.test_support_git import clear_git_locations

if TYPE_CHECKING:
    from collections.abc import Iterator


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
