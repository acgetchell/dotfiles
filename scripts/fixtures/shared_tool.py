"""Model external tools used by the shared review and update recipes."""

import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from zipfile import ZipFile

tool = Path(sys.argv[0])
name, args = tool.name, sys.argv[1:]
with ZipFile(tool) as archive:
    config = json.loads(archive.read("settings.json"))
log = Path(config["log"])


def record(value: object) -> None:
    """Append one observable call."""
    with log.open("a", encoding="utf-8") as stream:
        print(json.dumps(value), file=stream)


def update() -> None:
    """Exercise version changes using the consumer's actual manifest."""
    manifest = Path(config["manifest"])
    if name == "uname":
        print({"-s": "Darwin", "-m": "arm64"}[args[0]])
    elif name == "uv" and args == ["--version"]:
        print("uv", tomllib.loads(manifest.read_text())["tool"]["uv"]["required-version"].removeprefix("=="))
    elif name == "cargo-install-update" and args == ["--version"]:
        if "RUSTUP_TOOLCHAIN" in os.environ:
            sys.exit("unexpected RUSTUP_TOOLCHAIN")
        print("cargo-install-update 22.1.1")
    elif name == "brew" and args in (["--prefix", "uv"], ["--prefix", "icu4c"]):
        print(log.parent)
    else:
        record([name, *args])
        failure = config["failure"]
        if failure is not None and (failure in args or (failure == "release-sync" and "scripts/rrt_release.py" in args)):
            sys.exit(23)
        if name == "uv" and args[-2:] == ["deps", "update-uv"]:
            manifest.write_text(manifest.read_text().replace(f'required-version = "=={config["old"]}"', f'required-version = "=={config["new"]}"'))


match config["mode"]:
    case "update":
        update()
    case "repair":
        if name == "brew":
            print(log.parent)
        elif name == "cargo":
            record({"argv": args, "pkg_config_path": os.getenv("PKG_CONFIG_PATH")})
            if args[0] == "install":
                if config["state"] == "repair-fails":
                    sys.exit(23)
                shutil.copy(tool.with_name("repaired"), tool.with_name("cargo-install-update"))
    case "migration":
        record([name, *args])
        if name == "uvx" or "--adopt-supplier" in args:
            sys.exit(config["adopt_exit"])
        if args[:5] == ["run", "--no-project", "python", "scripts/rrt_release.py", "version"]:
            os.execv(sys.executable, [sys.executable, *args[3:]])  # noqa: S606 - fixed fixture interpreter and arguments
    case "review":
        if args == ["--version"]:
            print("0.7.7")
        else:
            log.write_text(json.dumps(args))
            if "event" in config:
                print(json.dumps(config["event"]))
                sys.exit(0)
            sys.exit(23)
    case "git":
        record(args)
        if args == ["--no-pager", "ls-remote", "--exit-code", "origin", "refs/heads/main"]:
            print(config["head"] + "\trefs/heads/main")
        elif any(command in args for command in ("rev-parse", "ls-files", "ls-tree", "merge-base", "diff")) or ("config" in args and "--list" in args):
            sys.exit(subprocess.run([config["git"], *args], check=False).returncode)  # noqa: S603 - selected Git
        else:
            sys.exit("unexpected Git operation")
    case _:
        pass
