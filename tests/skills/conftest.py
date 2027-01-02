"""Let repository tests import the same standalone scripts that installed skills run."""

import pytest


def pytest_configure(config: pytest.Config) -> None:
    """Expose the runtime modules without copying them into the regression suites."""
    skills = config.rootpath / "agents/.agents/skills"
    environment = pytest.MonkeyPatch()
    config.add_cleanup(environment.undo)
    for scripts in sorted(skills.glob("*/scripts")):
        if any(scripts.glob("*.py")):
            environment.syspath_prepend(scripts)
