"""Keep both review streams on disk under the supervisor's process timeout."""

import subprocess
import sys
from pathlib import Path

if __name__ == "__main__":
    with Path(sys.argv[1]).open("wb") as stdout, Path(sys.argv[2]).open("wb") as stderr:
        result = subprocess.run(sys.argv[3:], stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, check=False)  # noqa: S603 - resolved Just command
        if result.returncode < 0:
            stderr.write(f"Review process terminated by signal {-result.returncode}.\n".encode())
    raise SystemExit(result.returncode)
