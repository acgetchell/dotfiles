"""Small Python stand-ins for programs invoked by the POSIX provisioning tests."""

import sys
from pathlib import Path


def tool_bytes(body: str) -> bytes:
    """Run with the provisioned interpreter, ignoring user packages and Python environment overrides."""
    return f"#!{Path(sys.executable).resolve()} -IS\nimport os, sys\nfrom pathlib import Path\nargs = sys.argv[1:]\n{body}\n".encode()


def executable(path: Path, body: str) -> None:
    """Install a fixture tool at an explicit path."""
    path.write_bytes(tool_bytes(body))
    path.chmod(0o700)


def rustup_installer() -> bytes:
    """Install rustc and its bundled Cargo and record the invocation for pytest."""
    return tool_bytes(
        """import json
home = Path(os.environ["CARGO_HOME"])
if marker := os.environ.get("REPAIR_MARKER"):
    Path(marker).write_text(json.dumps([args, str(home), os.environ.get("RUSTUP_HOME")]))
tools = home / "bin"
tools.mkdir(parents=True, exist_ok=True)
pin = args[5]
cargo = "1.85.0" if pin == "1.85.1" else pin
for name in ("rustc", "cargo", "rustup"):
    output = ("rustc " + pin if name == "rustc" else "cargo " + cargo) + " (fixture)"
    path = tools / name
    path.write_text(f"#!{sys.executable} -IS\\nprint({output!r})\\n")
    path.chmod(0o700)"""
    )
