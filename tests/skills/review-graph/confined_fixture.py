"""Exercise permitted and denied writes from within the validation sandbox."""

import tempfile
from pathlib import Path

if __name__ == "__main__":
    Path("outputs/report").write_text("result")

    with tempfile.NamedTemporaryFile() as temp:
        temp.write(b"scratch")
        Path("ci.log").write_text(str(Path(temp.name).parent))
    Path("coverage/reports/current.xml").write_text("report")
    try:
        Path("coverage/retained.xml").write_text("replacement")
    except PermissionError:
        pass
    else:
        msg = "write to retained coverage"
        raise AssertionError(msg)
    try:
        Path("ret" + "ained").write_text("replacement")
    except PermissionError:
        pass
    else:
        msg = "write outside grant"
        raise AssertionError(msg)
