"""Replay the Rust file-header policy with Git, offline Clippy and a repository checker."""

import shutil
import subprocess
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

HEADER = b"#![forbid(unsafe_code)]"


def test_file_conventions(tmp_path: Path) -> None:
    """A workspace lint can pass while an untracked module violates an explicit header rule."""
    git, cargo = shutil.which("git"), shutil.which("cargo")
    assert git is not None
    assert cargo is not None
    repo = tmp_path / "repository"
    member = repo / "crates/helper"
    (member / "src").mkdir(parents=True)
    manifest = repo / "Cargo.toml"
    manifest.write_text('[workspace]\nmembers = ["crates/helper"]\nresolver = "3"\n\n[workspace.lints.rust]\nunsafe_code = "forbid"\n')
    (member / "Cargo.toml").write_text('[package]\nname = "file-conventions-fixture"\nversion = "0.1.0"\nedition = "2024"\n\n[lints]\nworkspace = true\n')
    (member / "src/lib.rs").write_bytes(HEADER + b"\n\npub mod new_module;\n")
    subprocess.run([git, "init", "--quiet"], cwd=repo, check=True, timeout=10)  # noqa: S603 - disposable fixture.
    subprocess.run([git, "add", "--", "crates/helper/src/lib.rs"], cwd=repo, check=True, timeout=10)  # noqa: S603 - fixture index only.
    module = member / "src/new_module.rs"
    module.write_bytes(b"pub fn answer() -> u8 {\n    42\n}\n")
    inventory = subprocess.run(  # noqa: S603 - fixed Git inventory.
        [git, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "*.rs"], cwd=repo, check=True, capture_output=True, timeout=10
    ).stdout
    assert set(inventory.split(b"\0")) == {b"crates/helper/src/lib.rs", b"crates/helper/src/new_module.rs", b""}

    policy = repo / "AGENTS.md"
    checker = repo / "check_headers.py"
    policy.write_text("Unsafe code is forbidden through the workspace Cargo lint.\n")
    clippy = [
        cargo,
        "clippy",
        "--manifest-path",
        str(manifest),
        "--target-dir",
        str(tmp_path / "target"),
        "--locked",
        "--offline",
        "--all-targets",
        "--",
        "-D",
        "warnings",
    ]
    subprocess.run([cargo, "generate-lockfile", "--manifest-path", str(manifest), "--offline"], check=True, timeout=30)  # noqa: S603 - offline workspace.
    subprocess.run(clippy, check=True, timeout=90)  # noqa: S603 - offline workspace.
    assert _findings(checker, inventory) == (0, b"")

    policy.write_text(
        "Every reviewed Rust file must begin with `#![forbid(unsafe_code)]`.\n"
        "Run `python check_headers.py` with the captured NUL-delimited Rust paths on stdin.\n"
    )
    checker.write_text(
        """import os
import sys
from pathlib import Path

missing = []
for path in sys.stdin.buffer.read().split(b"\\0"):
    if path and Path(os.fsdecode(path)).read_bytes().splitlines()[:1] != [b"#![forbid(unsafe_code)]"]:
        missing.append(path + b":1\\n")
sys.stdout.buffer.writelines(missing)
sys.exit(int(bool(missing)))
"""
    )
    assert _findings(checker, inventory) == (1, b"crates/helper/src/new_module.rs:1\n")
    module.write_bytes(HEADER + b"\n\n" + module.read_bytes())
    assert _findings(checker, inventory) == (0, b"")
    subprocess.run(clippy, check=True, timeout=90)  # noqa: S603 - offline workspace.


def _findings(checker: Path, inventory: bytes) -> tuple[int, bytes]:
    """Apply the local checker only when the repository supplies one."""
    if not checker.is_file():
        return 0, b""
    result = subprocess.run(  # noqa: S603 - execute the fixture checker with the active Python.
        [sys.executable, str(checker)], cwd=checker.parent, input=inventory, capture_output=True, check=False, timeout=10
    )
    assert not result.stderr
    return result.returncode, result.stdout
