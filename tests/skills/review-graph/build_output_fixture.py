"""Stand in for one validator creating an exclusive disposable build product."""

import os
from pathlib import Path

if __name__ == "__main__":
    target = Path(os.environ["CARGO_TARGET_DIR"])
    target.mkdir(exist_ok=True)
    with (target / "product").open("xb") as product:
        product.write(b"once")
