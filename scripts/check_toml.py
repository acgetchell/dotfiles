"""Parse each TOML file selected by the repository file inventory."""

import sys
import tomllib
from pathlib import Path

if __name__ == "__main__":
    for path in sys.argv[1:]:
        with Path(path).open("rb") as source:
            tomllib.load(source)
