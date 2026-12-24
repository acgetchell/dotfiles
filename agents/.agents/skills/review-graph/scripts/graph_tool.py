"""POSIX command stand-ins installed under fixture-specific names."""

import json
import os
import shlex
import sys
from pathlib import Path
from zipfile import ZipFile


def install_tool(path: Path, *, isolated: bool = True) -> None:
    """Keep argv[0] and the selected interpreter even when its path contains spaces."""
    command = shlex.join([sys.executable, "-IS"] if isolated else [sys.executable])
    with path.open("wb") as output:
        output.write(os.fsencode(f'#!/bin/sh\nexec {command} "$0" "$@"\n'))
        with ZipFile(output, "w") as archive:
            archive.write(__file__, "__main__.py")
    path.chmod(0o700)


if __name__ == "__main__":
    tool = Path(sys.argv[0])
    match tool.name:
        case "just":
            print(os.environ.get("UV_CACHE_DIR", ""))
            sys.exit(7)
        case "validator-shell":
            os.execv("/bin/sh", ["sh", *sys.argv[1:]])  # noqa: S606 - fixed fixture interpreter and arguments
        case "git fixture":
            payload = tool.with_suffix(".bin")
            if not payload.exists():
                sys.stderr.buffer.write(b"broken\xff\n")
                sys.exit(7)
            sys.stdout.buffer.write(json.dumps(sys.argv[1:]).encode() + b"\n")
            sys.stdout.buffer.write(payload.read_bytes())
        case "hide-diff.py":
            tool.with_name("driver-ran").write_text("ran")
            print("same")
        case _:
            sys.exit(99)
