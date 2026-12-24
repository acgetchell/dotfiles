"""Install or report a simulated matching compiler and bundled Cargo."""

import json
import os
import shutil
import sys
from pathlib import Path

tool = Path(sys.argv[0])
if tool.name == "rustup-init":
    home = Path(os.environ["CARGO_HOME"])
    if marker := os.environ.get("REPAIR_MARKER", ""):
        Path(marker).write_text(json.dumps([sys.argv[1:], str(home), os.environ.get("RUSTUP_HOME", "")]))
    tools = home / "bin"
    tools.mkdir(parents=True, exist_ok=True)
    (home / "fixture-pin").write_text(sys.argv[6])
    for name in ("rustc", "cargo", "rustup"):
        shutil.copy(tool, tools / name)
else:
    pin = (tool.parent.parent / "fixture-pin").read_text()
    cargo = "1.85.0" if pin == "1.85.1" else pin
    print(("rustc " + pin if tool.name == "rustc" else "cargo " + cargo) + " (fixture)")
