"""Model the retained Rust toolchain state during cloud provisioning."""

import os
import sys
import tomllib
from pathlib import Path

if "RUSTUP_TOOLCHAIN" in os.environ:
    sys.exit("unexpected RUSTUP_TOOLCHAIN")
state = Path(os.environ["RETAINED_RUST"])
tool = Path(sys.argv[0]).name
args = sys.argv[1:]
if tool == "rustup" and args == ["override", "list"]:
    print(os.environ.get("OVERRIDE_PATH", Path.cwd().parent), "stable", sep="\t")
elif tool == "rustup" and args[:1] != ["run"]:
    expected = [
        "toolchain",
        "install",
        "--no-self-update",
        "1.99.1",
        "--profile=minimal",
        "--component=clippy",
        "--component=rustfmt",
        "--target=wasm32-wasip1",
    ]
    if args != expected or "UV_OFFLINE" in os.environ:
        sys.exit("unexpected install")
    state.write_text(tomllib.loads(Path("rust-toolchain.toml").read_text())["toolchain"]["channel"])
else:
    if os.environ["RUSTUP_AUTO_INSTALL"] != "0" or (tool == "rustup" and args[1:] != [state.read_text(), "cargo", "--version"]):
        sys.exit("unexpected toolchain lookup")
    print(f"rustc {state.read_text()}" if tool == "rustc" else "cargo 1.99.0 (fixture)")
