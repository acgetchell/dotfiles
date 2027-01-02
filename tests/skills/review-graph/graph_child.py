"""Child actions for review graph smoke validation and subprocess tests."""

import json
import os
import sys
from pathlib import Path


def timeout() -> None:
    """Remain active until the smoke process group is stopped."""
    import signal  # noqa: PLC0415
    import time  # noqa: PLC0415

    signal.signal(signal.SIGINT, signal.SIG_IGN)
    Path(sys.argv[2]).write_text(str(os.getpid()))
    time.sleep(20)
    Path(sys.argv[3]).write_text("completed")


if __name__ == "__main__":
    match sys.argv[1]:
        case "verify-source":
            import hashlib

            digest = hashlib.sha256(Path("state.rs").read_bytes()).hexdigest()
            sys.exit(int("sha256:" + digest != sys.argv[2]))
        case "timeout":
            timeout()
        case "noop":
            pass
        case "purelib":
            import sysconfig

            print(sysconfig.get_path("purelib"))
        case "pytest":
            import importlib.util

            print(importlib.util.find_spec("pytest"))
        case "origin":
            import research_repo_tools

            print(json.dumps([sys.executable, vars(research_repo_tools)["ORIGIN"]]))
        case "freeze":
            from graph_paths import SCRIPTS

            sys.path.insert(0, str(SCRIPTS))
            from review_graph_session import freeze_runtime

            source, destination, repo, *version = sys.argv[2:]
            reference = freeze_runtime(Path(source), Path(destination), repository=Path(repo), helper_version=version[0] if version else None)
            print(json.dumps(reference))
        case _:
            sys.exit("unknown fixture action")
