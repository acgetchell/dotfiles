"""Record bootstrap tool calls and install a prepared updater."""

import json
import os
import shutil
import sys
from pathlib import Path

args = sys.argv[1:]
match Path(sys.argv[0]).name:
    case "git":
        Path(os.environ["HOME"], "clone.json").write_text(json.dumps(args))
        destination = Path(args[3])
        destination.mkdir()
        (destination / "oh-my-zsh.sh").write_text("installed")
    case "brew" if args[0] == "--prefix":
        print(os.environ["FAKE_PREFIX"])
    case "cargo":
        with Path(os.environ["INSTALL_LOG"]).open("a") as log:
            print(json.dumps([args, os.environ.get("RUSTUP_TOOLCHAIN"), str(Path.cwd())]), file=log)
        if args[0] == "install":
            shutil.copy(Path(sys.argv[0]).with_name("updated"), Path(os.environ["FAKE_PREFIX"], "bin/cargo-install-update"))
    case _:
        pass
