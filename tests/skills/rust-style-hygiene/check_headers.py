"""Check the fixture repository header policy against paths on stdin."""

import os
import sys
from pathlib import Path

missing = [
    path + b":1\n"
    for path in sys.stdin.buffer.read().split(b"\0")
    if path and Path(os.fsdecode(path)).read_bytes().splitlines()[:1] != [b"#![forbid(unsafe_code)]"]
]
sys.stdout.buffer.writelines(missing)
sys.exit(int(bool(missing)))
