"""Unchanged test doubles that select the previous child verification argument."""


def inject_failure(argv: list[str]) -> None:
    """Model the stale verification failure injector."""
    if any("fixture_dependency" in token for token in argv):
        msg = "verification failed"
        raise RuntimeError(msg)


def record(command: list[str], calls: list[list[str]]) -> None:
    """Model a recorder expecting the previous exact command argument."""
    if "import fixture_dependency" in command:
        calls.append(command)


def unrelated(label: str) -> bool:
    """The same words in a diagnostic or label are unrelated to process selection."""
    return "fixture_dependency" in label or label == "import fixture_dependency"
