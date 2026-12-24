"""Emit deterministic validation output before the selected recovery fault."""

import json
import os
import sys
from pathlib import Path

if __name__ == "__main__":
    options = Path(__file__).with_suffix(".json")
    config = json.loads(options.read_bytes()) if options.is_file() else {}
    if config.get("binary"):
        sys.stdout.buffer.write(b"\xff\n")
    checks = (1 + 1, len([1, 2]))
    if checks != (2, 2):
        sys.exit("aggregate checks failed")
    print("2 checks passed", flush=True)
    if os.environ["FIXTURE_SOCKET_ACCESS"] != "permitted":
        if config.get("message") is None:
            raise PermissionError(1, "Operation not permitted")
        print(config["message"], flush=True)
        sys.exit(101)
    print("build completed")
