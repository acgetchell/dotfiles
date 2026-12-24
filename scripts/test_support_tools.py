"""Package self-contained POSIX stand-ins from checked-in Python and JSON data."""

import hashlib
import io
import json
import os
import shlex
import sys
import zipfile
from pathlib import Path

FIXTURES = Path(__file__).with_name("fixtures")


def tool_bytes(fixture: str = "response", **settings: object) -> bytes:
    """Keep configuration with the executable across downloads, renames and repairs."""
    stream = io.BytesIO()
    # A kernel shebang cannot quote a virtualenv path containing whitespace.
    stream.write(os.fsencode(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -IS "$0" "$@"\n'))
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("__main__.py", (FIXTURES / f"{fixture}.py").read_bytes())
        archive.writestr("settings.json", json.dumps(settings, default=str))
    return stream.getvalue()


def executable(path: Path, fixture: str = "response", **settings: object) -> None:
    """Install a fixture tool at an explicit path."""
    path.write_bytes(tool_bytes(fixture, **settings))
    path.chmod(0o700)


def rustup_release(directory: Path) -> None:
    """Pair the downloadable installer with its published checksum."""
    installer = tool_bytes("rustup_fixture")
    (directory / "rustup-init").write_bytes(installer)
    (directory / "rustup-init.sha256").write_text(hashlib.sha256(installer).hexdigest(), encoding="ascii")
