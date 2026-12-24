"""Read a checkout's pinned Rust channel before building its dependencies."""

import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class RustToolchain:
    """The stable checkout channel and its requested rustup install options."""

    channel: str
    install_options: tuple[str, ...]


def checkout_toolchain(checkout: Path) -> RustToolchain:
    """Read the checkout pin and preserve the install options supported by rustup."""
    with (checkout / "rust-toolchain.toml").open("rb") as source:
        toolchain = tomllib.load(source).get("toolchain")
    if not isinstance(toolchain, dict) or not isinstance(channel := toolchain.get("channel"), str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", channel):
        msg = "rust-toolchain.toml requires an exact X.Y.Z toolchain.channel"
        raise ValueError(msg)
    options = []
    if "profile" in toolchain:
        profile = toolchain["profile"]
        if profile not in ("minimal", "default", "complete"):
            msg = "Invalid toolchain.profile in rust-toolchain.toml"
            raise ValueError(msg)
        options.append(f"--profile={profile}")
    for field, option in (("components", "--component"), ("targets", "--target")):
        names = toolchain.get(field, [])
        if not isinstance(names, list) or any(not isinstance(name, str) or not name for name in names):
            raise ValueError(f"toolchain.{field} must be a list of nonempty strings")
        options.extend(f"{option}={name}" for name in names)
    return RustToolchain(channel, tuple(options))


def pinned_rust_version(checkout: Path) -> str:
    """Return the exact stable compiler version selected by the checkout."""
    return checkout_toolchain(checkout).channel


if __name__ == "__main__" and sys.argv[1:] != ["--probe-tomllib"]:
    try:
        print(pinned_rust_version(Path(__file__).resolve().parents[1]))
    except (OSError, ValueError) as error:
        sys.exit(f"Cannot read managed Rust pin: {error}")
