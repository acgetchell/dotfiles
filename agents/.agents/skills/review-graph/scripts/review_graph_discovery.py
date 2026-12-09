"""Discover paths in a bound capture, without consulting live files or rg configuration."""

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from review_graph_handoffs import literal_command_words
from review_graph_integrity import digest_bytes
from review_graph_reads import ledger_commands
from review_graph_results import parse_json_object
from review_graph_session import runtime_command, verify_current_snapshot

if TYPE_CHECKING:
    from review_graph_reuse import ReviewSourceSnapshot


@dataclass(frozen=True)
class SourceDiscovery:
    """A literal selection query and the complete path membership it observed."""

    paths: tuple[str, ...]
    globs: tuple[str, ...]
    selected_paths: tuple[str, ...]

    @classmethod
    def parse(cls, raw: Any) -> SourceDiscovery:
        """Reject unknown fields and malformed saved selection dependencies."""
        if not isinstance(raw, dict) or set(raw) != {"paths", "globs", "selected_paths"}:
            msg = "source discovery requires paths, globs, and selected_paths"
            raise ValueError(msg)
        if any(not isinstance(value, (tuple, list)) or any(not isinstance(item, str) or not item for item in value) for value in raw.values()):
            msg = "source discovery fields must be arrays of nonempty strings"
            raise ValueError(msg)
        result = cls(*(tuple(raw[key]) for key in ("paths", "globs", "selected_paths")))
        result.verify()
        return result

    def verify(self) -> None:
        """Keep roots literal, relative and canonical; globs use fnmatchcase semantics."""
        if not self.paths or any(
            (path != "." and (PurePosixPath(path).is_absolute() or PurePosixPath(path).as_posix() != path or ".." in path.split("/")))
            or any(character in path for character in "\\\0*?[")
            for path in self.paths
        ):
            msg = "source discovery paths must be literal canonical repository-relative paths (or '.')"
            raise ValueError(msg)
        if any(not pattern or "\0" in pattern or "\\" in pattern for pattern in self.globs):
            msg = "source discovery globs must be nonempty NUL-free POSIX patterns"
            raise ValueError(msg)
        if self.selected_paths != tuple(sorted(set(self.selected_paths))):
            msg = "source discovery requires sorted unique selected paths"
            raise ValueError(msg)

    def select(self, snapshot: ReviewSourceSnapshot) -> tuple[str, ...]:
        """Return captured paths under the selected roots that match any supplied glob.

        Globs match the whole case-sensitive path, so * can cross a slash.
        Return an empty tuple for no matches. A capture missing the inventory raises ValueError.
        """
        self.verify()
        snapshot.verify()
        universe = snapshot.repository_selection_paths
        if universe is None:
            msg = "source discovery requires a capture with tracked/nonignored selection; recapture before starting a new run"
            raise ValueError(msg)
        return tuple(
            path
            for path in universe
            if any(root in (".", path) or path.startswith(root + "/") for root in self.paths)
            and (not self.globs or any(fnmatchcase(path, pattern) for pattern in self.globs))
        )

    def verify_reuse(self, origin: ReviewSourceSnapshot, target: ReviewSourceSnapshot) -> None:
        """Reject added or removed matches even when all previously read files survive."""
        if self.select(origin) != self.selected_paths or self.select(target) != self.selected_paths:
            msg = "audit reuse source discovery selection changed"
            raise ValueError(msg)


def discovery_context(dispatch: dict[str, Any], *, current_state: tuple[str, str, str] | None = None) -> dict[str, Any] | None:
    """Supply the bound command before workers choose discovery operations."""
    before = dispatch.get("audit_observations", {}).get("before")
    if before is None:
        return None
    return {
        "command": runtime_command(Path(__file__), "--capture", before["capture_path"], "--source-state", ",".join(current_state or dispatch["source_state"])),
        "capture_path": before["capture_path"],
        "policy": (
            "Run audit_observations.before.capture_command first. Append --path <literal repository-relative root> (repeatable) "
            "and optional --glob <quoted pattern> (repeatable, OR). Defaults to all captured tracked/nonignored paths. "
            "Patterns match the whole POSIX path with case-sensitive fnmatchcase; '*' can cross '/'. "
            "The output lists paths only, not inspected content. Live rg --files, ignore/config files and arbitrary shell compounds remain unclassified."
        ),
    }


def load_discovery(capture: Path, state: tuple[str, ...], paths: tuple[str, ...], globs: tuple[str, ...]) -> tuple[SourceDiscovery, str]:
    """Validate the captured source identity and return exact selection inputs."""
    from review_graph_read_provenance import file_identity  # noqa: PLC0415 - shared no-symlink identity, cyclic only at module initialization.
    from review_graph_reuse import source_snapshot  # noqa: PLC0415 - source identity also stores discovery dependencies.

    digest = file_identity(str(capture))
    content = capture.read_bytes()
    if digest_bytes(content) != digest:
        msg = "source discovery capture changed while reading"
        raise ValueError(msg)
    snapshot = source_snapshot(parse_json_object(content))
    snapshot.verify()
    if snapshot.source_state != state:
        msg = "source discovery capture differs from the dispatched source state"
        raise ValueError(msg)
    query = SourceDiscovery(paths or (".",), globs, ())
    return SourceDiscovery(query.paths, query.globs, query.select(snapshot)), digest


def reader_state(dispatch: dict[str, Any], encoded: str) -> tuple[str, str, str]:
    """Accept an issued reader command only for the original or a verified successor state."""
    from review_graph_reuse import metadata_states, metadata_transition  # noqa: PLC0415 - source identity stores discovery dependencies.

    match dispatch["source_state"]:
        case [str() as scope, str() as worktree, str() as repository]:
            origin = (scope, worktree, repository)
        case _:
            msg = "reader dispatch requires three source fingerprints"
            raise ValueError(msg)
    if ",".join(origin) == encoded:
        return origin
    transitions = tuple(metadata_transition(item) for item in dispatch.get("external_metadata_transitions", ()))
    for state in metadata_states(origin, transitions)[1:]:
        if ",".join(state) == encoded:
            return state
    msg = "reader command source state is outside the dispatch metadata chain"
    raise ValueError(msg)


def _add_selectors(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--path", action="append", default=[])
    parser.add_argument("--glob", action="append", default=[])


def _selectors(args: list[str]) -> SourceDiscovery | None:
    """Parse the native reader's literal selector arguments."""
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    _add_selectors(parser)
    try:
        parsed = parser.parse_args(args)
        query = SourceDiscovery(tuple(parsed.path) or (".",), tuple(parsed.glob), ())
        query.verify()
    except ValueError, argparse.ArgumentError:
        # Failed selector attempts remain in the ledger without being bound.
        # Capture and integrity failures below must still reject compilation.
        return None
    return query


def changed_discovery(command: str, before: ReviewSourceSnapshot, after: ReviewSourceSnapshot) -> bool:
    """Re-evaluate a compiler-bound native ledger entry when Git membership changes."""
    for line in ledger_commands(command):
        if "review_graph_discovery.py" not in line:
            continue
        try:
            words = literal_command_words(line)
        except ValueError:
            # The compiler only binds native discovery when this literal parse succeeds.
            continue
        for index, arg in enumerate(words):
            if Path(arg).name == "review_graph_discovery.py" and words[index + 1 : index + 5 : 2] == ["--capture", "--source-state"]:
                selectors = _selectors(words[index + 5 :])
                if selectors is None or selectors.select(before) != selectors.select(after):
                    return True
    return False


def bind_discovery(command: str, dispatch: dict[str, Any]) -> tuple[SourceDiscovery, tuple[str, str]] | None:
    """Return the bound selection and its capture path and digest for a recognized command.

    Return None for an unrecognized command or invalid selectors. Once a command
    matches, an unreadable or inconsistent capture is an error, even for an empty selection.
    """
    context = dispatch.get("source_discovery")
    if context is None:
        return None
    try:
        words = literal_command_words(command)
    except ValueError:
        return None
    if words[: len(context["command"])] != context["command"]:
        return None
    args = words[len(context["command"]) :]
    selectors = _selectors(args)
    if selectors is None:
        return None
    capture_path = context["capture_path"]
    if not isinstance(capture_path, str):
        msg = "source discovery capture_path must be a string"
        raise TypeError(msg)
    query, digest = load_discovery(Path(capture_path), reader_state(dispatch, context["command"][-1]), selectors.paths, selectors.globs)
    return query, (capture_path, digest)


def main() -> int:
    """Print a bounded captured-path selection without running external commands."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--capture", type=Path, required=True)
    parser.add_argument("--source-state", required=True)
    _add_selectors(parser)
    args = parser.parse_args()
    try:
        verify_current_snapshot()
        query, digest = load_discovery(args.capture, tuple(args.source_state.split(",")), tuple(args.path), tuple(args.glob))
        print(json.dumps({**asdict(query), "capture_digest": digest}, sort_keys=True))
    except (OSError, ValueError, TypeError) as error:
        print(f"review_graph_discovery: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
