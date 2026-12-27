"""Record Linux setup calls and model local downloads and tool identities."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

with ZipFile(sys.argv[0]) as archive:
    config = json.loads(archive.read("settings.json"))

name, args = config.get("tool", Path(sys.argv[0]).name), sys.argv[1:]
pins = config.get("pins", {})
if name in pins and args == ["--version"]:
    print(name, pins[name])
    sys.exit()
if name == "just" and args[0] == "--evaluate":
    print(pins[args[1].removesuffix("_version")])
    sys.exit()
if name in {"just", "uv", "rustup"}:
    temp = os.environ.get("JUST_TEMPDIR", "")
    with Path(os.environ["TOOL_LOG"]).open("a") as log:
        print(json.dumps([name, args, os.getenv("UV_PROJECT_ENVIRONMENT"), temp, bool(temp) and Path(temp).is_dir(), os.getenv("UV_PYTHON")]), file=log)

match name:
    case "sha256sum":
        print(hashlib.sha256(Path(args[0]).read_bytes()).hexdigest(), args[0])
    case "getconf":
        print(os.environ.get("FAKE_LIBC", "glibc 2.39"))
    case "curl":
        if os.environ.get("BLOCK_NETWORK") == "1":
            sys.exit(7)
        asset = Path(args[-3]).name
        with Path(os.environ["DOWNLOAD_LOG"]).open("a") as log:
            print(asset, file=log)
        shutil.copyfile(Path(os.environ["RELEASES"], asset), args[-1])
    case "rustup":
        print("cargo 1.85.0 (fixture)")
    case "uv" if args[0] == "run":
        os.environ["PATH"] = os.environ["UV_PROJECT_ENVIRONMENT"] + "/bin:" + os.environ["PATH"]
        script = "scripts/linux_review.py"
        os.execv(sys.executable, [sys.executable, script, *args[args.index(script) + 1 :]])  # noqa: S606 - fixed fixture interpreter and arguments
    case "just" if args == ["tools-sync", "--tool", "dprint", "--tool", "rumdl"]:
        store = Path(os.environ["RESEARCH_REPO_TOOLS_HOME"])
        if not store.exists():
            shutil.copytree(Path(os.environ["RELEASES"]) / "formatters", store)
    case "just" if args == ["yaml-fmt-check"]:
        sys.exit(int(os.environ.get("PLUGIN_CHECK_EXIT_CODE", "0")))
    case "chmod":
        subprocess.run([config["chmod"], *args], check=True, timeout=10)  # noqa: S603 - recorded host chmod
        if args[0] == "700" and Path(args[1]).match(os.environ["DOTFILES_REVIEW_TMP"] + "/install.*/executable"):
            Path(args[1]).chmod(0o600)
    case "git" if args[0] == "ls-files" and "filename" in config:
        sys.stdout.buffer.write(bytes.fromhex(config["filename"]) + b"\0")
    case "git" if args[0] == "rev-parse":
        print(config.get("commit", "a" * 40))
    case _:
        pass
