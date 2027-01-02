"""Expose Just positional arguments and preserve the requested exit status."""

import json
import sys

if __name__ == "__main__":
    # Positional arguments start with the recipe name (the shell's $0).
    _script, _recipe, status, *targets = sys.argv
    print(json.dumps(targets))
    sys.exit(int(status))
