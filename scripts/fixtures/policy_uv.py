"""Record uv calls and delegate selected invocations to real pytest workers."""

import json
import os
import sys
from pathlib import Path
from zipfile import ZipFile

with ZipFile(sys.argv[0]) as archive:
    config = json.loads(archive.read("settings.json"))
args, mode = sys.argv[1:], config["mode"]
log = Path(config["log"])


def record(data: object) -> None:
    """Append one JSON record without shell quoting."""
    with log.open("a") as stream:
        print(json.dumps(data), file=stream)


if mode in ("record", "budget"):
    record(args)
if args == ["--version"]:
    print("uv", config["version"])
    sys.exit()
if mode == "environment":
    record({"argv": args, "python": os.getenv("UV_PYTHON"), "environment": os.getenv("UV_PROJECT_ENVIRONMENT")})
elif mode in ("budget", "parallel"):
    contract = args == ["run", "--locked", "pytest", config["contract"], "-n", "0"]
    if mode == "budget":
        if not contract:
            sys.exit("Unexpected command after failed contract gate")
        os.environ["GRAPH_SCRIPTS"] = config["scripts"]
        selection = [config["test"], "--color=no"]
    else:
        if contract or args[:3] in (["sync", "--locked", "--group"], ["run", "--locked", "--isolated"]):
            sys.exit()
        if args[:3] != ["run", "--locked", "pytest"]:
            sys.exit("unexpected invocation")
        selection = args[3:]
        record(selection)
    os.execv(sys.executable, [sys.executable, "-m", "pytest", *selection])  # noqa: S606 - fixed fixture interpreter and arguments
