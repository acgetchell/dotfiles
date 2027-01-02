"""Native child behaviors for validation timing and confinement tests."""

import json
import os
import signal
import sys
import time
from pathlib import Path


def metadata() -> None:
    """Attempt prohibited metadata changes, then write the declared outputs."""
    for update in (lambda: Path("retained").chmod(0o111), lambda: os.utime("retained", (1, 1))):
        try:
            update()
        except PermissionError:
            continue
        msg = "metadata update allowed"
        raise AssertionError(msg)
    Path("outputs/result").write_text("done")
    try:
        Path("exact").mkdir()
        Path("exact/child").write_text("unexpected")
    except FileExistsError, PermissionError:
        pass
    Path("exact").write_text("valid")


if __name__ == "__main__":
    match sys.argv[1]:
        case "noop":
            pass
        case "probe":
            time.sleep(0.1)
            print(json.dumps({"argv": sys.argv[2:], "cwd": str(Path.cwd()), "env": os.environ.get("TIMING_TEST_VALUE")}))
            os.write(2, b"child stderr\n")
            sys.exit(23)
        case "exit":
            sys.exit(int(sys.argv[2]))
        case "binary":
            os.write(1, os.read(0, 4) + b"\x00\xff\r\n")
        case "touch":
            Path("child-started").touch()
        case "append":
            with Path("child-started").open("ab") as marker:
                marker.write(b"x")
        case "wait":
            Path("ready").touch()
            while not Path("release").exists():
                time.sleep(0.01)
        case "terminate":
            os.kill(os.getpid(), signal.SIGTERM)
        case "tree" | "formatter" if os.name == "posix":
            if os.fork() == 0:
                if sys.argv[1] == "tree":
                    signal.signal(signal.SIGTERM, signal.SIG_IGN)
                    Path("descendant").write_text(str(os.getpid()))
                    Path("ready").touch()
                else:
                    os.write(2, str(os.getpid()).encode())
            time.sleep(30)
        case "ready" | "sleep":
            if sys.argv[1] == "ready":
                Path("ready").touch()
            time.sleep(30)
        case "metadata":
            metadata()
        case "build":
            Path("build/started").touch()
        case _:
            sys.exit("unknown fixture action")
