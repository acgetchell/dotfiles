"""Report the frozen runtime's selected installation and command."""

import json
from pathlib import Path

import research_repo_tools
from review_graph_session import runtime_command, verify_current_snapshot

if __name__ == "__main__":
    verify_current_snapshot()
    print(json.dumps({"marker": vars(research_repo_tools)["ORIGIN"], "command": runtime_command(Path(__file__))}))
