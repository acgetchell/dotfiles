"""Import the repository's standalone review-graph helpers from development scripts."""

import sys
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator


@contextmanager
def review_graph_imports(*, include_replay: bool = False) -> Generator[None]:
    """Give the standalone scripts import precedence for the duration of a call."""
    root = Path(__file__).resolve().parents[1]
    paths = [str(root / "agents/.agents/skills/review-graph/scripts")]
    if include_replay:
        paths.append(str(root / "tests/skills/review-graph"))
    sys.path[:0] = paths
    try:
        yield
    finally:
        for path in paths:
            sys.path.remove(path)
