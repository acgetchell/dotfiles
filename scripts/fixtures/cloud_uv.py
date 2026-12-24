"""Simulate versioned uv installation, failures and command observation."""

import json
import os
import sys
import time
from pathlib import Path
from zipfile import ZipFile

tool = Path(sys.argv[0])
with ZipFile(tool) as archive:
    launcher_size = archive.getinfo("__main__.py").header_offset
    pin = json.loads(archive.read("settings.json"))["pin"]
    program = archive.read("__main__.py")
args = sys.argv[1:]
if args == ["--version"]:
    print("uv", pin)
    sys.exit()
if args[:2] == ["pip", "install"]:
    if os.environ.get("UV_OFFLINE", "") or os.environ.get("FORBID_INSTALL", ""):
        sys.exit(9)
    if "--only-binary" not in args or "--no-python-downloads" not in args:
        sys.exit("unexpected installer arguments")
    staged = Path(args[args.index("--target") + 1]) / "bin/uv"
    staged.parent.mkdir()
    with tool.open("rb") as source, staged.open("wb") as target:
        target.write(source.read(launcher_size))
        with ZipFile(target, "w") as archive:
            archive.writestr("__main__.py", program)
            archive.writestr("settings.json", json.dumps({"pin": args[-1].removeprefix("uv==")}))
    staged.chmod(0o700)
    sys.exit()
with Path(os.environ["OBSERVATIONS"]).open("a") as stream:
    print(
        json.dumps(
            {
                "argv": args,
                "offline": os.getenv("UV_OFFLINE"),
                "downloads": os.getenv("UV_PYTHON_DOWNLOADS"),
                "environment": os.getenv("UV_PROJECT_ENVIRONMENT"),
                "uv": pin,
            }
        ),
        file=stream,
    )
if os.environ.get("MUTATE_SOURCE", ""):
    Path("pyproject.toml").write_text("changed")
if os.environ.get("FAIL_COMMAND", ""):
    print("offline cache unavailable private-marker", file=sys.stderr)
    sys.exit(7)
if pid := os.environ.get("CHILD_PID", ""):
    Path(pid).write_text(str(os.getpid()))
    time.sleep(60)
