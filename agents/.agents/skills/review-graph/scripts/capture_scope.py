#!/usr/bin/env python3
"""Capture a path-bounded, content-based Git review scope manifest."""

__lazy_modules__ = (
    "argparse",
    "markdown_it",
    "subprocess",
    "research_repo_tools.evidence",
    "research_repo_tools.git_inspect",
    "research_repo_tools.process",
    "review_graph_git_objects",
    "review_graph_integrity",
    "review_graph_reuse",
    "review_graph_selection",
)

import argparse
import base64
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from markdown_it import MarkdownIt
from research_repo_tools.evidence import sha256
from research_repo_tools.git_inspect import git_diff_paths_bytes, git_status_bytes
from research_repo_tools.process import ExecutableNotFoundError, format_exception_diagnostics, run_command_bytes
from review_graph_capture_timing import collect_timings, phase, timed_phase
from review_graph_environment import check_helper_compatibility
from review_graph_git_objects import CaptureMode, GitPathIdentity, git_object_id
from review_graph_integrity import GIT_OBJECT_ID_RE
from review_graph_reuse import SNAPSHOT_FORMAT, StagedIndexSnapshot, snapshot_from_observations, source_snapshot
from review_graph_selection import CaptureSelection

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping, Sequence
    from typing import BinaryIO

_CHUNK_SIZE = 1024 * 1024
_TIMEOUT_SECONDS = 30
_BLOB_BATCH_BYTES = 16 * 1024 * 1024
MARKDOWN_SUFFIXES = frozenset({".md", ".markdown"})
_PYTHON_HEREDOC = re.compile(
    # Common replay guides change to a literal directory before invoking Python.
    r"""(?:cd[ \t]+(?:--[ \t]+)?(?:[\w./~+-]+|'[^']*'|"[\w ./~+-]*")[ \t]*&&[ \t]*)?"""
    r"(?:uv[ \t]+run[ \t]+(?:--locked[ \t]+)?)?python(?:3(?:\.\d+)?)?(?:[ \t]+-)?[ \t]*<<(?P<strip_tabs>-?)[ \t]*"
    r"""(?P<quote>['"]?)(?P<end>[a-zA-Z_][a-zA-Z_0-9]*)(?P=quote)[ \t]*"""
)


def _starts_with_python_heredoc(content: str) -> bool:
    """Recognize a direct Python stdin example at the start of a shell fence."""
    first, _, body = content.lstrip(" \t\n").partition("\n")
    match = _PYTHON_HEREDOC.fullmatch(first)
    if match is None:
        return False
    has_source = False
    for line in body.split("\n"):
        delimiter_line = line.lstrip("\t") if match["strip_tabs"] else line
        if delimiter_line == match["end"]:
            return has_source
        if line.strip():
            has_source = True
    return False


def _contains_python_fence(stream: BinaryIO | tempfile.SpooledTemporaryFile[bytes]) -> bool:
    """Read CommonMark block tokens only for files containing a possible Python fence."""
    if not any((b"```" in line or b"~~~" in line or b"<<" in line) and b"py" in line.lower() for line in stream):
        return False
    stream.seek(0)
    # Inline markup inside prose cannot establish an executable example.
    parser = MarkdownIt("commonmark").disable("inline")
    for token in parser.parse(stream.read().decode("utf-8", errors="replace")):
        if token.type == "fence":
            words = token.info.split(maxsplit=1)
            if words and words[0].lower() in {"python", "python3", "py", "pycon"}:
                return True
            if words and words[0].lower() in {"sh", "bash", "zsh"} and _starts_with_python_heredoc(token.content):
                return True
    return False


class _Digest(Protocol):
    """Minimal digest interface used by the scope hasher."""

    def update(self, value: bytes, /) -> None:
        """Add bytes to the digest."""

    def hexdigest(self) -> str:
        """Return the hexadecimal digest."""


def capture_git_environment() -> dict[str, str]:
    """Use the checkout selected by the capture, including its own index and object store."""
    repository_variables = {
        "GIT_DIR",
        "GIT_GLOB_PATHSPECS",
        "GIT_ICASE_PATHSPECS",
        "GIT_LITERAL_PATHSPECS",
        "GIT_NOGLOB_PATHSPECS",
        "GIT_COMMON_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_GRAFT_FILE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
        "GIT_QUARANTINE_PATH",
        "GIT_REPLACE_REF_BASE",
        "GIT_SHALLOW_FILE",
    }
    return {**{key: value for key, value in os.environ.items() if key.upper() not in repository_variables}, "GIT_NO_REPLACE_OBJECTS": "1"}


def _run_git(git: str, repo: Path, arguments: Sequence[str], *, payload: bytes | None = None) -> bytes:
    """Run a bounded literal metadata/object query; status/diff use shared inspection."""
    with phase("git." + arguments[0]):
        result = run_command_bytes(
            git,
            ("--no-replace-objects", "--no-optional-locks", "--literal-pathspecs", "-C", os.fspath(repo), *arguments),
            check=False,
            env=capture_git_environment(),
            input=payload,
            timeout=_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            command = " ".join(("git", *arguments))
            detail = result.stderr.decode(errors="replace").strip()
            message = f"{command} failed ({result.returncode}): {detail}"
            raise RuntimeError(message)
        return result.stdout


@timed_phase("git.diff")
def _diff_paths(repo: Path, paths: Sequence[str], *, base: str, cached: bool = False) -> list[str]:
    """Use the published content-based inspection interface with bounded byte transport."""
    return _decode_zlist(git_diff_paths_bytes(repo, base=base, cached=cached, paths=paths, env=capture_git_environment(), timeout=_TIMEOUT_SECONDS).stdout)


@timed_phase("git.status")
def _status(repo: Path, paths: Sequence[str]) -> list[str]:
    """Use the published index-preserving porcelain observation."""
    return _decode_zlist(git_status_bytes(repo, paths=paths, env=capture_git_environment(), timeout=_TIMEOUT_SECONDS).stdout)


def _try_git(git: str, repo: Path, arguments: Sequence[str]) -> bytes | None:
    """Run Git and return None when the ref or query is unavailable."""
    try:
        return _run_git(git, repo, arguments)
    except RuntimeError:
        return None


def _decode(value: bytes) -> str:
    """Decode Git output using the platform filesystem codec."""
    return os.fsdecode(value).rstrip("\r\n")


def _decode_zlist(value: bytes) -> list[str]:
    """Decode a NUL-delimited Git path or status list."""
    return [os.fsdecode(item) for item in value.split(b"\0") if item]


def _with_paths(arguments: Sequence[str], pathspecs: Sequence[str]) -> tuple[str, ...]:
    """Append a literal Git pathspec boundary when paths were requested."""
    return (*arguments, "--", *pathspecs) if pathspecs else tuple(arguments)


def _normalize_pathspecs(repo: Path, requested_repo: Path, requested: Sequence[str]) -> list[str]:
    """Translate paths relative to --repo into literal selections at the Git root."""
    start = requested_repo.resolve()
    normalized: set[str] = set()
    for raw_path in requested:
        if not raw_path:
            message = "requested path must not be empty; use '.' for the repository root"
            raise RuntimeError(message)
        candidate = Path(raw_path)
        if candidate.is_absolute() and candidate.is_relative_to(requested_repo):
            candidate = candidate.relative_to(requested_repo)
        absolute = Path(os.path.abspath(start / candidate))  # noqa: PTH100 - collapse .. without dereferencing a selected link.
        if not absolute.is_relative_to(repo):
            # Another spelling of the checkout may alias its parent directories.
            # The last component is the Git entry itself, even for a broken link.
            absolute = absolute.parent.resolve() / absolute.name
        try:
            relative = absolute.relative_to(repo)
        except ValueError as error:
            message = f"requested path is outside the repository: {raw_path}"
            raise RuntimeError(message) from error
        normalized.add(relative.as_posix())
    return sorted(normalized)


def _resolve_base(git: str, repo: Path, explicit_base: str | None) -> str:
    """Resolve an explicit base or the repository's default branch ref."""
    if explicit_base is not None and explicit_base:
        if _try_git(git, repo, ("rev-parse", "--verify", f"{explicit_base}^{{commit}}")) is None:
            message = f"base ref does not resolve to a commit: {explicit_base}"
            raise RuntimeError(message)
        return explicit_base

    origin_head = _try_git(git, repo, ("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"))
    candidates: list[str] = []
    if origin_head is not None:
        candidates.append(_decode(origin_head))
    candidates.extend(("origin/main", "origin/master", "main", "master"))
    for candidate in candidates:
        if candidate and _try_git(git, repo, ("rev-parse", "--verify", f"{candidate}^{{commit}}")) is not None:
            return candidate

    message = "could not infer a branch review base; pass --base explicitly"
    raise RuntimeError(message)


def _update_part(digest: _Digest, label: str, value: bytes) -> None:
    """Add one length-delimited value to a digest."""
    label_bytes = label.encode()
    digest.update(len(label_bytes).to_bytes(8, "big"))
    digest.update(label_bytes)
    digest.update(len(value).to_bytes(8, "big"))
    digest.update(value)


def _index_entry(git: str, repo: Path, relative: str) -> bytes:
    """Return canonical index metadata for one literal path."""
    records = _run_git(git, repo, _with_paths(("ls-files", "--stage", "-z"), (relative,))).split(b"\0")
    name = os.fsencode(relative)
    return b"".join(record + b"\0" for record in records if record.partition(b"\t")[2] == name)


def _is_gitlink(index_entry: bytes) -> bool:
    """Return whether an index entry contains a stage-zero Git link."""
    return any(record.startswith(b"160000 ") and b" 0\t" in record for record in index_entry.split(b"\0"))


def _submodule_fingerprint(git: str, path: Path) -> str:
    """Hash a checked-out submodule commit plus tracked and untracked changes."""
    head = _decode(_run_git(git, path, ("rev-parse", "HEAD")))
    index_entries = _run_git(git, path, ("ls-files", "--stage", "-z"))
    tracked = _decode_zlist(_run_git(git, path, ("ls-files", "-z")))
    tracked.extend(_decode_zlist(_run_git(git, path, ("ls-tree", "--name-only", "-r", "-z", head))))
    untracked = _decode_zlist(_run_git(git, path, ("ls-files", "--others", "--exclude-standard", "-z")))
    return _worktree_fingerprint(
        git=git,
        identity=(("head", head.encode()), ("index-entries", index_entries), ("mode", b"submodule-worktree")),
        pathspecs=(),
        paths=(*tracked, *untracked),
        repo=path,
    )


def _file_blob_id(path: Path, expected_size: int, algorithm: str) -> str:
    """Stream raw worktree bytes using Git framing, without filters or subprocesses."""
    if algorithm not in {"sha1", "sha256"}:
        msg = "Git source identity requires sha1 or sha256"
        raise ValueError(msg)
    digest = hashlib.new(algorithm, f"blob {expected_size}\0".encode(), usedforsecurity=False)
    bytes_read = 0
    with path.open("rb") as stream:
        while chunk := stream.read(_CHUNK_SIZE):
            digest.update(chunk)
            bytes_read += len(chunk)
    if bytes_read != expected_size:
        msg = f"file changed while capturing scope: {path}"
        raise RuntimeError(msg)
    return digest.hexdigest()


def _linked_parent(repo: Path, relative: str) -> bool:
    """Stop at the first link, before even statting a child outside the checkout."""
    parent = repo
    for part in Path(relative).parts[:-1]:
        parent /= part
        if parent.is_symlink():
            return True
    return False


def _update_regular_file(digest: _Digest, path: Path, metadata: os.stat_result, algorithm: str) -> str:
    """Hash a regular file and detect concurrent modification."""
    mode = b"100755" if metadata.st_mode & stat.S_IXUSR else b"100644"
    _update_part(digest, "mode", mode)
    oid = _file_blob_id(path, metadata.st_size, algorithm)
    identity = GitPathIdentity(algorithm, mode.decode(), oid).serialize()
    _update_part(digest, "git-object", identity.encode())
    final_metadata = path.lstat()
    if (final_metadata.st_mode, final_metadata.st_size, final_metadata.st_mtime_ns) != (metadata.st_mode, metadata.st_size, metadata.st_mtime_ns):
        message = f"file changed while capturing scope: {path}"
        raise RuntimeError(message)
    return identity


def _update_directory(digest: _Digest, git: str, repo: Path, relative: str) -> str:
    """Distinguish a tracked submodule from a file replaced by a directory."""
    path = repo / relative
    index_entry = _index_entry(git, repo, relative)
    if not _is_gitlink(index_entry):
        # Git records the replacement directory's children as separate paths.
        _update_part(digest, "mode", b"deleted")
        return "absent"
    if not (path / ".git").exists():
        if any(path.iterdir()):
            message = f"nonempty gitlink directory has no repository metadata: {relative}"
            raise RuntimeError(message)
        _update_part(digest, "mode", b"160000-unchecked-out")
        _update_part(digest, "gitlink-index", index_entry)
        return "submodule:" + sha256(index_entry)
    _update_part(digest, "mode", b"160000")
    _update_part(digest, "gitlink-index", index_entry)
    submodule = _submodule_fingerprint(git, path)
    _update_part(digest, "gitlink-worktree", submodule.encode())
    return "submodule:" + sha256(index_entry + submodule.encode())


def _update_worktree_path(digest: _Digest, git: str, repo: Path, relative: str, algorithm: str) -> str:
    """Bind one path to its native Git mode/object identity without writing objects."""
    path = repo / relative
    _update_part(digest, "path", os.fsencode(relative))
    if _linked_parent(repo, relative):
        _update_part(digest, "mode", b"deleted")
        return "absent"
    try:
        metadata = path.lstat()
    except FileNotFoundError, NotADirectoryError:
        index_entry = _index_entry(git, repo, relative)
        if _is_gitlink(index_entry):
            _update_part(digest, "mode", b"160000-unchecked-out")
            _update_part(digest, "gitlink-index", index_entry)
            identity = "submodule:" + sha256(index_entry)
        else:
            _update_part(digest, "mode", b"deleted")
            identity = "absent"
        return identity

    if stat.S_ISLNK(metadata.st_mode):
        _update_part(digest, "mode", b"120000")
        target = os.readlink(path)  # noqa: PTH115 - Git stores literal link bytes, including ./ and trailing slashes.
        identity = GitPathIdentity(algorithm, "120000", git_object_id("blob", os.fsencode(target), algorithm)).serialize()
        _update_part(digest, "git-object", identity.encode())
        return identity
    if stat.S_ISREG(metadata.st_mode):
        return _update_regular_file(digest, path, metadata, algorithm)
    if stat.S_ISDIR(metadata.st_mode):
        return _update_directory(digest, git, repo, relative)
    message = f"unsupported filesystem entry in review scope: {relative}"
    raise RuntimeError(message)


@timed_phase("worktree_content_and_modes")
def _worktree_fingerprint(  # noqa: PLR0913 - optional path identities share the canonical fingerprint traversal.
    *,
    git: str,
    identity: Sequence[tuple[str, bytes]],
    pathspecs: Sequence[str],
    paths: Sequence[str],
    repo: Path,
    path_fingerprints: dict[str, str] | None = None,
) -> str:
    """Hash the selected worktree state from canonical path content and modes."""
    digest = hashlib.sha256()
    algorithm = _decode(_run_git(git, repo, ("rev-parse", "--show-object-format")))
    for label, value in identity:
        _update_part(digest, label, value)
    _update_part(digest, "requested-paths", json.dumps(pathspecs, separators=(",", ":")).encode())
    for relative in sorted(set(paths)):
        path_identity = _update_worktree_path(digest, git, repo, relative, algorithm)
        if path_fingerprints is not None:
            path_fingerprints[relative] = path_identity
    return digest.hexdigest()


@timed_phase("staged_identity")
def _staged_fingerprint(*, entries: bytes, head: str, pathspecs: Sequence[str], paths: Sequence[str]) -> str:
    """Hash the selected index state from canonical mode and object identities."""
    digest = hashlib.sha256()
    _update_part(digest, "head", head.encode())
    _update_part(digest, "mode", b"staged")
    _update_part(digest, "requested-paths", json.dumps(pathspecs, separators=(",", ":")).encode())
    for relative in sorted(set(paths)):
        _update_part(digest, "path", os.fsencode(relative))
    if pathspecs and "." not in pathspecs:
        names = {os.fsencode(path) for path in pathspecs}
        directories = tuple(name + b"/" for name in names)
        entries = b"".join(
            record + b"\0" for record in entries.split(b"\0") if record and ((name := record.partition(b"\t")[2]) in names or name.startswith(directories))
        )
    _update_part(digest, "index-entries", entries)
    return digest.hexdigest()


def _worktree_line_details(path: Path, expected: str, *, markdown: bool) -> tuple[int | None, bool]:
    """Count and parse exactly the bytes matching the selected worktree object."""
    if expected == "absent":
        return None, False
    if expected.startswith("submodule:"):
        return 0, False
    entry = GitPathIdentity.parse(expected)
    if entry.mode not in {"100644", "100755"}:
        return 0, False
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        msg = f"captured source changed while deriving path line bounds: {path}"
        raise RuntimeError(msg)
    digest = hashlib.new(entry.algorithm, f"blob {metadata.st_size}\0".encode(), usedforsecurity=False)
    newlines = 0
    bytes_read = 0
    last_byte = b""
    with path.open("rb") as stream, tempfile.SpooledTemporaryFile(max_size=_CHUNK_SIZE) if markdown else nullcontext(None) as document:
        while chunk := stream.read(_CHUNK_SIZE):
            digest.update(chunk)
            if document is not None:
                document.write(chunk)
            newlines += chunk.count(b"\n")
            bytes_read += len(chunk)
            last_byte = chunk[-1:]
        if bytes_read != metadata.st_size or digest.hexdigest() != entry.object_id:
            msg = f"captured source changed while deriving path line bounds: {path}"
            raise RuntimeError(msg)
        if document is not None:
            document.seek(0)
        return newlines + int(bytes_read > 0 and last_byte != b"\n"), document is not None and _contains_python_fence(document)


def _blob_entries(inventory: bytes, *, staged: bool, require_resolved: set[str] | None = None) -> dict[str, tuple[bytes, bytes]]:
    """Read one tree/index inventory; unresolved index stages have no current blob."""
    entries = {}
    for record in inventory.split(b"\0"):
        if not record:
            continue
        metadata, relative = record.split(b"\t", 1)
        mode, second, third = metadata.split()
        if staged:
            if third != b"0":
                if require_resolved is not None and os.fsdecode(relative) in require_resolved:
                    msg = f"staged capture has an unresolved index entry for {os.fsdecode(relative)}"
                    raise ValueError(msg)
                continue
            object_id = second
        else:
            object_id = third
        entries[os.fsdecode(relative)] = (mode, object_id)
    return entries


def _batch_blob_size(record: bytes, object_id: bytes) -> int:
    """Require an exact blob identity and decimal byte size in either batch protocol."""
    fields = record.split()
    if len(fields) != 3 or fields[:2] != [object_id, b"blob"] or not fields[2].isdigit():
        message = "could not parse captured Git batch blob identity"
        raise RuntimeError(message)
    return int(fields[2])


def _blob_batches(git: str, repo: Path, object_ids: Sequence[bytes]) -> Generator[tuple[tuple[bytes, int], ...]]:
    """Bound aggregate payload bytes; preserve single reads of oversized blobs."""
    pending: list[tuple[bytes, int]] = []
    pending_bytes = 0
    for identities in batched(dict.fromkeys(object_ids), 1024, strict=False):
        output = _run_git(git, repo, ("cat-file", "--batch-check"), payload=b"\n".join(identities) + b"\n")
        records = output.split(b"\n")
        if len(records) != len(identities) + 1 or records[-1] != b"":
            message = "invalid captured Git batch metadata"
            raise RuntimeError(message)
        for object_id, record in zip(identities, records[:-1], strict=True):
            size = _batch_blob_size(record, object_id)
            if pending and (len(pending) == 64 or pending_bytes + size > _BLOB_BATCH_BYTES):
                yield tuple(pending)
                pending = []
                pending_bytes = 0
            pending.append((object_id, size))
            pending_bytes += size
    if pending:
        yield tuple(pending)


def _batch_blob_line_bounds(git: str, repo: Path, object_ids: Sequence[bytes], *, markdown: dict[bytes, bool] | None = None) -> dict[bytes, int]:
    """Count exact immutable blobs without combining unbounded payloads in memory."""
    bounds = {}
    for batch in _blob_batches(git, repo, object_ids):
        output = _run_git(git, repo, ("cat-file", "--batch"), payload=b"\n".join(oid for oid, _size in batch) + b"\n")
        offset = 0
        for object_id, expected_size in batch:
            header_end = output.find(b"\n", offset)
            if header_end < offset:
                message = "could not parse captured Git batch blob identity"
                raise RuntimeError(message)
            size = _batch_blob_size(output[offset:header_end], object_id)
            if size != expected_size:
                message = "captured Git batch blob size changed"
                raise RuntimeError(message)
            start, end = header_end + 1, header_end + 1 + size
            if end >= len(output) or output[end : end + 1] != b"\n":
                message = "truncated captured Git batch blob"
                raise RuntimeError(message)
            bounds[object_id] = output.count(b"\n", start, end) + int(end > start and output[end - 1 : end] != b"\n")
            if markdown is not None and object_id in markdown:
                markdown[object_id] = _contains_python_fence(io.BytesIO(output[start:end]))
            offset = end + 1
        if offset != len(output):
            message = "unexpected trailing captured Git batch bytes"
            raise RuntimeError(message)
    return bounds


def _git_blob_line_bounds(
    git: str, repo: Path, entries: dict[str, tuple[bytes, bytes]], paths: Sequence[str], python_examples: set[str] | None = None
) -> dict[str, int]:
    """Derive path bounds from one inventory and exact immutable blob contents."""
    selected = {path: entries[path] for path in paths if path in entries}
    regular = {path: oid for path, (mode, oid) in selected.items() if mode in {b"100644", b"100755"}}
    markdown = {path: oid for path, oid in regular.items() if python_examples is not None and Path(path).suffix.lower() in MARKDOWN_SUFFIXES}
    examples = dict.fromkeys(markdown.values(), False)
    bounds = _batch_blob_line_bounds(git, repo, list(regular.values()), markdown=examples)
    if python_examples is not None:
        python_examples.update(path for path, oid in markdown.items() if examples[oid])
    return {path: bounds[object_id] if mode in {b"100644", b"100755"} else 0 for path, (mode, object_id) in selected.items()}


def _missing_line_identity(git: str, repo: Path, staged_index: bytes | None, relative: str) -> RuntimeError:
    """A newly staged path can be absent from both the retained index and HEAD."""
    if staged_index is not None:
        _verify_index(staged_index, _run_git(git, repo, ("ls-files", "--stage", "-z")))
    return RuntimeError(f"captured path has no current or base-side source identity: {relative}")


@timed_phase("line_bounds")
def _captured_path_line_bounds(  # noqa: PLR0913 - the retained index and immutable base independently determine staged line bounds.
    *, git: str, repo: Path, mode: str, revisions: Sequence[str], paths: Sequence[str], staged_index: bytes | None, scope_identities: Mapping[str, str]
) -> tuple[dict[str, int], list[str]]:
    """Derive addressable lines and Markdown Python examples from the captured source sides."""
    if not paths:
        return {}, []
    python_examples: set[str] = set()
    pure_baseline = mode == "baseline" and len(revisions) == 1
    git_bounds = []
    for revision in dict.fromkeys(revisions):
        inventory = _run_git(git, repo, ("ls-tree", "-r", "-z", revision))
        git_bounds.append(_git_blob_line_bounds(git, repo, _blob_entries(inventory, staged=False), paths, None if pure_baseline else python_examples))
    # A baseline normally measures HEAD and the worktree. A staged addition
    # missing from both can only be inspected in the captured index.
    index_paths = [path for path in paths if scope_identities[path] == "absent" and path not in git_bounds[0]] if pure_baseline else paths
    if staged_index is not None and index_paths:
        entries = _blob_entries(staged_index, staged=True, require_resolved=set(index_paths) if mode == "staged" else None)
        git_bounds.append(_git_blob_line_bounds(git, repo, entries, index_paths, python_examples))
    bounds: dict[str, int] = {}
    for relative in paths:
        current = None
        if mode != "staged":
            scan_markdown = relative not in python_examples and Path(relative).suffix.lower() in MARKDOWN_SUFFIXES
            try:
                current, has_example = _worktree_line_details(repo / relative, scope_identities[relative], markdown=scan_markdown)
            except (FileNotFoundError, NotADirectoryError) as error:
                msg = f"captured source changed while deriving path line bounds: {relative}"
                raise RuntimeError(msg) from error
            if has_example:
                python_examples.add(relative)
        candidates = [side[relative] for side in git_bounds if relative in side]
        if current is not None:
            candidates.append(current)
        if not candidates:
            raise _missing_line_identity(git, repo, staged_index, relative)
        bounds[relative] = max(candidates)
    return bounds, sorted(python_examples)


@timed_phase("repository_state")
def _repository_state_snapshot(*, git: str, repo: Path, head: str, branch: str, captured_paths: Sequence[str]) -> tuple[dict[str, str], bytes, list[str]]:
    """Capture path identities, retained index bytes and selection membership."""
    # A path can move from untracked to tracked between two separate queries.
    selection = _decode_zlist(_run_git(git, repo, ("ls-files", "--cached", "--others", "--exclude-standard", "-z")))
    path_fingerprints: dict[str, str] = {}
    _worktree_fingerprint(
        git=git,
        identity=(("head", head.encode()), ("branch", branch.encode()), ("mode", b"repository-state")),
        pathspecs=(),
        paths=selection,
        repo=repo,
        path_fingerprints=path_fingerprints,
    )
    index_entries = _run_git(git, repo, ("ls-files", "--stage", "-z"))
    # Deleted branch/index paths remain in the review scope but not ls-files.
    for relative in sorted(set(captured_paths) - path_fingerprints.keys()):
        path_digest = hashlib.sha256()
        algorithm = _decode(_run_git(git, repo, ("rev-parse", "--show-object-format")))
        path_fingerprints[relative] = _update_worktree_path(path_digest, git, repo, relative, algorithm)
    return path_fingerprints, index_entries, sorted(set(selection))


def _branch_paths(git: str, repo: Path, head: str, merge_base: str, pathspecs: Sequence[str]) -> list[str]:
    """Include committed, staged, and working changes even when a later side undoes an earlier one."""
    paths = _diff_paths(repo, pathspecs, base=merge_base)
    paths.extend(_diff_paths(repo, pathspecs, base=merge_base, cached=True))
    if head != merge_base:
        changes = ("diff-tree", "-r", "--no-commit-id", "--no-renames", "--no-ext-diff", "--no-textconv", "--name-only", "-z", merge_base, head)
        paths.extend(_decode_zlist(_run_git(git, repo, _with_paths(changes, pathspecs))))
    return paths


class IndexChangedError(RuntimeError):
    """The staged entry inventory moved while a capture was being assembled."""


def live_index_fingerprint(repo: Path) -> str:
    """Detect staging after a capture without refreshing or writing the index."""
    return sha256(_run_git("git", repo, ("ls-files", "--stage", "-z")))


def _verify_index(expected: bytes, observed: bytes) -> None:
    """Reject a capture if Git's staged entry bytes changed during collection."""
    if expected != observed:
        message = "staged index changed during scope capture"
        raise IndexChangedError(message)


def _confirm_git_boundary(git: str, repo: Path, head: str, branch: str, expected_index: bytes) -> None:
    """Re-read the index, HEAD and branch before returning a capture."""
    _verify_index(expected_index, _run_git(git, repo, ("ls-files", "--stage", "-z")))
    if _decode(_run_git(git, repo, ("rev-parse", "HEAD"))) != head:
        message = "HEAD changed during scope capture"
        raise RuntimeError(message)
    if _decode(_run_git(git, repo, ("branch", "--show-current"))) != branch:
        message = "branch changed during scope capture"
        raise RuntimeError(message)


def _untracked_paths(git: str, repo: Path, pathspecs: Sequence[str]) -> list[str]:
    """List nonignored untracked paths within the literal selection."""
    return _decode_zlist(_run_git(git, repo, _with_paths(("ls-files", "--others", "--exclude-standard", "-z"), pathspecs)))


def _worktree_paths(git: str, repo: Path, head: str, pathspecs: Sequence[str]) -> tuple[list[str], list[str]]:
    """Read both the complete worktree delta and its nonignored untracked membership."""
    untracked = _untracked_paths(git, repo, pathspecs)
    return sorted(set(_diff_paths(repo, pathspecs, base=head)) | set(untracked)), untracked


def _scope_members(  # noqa: PLR0913 - the committed sides, selection mode and literal path restriction are independent.
    git: str, repo: Path, mode: CaptureMode, head: str, merge_base: str | None, *, pathspecs: Sequence[str], untracked: Sequence[str]
) -> tuple[list[str], list[str]]:
    """Return the full audit scope and any delivery subset within a baseline capture."""
    branch_paths = sorted(set(_branch_paths(git, repo, head, merge_base, pathspecs)).union(untracked)) if merge_base is not None else []
    if mode == "branch":
        return branch_paths, []
    if mode == "staged":
        return sorted(set(_diff_paths(repo, pathspecs, base=head, cached=True))), []
    if mode == "worktree":
        paths = _diff_paths(repo, pathspecs, base=head)
    else:
        paths = _decode_zlist(_run_git(git, repo, _with_paths(("ls-files", "-z"), pathspecs)))
        # Staged deletions disappear from ls-files but remain part of a repair.
        paths.extend(_decode_zlist(_run_git(git, repo, _with_paths(("ls-tree", "--name-only", "-r", "-z", head), pathspecs))))
    return sorted(set(paths).union(untracked, branch_paths)), branch_paths


def _verify_snapshot_paths(scope: dict[str, str], worktree: dict[str, str], repository: dict[str, str]) -> None:
    """Verify both sets of observed file identities against the repository-wide snapshot."""
    identities = repository.items()
    if not (scope.items() <= identities and worktree.items() <= identities):
        message = "captured source changed while deriving path line bounds or collecting the repository snapshot"
        raise RuntimeError(message)


def _capture_mode(value: str, base: str | None) -> CaptureMode:
    """Parse the capture mode and validate whether it supports a comparison base."""
    try:
        mode = CaptureMode(value)
    except ValueError as error:
        message = f"unsupported capture mode: {value}"
        raise RuntimeError(message) from error
    if base is not None and mode not in {CaptureMode.BRANCH, CaptureMode.BASELINE}:
        message = "--base is valid only with --mode branch or --mode baseline"
        raise RuntimeError(message)
    return mode


@timed_phase("scope_capture")
def _scope_data(git: str, repo: Path, mode: str, base: str | None, pathspecs: Sequence[str]) -> dict[str, object]:
    """Build the manifest fields for the requested review mode and path boundary."""
    mode = _capture_mode(mode, base)

    head = _decode(_run_git(git, repo, ("rev-parse", "HEAD")))
    branch = _decode(_run_git(git, repo, ("branch", "--show-current")))
    initial_index = _run_git(git, repo, ("ls-files", "--stage", "-z"))
    selected_untracked = [] if mode == "staged" else _untracked_paths(git, repo, pathspecs)

    base_ref: str | None = None
    merge_base: str | None = None

    if mode == "branch" or base is not None:
        if base is not None and (not base or base.startswith("-")):
            message = "--base requires a Git revision"
            raise ValueError(message)
        base_ref = _resolve_base(git, repo, base)
        merge_base = _decode(_run_git(git, repo, ("merge-base", head, base_ref)))
        if mode == "baseline":
            base_ref = merge_base  # Recaptures and repair epochs use this same delivery boundary.
    captured_scope_paths, delivery_paths = _scope_members(git, repo, mode, head, merge_base, pathspecs=pathspecs, untracked=selected_untracked)
    scope_identities: dict[str, str] = {}
    scope_identity = (("head", head.encode()), ("mode", mode.encode()), ("base-ref", (base_ref or "").encode()), ("merge-base", (merge_base or "").encode()))
    if mode == "staged":
        scope_fingerprint = _staged_fingerprint(entries=initial_index, head=head, pathspecs=pathspecs, paths=captured_scope_paths)
    else:
        scope_fingerprint = _worktree_fingerprint(
            git=git, identity=scope_identity, pathspecs=pathspecs, paths=captured_scope_paths, repo=repo, path_fingerprints=scope_identities
        )

    captured_path_line_bounds, python_examples = _captured_path_line_bounds(
        git=git,
        repo=repo,
        mode=mode,
        revisions=(head, merge_base) if merge_base is not None else (head,),
        paths=captured_scope_paths,
        staged_index=None if mode == "worktree" else initial_index,
        scope_identities=scope_identities,
    )
    worktree_identities: dict[str, str] = {}
    captured_worktree_paths, worktree_untracked = _worktree_paths(git, repo, head, pathspecs)
    worktree_identity = (("head", head.encode()), ("mode", b"worktree"), ("base-ref", b""), ("merge-base", b""))
    captured_worktree_fingerprint = _worktree_fingerprint(
        git=git, identity=worktree_identity, pathspecs=pathspecs, paths=captured_worktree_paths, repo=repo, path_fingerprints=worktree_identities
    )
    status = _status(repo, pathspecs)
    repository_path_fingerprints, index_entries, selection_paths = _repository_state_snapshot(
        git=git, repo=repo, head=head, branch=branch, captured_paths=(*captured_scope_paths, *captured_worktree_paths)
    )
    _verify_index(initial_index, index_entries)
    _verify_snapshot_paths(scope_identities, worktree_identities, repository_path_fingerprints)
    if _scope_members(git, repo, mode, head, merge_base, pathspecs=pathspecs, untracked=worktree_untracked) != (captured_scope_paths, delivery_paths):
        _confirm_git_boundary(git, repo, head, branch, index_entries)
        message = "staged index changed during scope capture" if mode == "staged" else "scope path membership changed during capture"
        raise RuntimeError(message)
    identity, paths, fingerprint = (
        (worktree_identity, captured_worktree_paths, captured_worktree_fingerprint)
        if mode == "staged"
        else (scope_identity, captured_scope_paths, scope_fingerprint)
    )
    confirmed = _worktree_fingerprint(git=git, identity=identity, pathspecs=pathspecs, paths=paths, repo=repo)
    final_worktree = _worktree_paths(git, repo, head, pathspecs)
    _confirm_git_boundary(git, repo, head, branch, index_entries)
    if confirmed != fingerprint:
        message = "captured source changed during final scope reconciliation"
        raise RuntimeError(message)
    if (mode != "staged" and selected_untracked != worktree_untracked) or final_worktree != (captured_worktree_paths, worktree_untracked):
        message = "worktree path membership changed during scope capture"
        raise RuntimeError(message)

    manifest = {
        "base_ref": base_ref,
        "branch": branch or None,
        "capture_mode": mode,
        **({"delivery_change_paths": delivery_paths} if mode == "baseline" and merge_base is not None else {}),
        "captured_path_line_bounds": captured_path_line_bounds,
        **({"captured_python_example_paths": python_examples} if python_examples else {}),
        "captured_scope_paths": captured_scope_paths,
        "captured_worktree_fingerprint": captured_worktree_fingerprint,
        "head": head,
        "index_fingerprint": sha256(index_entries),
        **({"staged_index_base64": base64.b64encode(index_entries).decode("ascii")} if mode == "staged" else {}),
        "merge_base": merge_base,
        "repository_root": os.fspath(repo),
        "repository_path_fingerprints": repository_path_fingerprints,
        "repository_selection_paths": selection_paths,
        # Symlink hashes bind link text, not bytes read through the link. Record
        # traversal separately so later proof replay never consults the live tree.
        "repository_symlink_paths": [
            relative for relative in sorted(repository_path_fingerprints) if _linked_parent(repo, relative) or (repo / relative).is_symlink()
        ],
        "repository_state_format": SNAPSHOT_FORMAT,
        "requested_paths": list(pathspecs),
        "scope_fingerprint": scope_fingerprint,
        "status": status,
        "untracked_paths": selected_untracked,
    }
    snapshot = snapshot_from_observations(manifest)
    manifest["repository_state_fingerprint"] = snapshot.repository_state_fingerprint
    manifest["repository_git_tree_id"] = snapshot.git_tree_id
    return manifest


def committed_tree_entries(git: str, repo: Path, revision: str) -> Generator[tuple[bytes, bytes, GitPathIdentity]]:
    """Yield each raw path, Git object kind, and mode-bound identity in tree order."""
    algorithm = _decode(_run_git(git, repo, ("rev-parse", "--show-object-format")))
    for record in _run_git(git, repo, ("ls-tree", "-r", "-z", revision)).split(b"\0"):
        if record:
            metadata, path = record.split(b"\t", 1)
            mode, kind, object_id = metadata.split()
            yield path, kind, GitPathIdentity(algorithm, mode.decode("ascii"), object_id.decode("ascii"))


def _committed_gitlink(git: str, repo: Path, relative: str, identity: GitPathIdentity) -> tuple[str, str | None]:
    """Reconstruct a clean gitlink identity from the parent's immutable commit."""
    index_entry = f"160000 {identity.object_id} 0\t".encode() + os.fsencode(relative) + b"\0"
    path = repo / relative
    if not path.exists() or (path.is_dir() and not any(path.iterdir())):
        return "submodule:" + sha256(index_entry), None
    # A different checkout can lack the target commit. It cannot prove clean.
    if not path.is_dir() or _try_git(git, path, ("cat-file", "-e", f"{identity.object_id}^{{commit}}")) is None:
        return identity.serialize(), None
    entries = {os.fsdecode(raw): entry for raw, _kind, entry in committed_tree_entries(git, path, identity.object_id)}
    index_entries = b"".join(f"{entry.mode} {entry.object_id} 0\t".encode() + os.fsencode(name) + b"\0" for name, entry in entries.items())
    digest = hashlib.sha256()
    for label, value in (("head", identity.object_id.encode()), ("index-entries", index_entries), ("mode", b"submodule-worktree")):
        _update_part(digest, label, value)
    _update_part(digest, "requested-paths", b"[]")
    for name in sorted(entries):
        entry = entries[name]
        _update_part(digest, "path", os.fsencode(name))
        if entry.mode == "160000":
            _nested_identity, nested = _committed_gitlink(git, path, name, entry)
            if nested is None and (path / name / ".git").exists():
                return identity.serialize(), None
            _update_part(digest, "mode", b"160000" if nested is not None else b"160000-unchecked-out")
            _update_part(digest, "gitlink-index", f"160000 {entry.object_id} 0\t".encode() + os.fsencode(name) + b"\0")
            if nested is not None:
                _update_part(digest, "gitlink-worktree", nested.encode())
        else:
            _update_part(digest, "mode", entry.mode.encode())
            _update_part(digest, "git-object", entry.serialize().encode())
    clean = digest.hexdigest()
    return "submodule:" + sha256(index_entry + clean.encode()), clean


def committed_path_identities(git: str, repo: Path, revision: str, paths: set[str] | None = None) -> dict[str, str]:
    """Read committed path identities, reconstructing selected gitlinks from their trees."""
    committed = {}
    for raw, _kind, identity in committed_tree_entries(git, repo, revision):
        path = os.fsdecode(raw)
        if paths is None or path in paths:
            committed[path] = _committed_gitlink(git, repo, path, identity)[0] if identity.mode == "160000" else identity.serialize()
    return committed


def selected_path_states(capture: dict[str, Any]) -> dict[str, set[str]]:
    """Partition selected paths using the selected side and only the captured comparison commits."""
    selected = set(capture["captured_scope_paths"])
    if capture["capture_mode"] == "staged":
        snapshot = source_snapshot(capture)
        if not isinstance(snapshot, StagedIndexSnapshot):
            msg = "staged scope requires a retained index"
            raise ValueError(msg)
        present = selected.intersection(_blob_entries(snapshot.retained_index, staged=True, require_resolved=selected))
    else:
        present = {path for path, identity in dict(capture["repository_path_fingerprints"]).items() if path in selected and identity != "absent"}
    missing = selected - present
    deleted: set[str] = set()
    if missing:
        git = shutil.which("git")
        for revision in dict.fromkeys((capture.get("merge_base"), capture.get("head"))):
            if not revision or deleted == missing:
                continue
            if git is None or not GIT_OBJECT_ID_RE.fullmatch(revision):
                msg = "scope comparison requires Git and an immutable commit ID"
                raise ValueError(msg)
            tree = _run_git(git, Path(capture["repository_root"]), ("ls-tree", "-r", "-z", "--name-only", revision))
            deleted.update(missing.intersection(_decode_zlist(tree)))
    return {"present": present, "deleted": deleted, "other_absent": missing - deleted}


def captured_head_changes(git: str, repo: Path, manifest: Mapping[str, Any]) -> tuple[str, ...]:
    """Compare captured raw identities with immutable HEAD, bypassing clean filters."""
    snapshot = source_snapshot(dict(manifest))
    committed = committed_path_identities(git, repo, manifest["head"], set(snapshot.captured_scope_paths))
    fingerprints = dict(snapshot.repository_path_fingerprints)
    return tuple(path for path in snapshot.captured_scope_paths if fingerprints[path] != committed.get(path, "absent"))


def _parser() -> argparse.ArgumentParser:
    """Create the command-line parser."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".", help="Path inside the Git repository")
    parser.add_argument("--mode", choices=tuple(CaptureMode), default=CaptureMode.BRANCH, help="Review scope to fingerprint")
    parser.add_argument("--base", help="Comparison base for a branch review or an optional delivery comparison within a baseline")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--path", action="append", default=[], help="Path relative to --repo or absolute path boundary. Repeat for multiple paths.")
    selection.add_argument("--paths-from-capture", type=Path, help="Original capture containing a retained list of requested paths")
    parser.add_argument("--paths-digest", help="Required SHA-256 identity of the retained path selection")
    parser.add_argument("--output", type=Path, help="Atomically save the complete capture outside the repository and print a compact receipt")
    parser.add_argument("--timings", action="store_true", help="Write inclusive phase/Git timings to stderr, separately from source evidence")
    parser.add_argument("--retry-index-race", action="store_true", help="Retry one interrupted worktree observation without repeating validation")
    return parser


@timed_phase("persistence")
def persist_capture(manifest: dict[str, Any], output: Path) -> dict[str, Any]:
    """Write the manifest to output and return its digest and fingerprint receipt.

    Resolve relative output from the current directory. Both files must be outside
    the reviewed repository. Write the manifest first and its .receipt.json sibling
    second, so an identical retry can finish a missing receipt.
    """
    from review_graph_runtime import _write_bytes_atomically_once  # noqa: PLC0415 - shared durable artifact writer, loaded only for persistence.

    snapshot = source_snapshot(manifest)
    path = output.absolute()
    if path.resolve() != path or path.is_relative_to(Path(snapshot.repository_root)):
        msg = "capture output must be an absolute external artifact path without symlinks"
        raise ValueError(msg)
    content = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode()
    receipt = {
        "schema_version": 1,
        "capture_path": str(path),
        "capture_digest": "sha256:" + sha256(content),
        "scope_fingerprint": snapshot.scope_fingerprint,
        "captured_worktree_fingerprint": snapshot.captured_worktree_fingerprint,
        "repository_state_fingerprint": snapshot.repository_state_fingerprint,
    }
    _write_bytes_atomically_once(path, content, mode=0o444)
    _write_bytes_atomically_once(path.with_suffix(".receipt.json"), (json.dumps(receipt, sort_keys=True) + "\n").encode(), mode=0o444)
    return receipt


def main() -> int:
    """Print the scope manifest as JSON, or persist it and print its receipt with --output."""
    from review_graph_session import verify_current_snapshot  # noqa: PLC0415 - verify frozen resources before parsing the command.

    with collect_timings() as timing:
        code = 1
        try:
            try:
                with phase("runtime_verification"):
                    verify_current_snapshot()
                arguments = _parser().parse_args()
                check_helper_compatibility()
            except (OSError, TypeError, ValueError, KeyError) as error:  # fmt: skip
                print(f"capture_scope.py: {error}", file=sys.stderr)
                code = 2
                return code
            code = _capture_main(arguments)
            return code
        except SystemExit as error:
            code = error.code if isinstance(error.code, int) else int(error.code is not None)
            raise
        finally:
            if "--timings" in sys.argv[1:]:
                print(json.dumps(timing.as_raw(code), sort_keys=True), file=sys.stderr)


def _capture_main(arguments: argparse.Namespace) -> int:
    """Capture and publish only successful observations."""
    git = shutil.which("git")
    if git is None:
        print("capture_scope.py: git is unavailable", file=sys.stderr)
        return 2

    try:
        requested_repo = Path(os.path.abspath(arguments.repo))  # noqa: PTH100 - preserve a user-provided symlink alias for path translation.
        with phase("git_discovery"):
            root = Path(_decode(_run_git(git, requested_repo, ("rev-parse", "--show-toplevel"))))
            if (arguments.paths_from_capture is None) != (arguments.paths_digest is None):
                msg = "--paths-from-capture and --paths-digest must be supplied together"
                raise ValueError(msg)
            pathspecs = (
                CaptureSelection(arguments.paths_from_capture, arguments.paths_digest).read()
                if arguments.paths_from_capture is not None
                else _normalize_pathspecs(root, requested_repo, arguments.path)
            )
        try:
            manifest = _scope_data(git, root, arguments.mode, arguments.base, pathspecs)
        except IndexChangedError:
            if not arguments.retry_index_race or arguments.mode == CaptureMode.STAGED:
                raise
            manifest = _scope_data(git, root, arguments.mode, arguments.base, pathspecs)
            print("capture_scope.py: observed a stable index after one retry.", file=sys.stderr)
        result = persist_capture(manifest, arguments.output) if arguments.output is not None else manifest
    except IndexChangedError as error:
        from review_graph_results import EvaluationRejection, RejectionKind  # noqa: PLC0415 - keep the success path lazy.

        print(json.dumps({"error": str(error), "rejection": EvaluationRejection(RejectionKind.STALE_CAPTURE).as_dict()}), file=sys.stderr)
        return 2
    except (ExecutableNotFoundError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"capture_scope.py: {format_exception_diagnostics(error)}", file=sys.stderr)
        return 2

    with phase("serialization"):
        print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
