"""Render stdin with the verified historical runtime under -E -s -P -B."""

import json
import sys

if __name__ == "__main__":
    sys.path.insert(0, sys.argv[1])
    from review_graph_views import _render_execution_view

    raw = sys.stdin.buffer.read()
    sys.stdout.buffer.write(_render_execution_view(json.loads(raw), raw))
