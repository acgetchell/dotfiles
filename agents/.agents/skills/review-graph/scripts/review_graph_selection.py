"""Replay a long literal path selection from its original capture manifest."""

import argparse
import json
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from review_graph_integrity import digest_json
from review_graph_session import runtime_command, verify_current_snapshot


@dataclass(frozen=True)
class CaptureSelection:
    """Absolute capture location and the identity of its ordered requested paths."""

    capture: Path
    digest: str

    def arguments(self) -> list[str]:
        """Render one reference for the capture CLI and the independent diff."""
        return ["--paths-from-capture", str(self.capture), "--paths-digest", self.digest]

    def read(self) -> list[str]:
        """Read the same bytes once for verification and execution."""
        if not self.capture.is_absolute() or not self.capture.is_file():
            msg = f"selection requires an existing absolute capture file: {self.capture}"
            raise ValueError(msg)
        document = json.loads(self.capture.read_bytes())
        paths = document.get("requested_paths") if isinstance(document, dict) else None
        if (
            not isinstance(paths, list)
            or not paths
            or not all(isinstance(path, str) and path and "\0" not in path and not Path(path).anchor and ".." not in Path(path).parts for path in paths)
        ):
            msg = f"invalid requested_paths in retained capture: {self.capture}"
            raise ValueError(msg)
        if digest_json(paths) != self.digest:
            msg = f"requested_paths digest mismatch in retained capture: {self.capture}"
            raise ValueError(msg)
        return cast("list[str]", paths)

    def diff_command(self, prefix: list[str]) -> str:
        """Build the exact immutable-base command recognized during repair and handoff."""
        return shlex.join(runtime_command(Path(__file__), "--git-diff", shlex.join(prefix), *self.arguments()))

    @classmethod
    def from_tail(cls, words: list[str]) -> CaptureSelection | None:
        """Recognize the generated trailing reference, including its pinned digest."""
        if len(words) < 4 or words[-4] != "--paths-from-capture" or words[-2] != "--paths-digest" or not re.fullmatch(r"sha256:[0-9a-f]{64}", words[-1]):
            return None
        return cls(Path(words[-3]), words[-1])


def main() -> int:
    """Run Git with literal argv and pass its patch and exit status through unchanged."""
    from review_graph_git import literal_diff_base  # noqa: PLC0415 - only the diff CLI needs Git comparison policy.

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--git-diff", required=True, help="Literal worktree diff prefix with an immutable base")
    parser.add_argument("--paths-from-capture", type=Path, required=True)
    parser.add_argument("--paths-digest", required=True)
    args = parser.parse_args()
    try:
        verify_current_snapshot()
        prefix = shlex.split(args.git_diff)
        if literal_diff_base(prefix) is None:
            msg = "selection requires a literal worktree diff against an immutable Git base"
            raise ValueError(msg)
        paths = CaptureSelection(args.paths_from_capture, args.paths_digest).read()
        git = shutil.which("git")
        if git is None:
            msg = "git is unavailable"
            raise ValueError(msg)
        return subprocess.run([git, *prefix[1:], "--", *paths], check=False).returncode  # noqa: S603 - validated Git flags and literal path operands.
    except (OSError, ValueError) as error:
        print(f"review_graph_selection: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
