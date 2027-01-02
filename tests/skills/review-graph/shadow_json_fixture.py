"""Record accidental imports from the launch directory."""

from pathlib import Path

if __name__ == "json":
    Path(__file__).with_name("imported-sentinel").write_bytes(b"imported")
    MESSAGE = "untrusted json"
    raise RuntimeError(MESSAGE)
