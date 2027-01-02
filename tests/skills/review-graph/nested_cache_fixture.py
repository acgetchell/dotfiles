"""Stand in for a nested XDG tool in a real confined Just recipe."""

import os
import sys
from pathlib import Path

if __name__ == "__main__":
    (Path(os.environ["UV_CACHE_DIR"]) / "receipt").write_bytes(b"fresh")
    cache = Path(os.environ["XDG_CACHE_HOME"]) / "zizmor"
    cache.mkdir(parents=True)
    (cache / "tmp").write_bytes(b"audit")
    try:
        Path(sys.argv[1]).write_bytes(b"undeclared")
    except PermissionError:
        print("undeclared write blocked")
