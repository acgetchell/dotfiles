"""Read a checkout's pinned Rust channel before building its dependencies."""

import re
import sys
import tomllib
from pathlib import Path


def pinned_rust_version(checkout: Path) -> str:
    """Return the exact stable compiler version selected by the checkout."""
    with (checkout / "rust-toolchain.toml").open("rb") as source:
        toolchain = tomllib.load(source).get("toolchain")
    channel = toolchain.get("channel") if isinstance(toolchain, dict) else None
    if not isinstance(channel, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", channel):
        msg = "rust-toolchain.toml requires an exact X.Y.Z toolchain.channel"
        raise ValueError(msg)
    return channel


if __name__ == "__main__":
    try:
        print(pinned_rust_version(Path(__file__).resolve().parents[1]))
    except (OSError, ValueError) as error:
        sys.exit(f"Cannot read managed Rust pin: {error}")
