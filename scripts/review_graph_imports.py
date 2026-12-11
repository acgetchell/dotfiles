"""Import the repository's standalone review-graph helpers from development scripts."""

import sys
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator


@contextmanager
def review_graph_imports() -> Generator[None]:
    """Give the standalone scripts import precedence for the duration of a call."""
    scripts = str(Path(__file__).resolve().parents[1] / "agents/.agents/skills/review-graph/scripts")
    sys.path.insert(0, scripts)
    try:
        yield
    finally:
        sys.path.remove(scripts)
