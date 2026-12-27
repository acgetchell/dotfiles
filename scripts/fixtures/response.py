"""Emit a configured tool identity or exit status."""

import json
import os
import sys
from pathlib import Path
from zipfile import ZipFile

with ZipFile(sys.argv[0]) as archive:
    config = json.loads(archive.read("settings.json"))
args = sys.argv[1:]
if config.get("delegate_uv"):
    os.execvp("uv", ["uv", *args])  # noqa: S606,S607 - fixture PATH
if "probes" in config:
    with Path(config["probes"]).open("a") as out:
        print(json.dumps([Path(sys.argv[0]).name, args, *(os.environ.get(k) for k in ("RUSTUP_AUTO_INSTALL", "CARGO_HOME", "RUSTUP_HOME"))]), file=out)
if "system" in config:
    print({"-s": config["system"], "-m": config.get("machine", "x86_64")}[args[0]])
elif "sysroot" in config and args == ["--print", "sysroot"]:
    print(config["sysroot"])
elif "output" in config:
    print(config["output"])
sys.exit(config.get("status", 0))
