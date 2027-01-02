"""Simulate an incompatible helper update during a frozen session."""


def check_helper_compatibility() -> None:
    """Fail if recovery consults the live helper instead of the retained one."""
    msg = "updated live helper contract"
    raise ValueError(msg)
