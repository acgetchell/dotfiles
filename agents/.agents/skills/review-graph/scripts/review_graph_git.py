"""Semantic Git dependencies and content-equivalent staging decisions."""

import re
import shlex
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from review_graph_artifact_read import OPERATIONS, ArtifactRead
from review_graph_discovery import changed_discovery
from review_graph_handoffs import literal_command_words
from review_graph_instruction_delta import effective_units
from review_graph_integrity import GIT_OBJECT_ID_RE, MAX_NATIVE_IDENTIFIER_LENGTH
from review_graph_read_provenance import JsonRead, bound_jq_inputs, verify_runtime_inputs
from review_graph_reads import bound_read_operands, ledger_commands, source_read_operands
from review_graph_selection import CaptureSelection, branch_sides_command

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from review_graph_reuse import MetadataTransition

_DIFF_OPTIONS = frozenset(
    {
        "--cached",
        "--staged",
        "--stat",
        "--numstat",
        "--shortstat",
        "--name-only",
        "--name-status",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "--patch",
        "--raw",
        "--summary",
        "--check",
        "--exit-code",
        "--quiet",
        "--binary",
        "--full-index",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "-p",
        "-s",
        "-U0",
        "-z",
        "HEAD",
    }
)


def _source_discovery_command(command: str) -> bool:
    """Recognize plain local diffs; never interpret arbitrary shell or Git options."""
    try:
        words = literal_command_words(command)
    except ValueError:
        return False
    if words[:2] == ["git", "--no-pager"]:
        words.pop(1)
    if words[:3] == ["git", "-c", "diff.autoRefreshIndex=false"]:
        del words[1:3]
    literal = words[:2] == ["git", "--literal-pathspecs"]
    if literal:
        words.pop(1)
    if words[:2] != ["git", "diff"]:
        return False
    args = words[2:]
    boundary = args.index("--") if "--" in args else len(args)
    return all(arg in _DIFF_OPTIONS or re.fullmatch(r"(?:-U|--unified=)\d+", arg) for arg in args[:boundary]) and all(
        path and not PurePosixPath(path).is_absolute() and ".." not in PurePosixPath(path).parts and (literal or not path.startswith(":"))
        for path in args[boundary + 1 :]
    )


def validate_git_dependencies(payload: dict[str, Any]) -> None:
    """Check semantic declarations against the actual command ledger after schema validation."""
    commands = payload.get("commands_executed", [])
    declared: set[str] = set()
    for dependency in payload.get("git_dependencies", []):
        command = dependency.get("command")
        if not dependency["reason"].strip():
            msg = "git_dependencies require a substantive reason"
            raise ValueError(msg)
        if command is not None:
            if command not in commands or command in declared:
                msg = "git_dependencies commands must occur exactly once in declarations and match commands_executed"
                raise ValueError(msg)
            declared.add(command)
        if dependency["kind"] == "source-discovery" and (command is None or not _source_discovery_command(command)):
            msg = (
                "source-discovery requires a plain local git diff command (optional HEAD, --cached/--staged, and -- relative/path); "
                "split compound invocations into separate command ledger entries. For a branch/revision diff such as git diff origin/main, "
                "declare kind=head with the exact executed command and a reason; use index/history for those semantic dependencies"
            )
            raise ValueError(msg)


def _unknown_command(command: str, runtime_inputs: dict[str, str]) -> str | None:
    if any(bound_jq_inputs(line, runtime_inputs) for line in ledger_commands(command)):
        return "Unsupported jq query on a bound input."
    if source_read_operands(command) is not None:
        return None
    if JsonRead.parse(command):
        return "The jq input path is not bound to this node."
    return "The command has no verified source-only dependency classification."


def _command_blocker(command: str, reason: str) -> dict[str, str]:
    """Distinguish an attempted known inspection from an unknown command without granting reuse."""
    try:
        words = literal_command_words(command)
    except ValueError:
        words = []
    if "--capture" in words:
        start = words.index("--capture")
        tail = words[start:]
        if (
            start
            and PurePosixPath(words[start - 1]).name == "review_graph_artifact_read.py"
            and len(tail) >= 6
            and tail[2] == "--source-state"
            and tail[4] in OPERATIONS
        ):
            return {
                "reason_code": "unverified-artifact-read",
                "command": command,
                "reason": f"{tail[4]} failed or could not be verified. Inspect its diagnostic.",
            }
    return {"reason_code": "unclassified-command", "command": command, "reason": reason}


def git_dependency_blockers(record: dict[str, Any]) -> list[dict[str, str]]:
    """Explain every metadata-sensitive judgment or unclassified executed command."""
    blockers: list[dict[str, str]] = []
    declared = {dependency["command"] for dependency in record.get("git_dependencies", []) if "command" in dependency}
    blockers.extend(
        {"reason_code": "semantic-git-dependency", "dependency": dependency["kind"], **dependency}
        for dependency in record.get("git_dependencies", [])
        if dependency["kind"] != "source-discovery"
    )
    runtime_inputs = dict(record.get("runtime_inputs", ()))
    declared.update(record.get("protocol_commands", ()))
    blockers.extend(
        _command_blocker(command, reason)
        for command in record.get("commands_executed", [])
        if command not in declared and (reason := _unknown_command(command, runtime_inputs)) is not None
    )
    return blockers


def audit_git_context(record: dict[str, Any]) -> dict[str, Any]:
    """Retain audit-wide dependencies; no unit-specific Git attribution exists."""
    return {key: record[key] for key in ("git_dependencies", "commands_executed", "runtime_inputs", "protocol_commands", "artifact_reads") if record.get(key)}


def _inherited_metadata_context(record: dict[str, Any], root: PurePosixPath) -> dict[str, Any] | None:
    """Reconstruct the original Git context for reused coverage units, returning None when there is no reuse."""
    context = record.get("coverage_reuse")
    if not context:
        return None
    decisions = effective_units(context)
    units = [unit for unit in decisions if unit["disposition"] == "reused"]
    if not units:
        return None
    original = context.get("original_git_context", {})
    rechecked = rechecked_only_paths(decisions, root)
    return {
        **original,
        **(
            {
                "artifact_reads": [
                    proof for proof in original["artifact_reads"] if proof["operation"] == "cargo-manifest" or root / proof["path"] not in rechecked
                ]
            }
            if "artifact_reads" in original
            else {}
        ),
        "evidence_id": context["evidence_id"],
        "files_inspected": sorted({*unit["owned_paths"] for unit in units}),
        "nearby_contract_owners": sorted({*unit["dependency_paths"] for unit in units}),
    }


def rechecked_only_paths(units: Sequence[dict[str, Any]], root: PurePosixPath) -> set[PurePosixPath]:
    """Identify dependencies exclusive to fresh units, keeping shared and unassigned reads."""
    rechecked: set[PurePosixPath] = set()
    inherited: set[PurePosixPath] = set()
    for unit in units:
        selected = inherited if unit["disposition"] == "reused" else rechecked
        selected.update(root / path for path in (*unit["owned_paths"], *unit["dependency_paths"]))
    return rechecked - inherited


def _artifact_blockers(record: dict[str, Any], transition: MetadataTransition) -> list[dict[str, str]]:
    """Keep each verified artifact tied to its original captured source."""
    blockers = []
    for raw in record.get("artifact_reads", []):
        proof = ArtifactRead.parse(raw)
        try:
            proof.verify_source(transition.before)
            proof.verify_source(transition.after)
        except ValueError as error:
            blockers.append({"reason_code": "unproven-source-read", "path": proof.path, "reason": str(error)})
    return blockers


def _metadata_context_blockers(record: dict[str, Any], transition: MetadataTransition) -> list[dict[str, str]]:
    """Identify Git dependencies whose recorded assumptions no longer hold across the metadata transition."""
    blockers = git_dependency_blockers(record)
    if transition.before.repository_selection_paths != transition.after.repository_selection_paths:
        blockers.extend(
            {"reason_code": "unproven-source-read", "command": command, "reason": "The captured path discovery selection changed."}
            for command in record.get("protocol_commands", [])
            if changed_discovery(command, transition.before, transition.after)
        )
    blockers.extend(_artifact_blockers(record, transition))
    if transition.before.capture_mode == "branch" and transition.before.merge_base == transition.after.merge_base:
        blockers = [
            blocker
            for blocker in blockers
            if not (
                blocker.get("dependency") == "head"
                and fixed_branch_comparison(blocker.get("command", ""), transition.before.merge_base, transition.before.requested_paths)
            )
        ]
    paths = set(record.get("files_inspected", [])) | set(record.get("nearby_contract_owners", []))
    paths.update(path for command in record.get("commands_executed", []) for path in bound_read_operands(command, record.get("protocol_commands", [])))
    bindings = tuple(tuple(item) for item in record.get("runtime_inputs", []))
    try:
        verify_runtime_inputs(bindings, transition.before.repository_root)
    except (OSError, ValueError) as error:
        blockers.append({"reason_code": "unproven-runtime-read", "reason": str(error)})
    else:
        paths.difference_update(path for path, _digest in bindings)
    before = dict(transition.before.repository_path_fingerprints)
    after = dict(transition.after.repository_path_fingerprints)
    root = PurePosixPath(transition.before.repository_root)
    for path in sorted(paths):
        relative = PurePosixPath(path)
        if relative.is_relative_to(root):
            relative = relative.relative_to(root)
        key = str(relative)
        if ".." in relative.parts or key not in before or before.get(key) != after.get(key):
            blockers.append({"reason_code": "unproven-source-read", "path": path, "reason": "The read is outside the unchanged captured path identities."})
        elif any(key in snapshot.repository_symlink_paths for snapshot in (transition.before, transition.after)):
            blockers.append({"reason_code": "unproven-source-read", "path": path, "reason": "The capture does not prove a read without symlink traversal."})
    return blockers


def _fixed_diff_words(words: list[str], base: str | None, *, staged: bool) -> bool:
    """Require a plain diff against one fixed commit and exactly the selected Git side."""
    options = words[: words.index("--")] if "--" in words else words
    return (
        base is not None
        and GIT_OBJECT_ID_RE.fullmatch(base) is not None
        and options.count(base) == 1
        and "HEAD" not in options
        and options.count("--cached") + options.count("--staged") == int(staged)
        and _source_discovery_command(shlex.join(["HEAD" if word == base else word for word in words]))
    )


def literal_diff_base(prefix: list[str], *, staged: bool = False) -> str | None:
    """Recognize an immutable-base comparison for exactly the requested Git side."""
    revisions = [arg for arg in prefix if GIT_OBJECT_ID_RE.fullmatch(arg)]
    if len(revisions) != 1 or "--literal-pathspecs" not in prefix or "--" in prefix:
        return None
    base = revisions[0]
    return base if _fixed_diff_words(prefix, base, staged=staged) else None


def _selected_diff(command: str, *, staged: bool = False) -> tuple[str, CaptureSelection] | None:
    """Recognize the current runtime's exact command for a manifest-backed diff."""
    if "--paths-from-capture" not in command:
        return None
    try:
        words = literal_command_words(command)
        selection = CaptureSelection.from_tail(words)
        if selection is None or len(words) < 7:
            return None
        prefix = shlex.split(words[-5])
    except ValueError:
        return None
    base = literal_diff_base(prefix, staged=staged)
    return (base, selection) if base is not None and command == selection.diff_command(prefix) else None


def fixed_branch_comparison(command: str, base: str | None, requested_paths: Sequence[str] | None = None) -> bool:
    """Check the immutable base and, for a manifest-backed diff, its retained path selection.

    Inline diffs may select a subset of files. Use covers_captured_worktree to check their coverage.
    """
    if base is None or GIT_OBJECT_ID_RE.fullmatch(base) is None:
        return False
    if retained := _selected_diff(command):
        revision, reference = retained
        try:
            paths = reference.read()
        except OSError, ValueError:
            return False
        return revision == base and (requested_paths is None or paths == list(requested_paths))
    try:
        words = literal_command_words(command)
    except ValueError:
        return False
    return _fixed_diff_words(words, base, staged=False)


def matches_branch_sides(command: str, base: str, paths: Sequence[str]) -> bool:
    """Match the runtime's three-sided diff and its literal or digest-bound paths."""
    if "--branch-sides" not in command or GIT_OBJECT_ID_RE.fullmatch(base) is None:
        return False
    try:
        selection = CaptureSelection.from_tail(literal_command_words(command))
    except ValueError:
        return False
    if command != branch_sides_command(base, paths, selection):
        return False
    try:
        return selection is None or selection.read() == list(paths)
    except OSError, ValueError:
        return False


def refresh_comparison_scope(command: str, previous: dict[str, Any], current: dict[str, Any], *, selection: CaptureSelection | None = None) -> str:
    """Refresh only a new repair dispatch, retaining the original comparison base."""
    if (
        previous.get("capture_mode") in {"branch", "baseline"}
        and previous.get("merge_base")
        and command in (generated_change_comparison(previous, selection), generated_change_comparison(current, selection))
    ):
        if (
            previous["merge_base"] != current["merge_base"]
            or previous["requested_paths"] != current["requested_paths"]
            or (selection is not None and selection.read() != current["requested_paths"])
        ):
            msg = "repair differs from the original comparison base or retained path selection"
            raise ValueError(msg)
        return generated_change_comparison(current, selection)
    if retained := _selected_diff(command, staged=previous.get("capture_mode") == "staged"):
        base, reference = retained
        captured_base = previous["merge_base"] if previous["capture_mode"] == "branch" else previous["head"]
        if base != captured_base or reference.read() != current["requested_paths"] or previous["requested_paths"] != current["requested_paths"]:
            msg = "repair differs from the original comparison base or retained path selection"
            raise ValueError(msg)
        return command
    if set(previous["captured_scope_paths"]) == set(current["captured_scope_paths"]):
        return command
    try:
        words = literal_command_words(command)
    except ValueError:
        words = []
    if not (
        _source_discovery_command(command)
        or fixed_branch_comparison(command, previous.get("merge_base"))
        or fixed_branch_comparison(command, previous.get("head"))
        or (previous.get("capture_mode") == "staged" and _fixed_diff_words(words, previous.get("head"), staged=True))
    ):
        msg = "repair changed comparison scope; provide a plain git diff against the captured immutable base before dispatch"
        raise ValueError(msg)
    boundary = words.index("--") if "--" in words else len(words)
    prefix = words[:boundary]
    if current["requested_paths"] or words[boundary + 1 :] in ([], ["."]):
        return branch_comparison(prefix, current["requested_paths"], selection=selection)
    # A caller can supply a Git comparison with an explicit inventory. Refresh its literal paths as a group.
    expanded = branch_comparison(prefix, current["captured_scope_paths"])
    return expanded if len(expanded) <= MAX_NATIVE_IDENTIFIER_LENGTH else branch_comparison(prefix, [])


def captured_branch_comparison(capture: Mapping[str, Any], *, selection: CaptureSelection | None = None) -> str:
    """Keep intermediate changes visible when a branch capture spans multiple Git sides."""
    base = capture["merge_base"]
    paths = capture["requested_paths"]
    status = capture.get("status", [])
    staged = any(entry[:1] not in {" ", "?"} for entry in status)
    working = any(entry[1:2] != " " for entry in status)
    tracked = any(not entry.startswith("?? ") for entry in status)
    if (staged and working) or (tracked and capture.get("head") != base):
        return branch_sides_command(base, paths, selection)
    return branch_comparison(["git", "diff", base], paths, selection=selection)


def generated_change_comparison(capture: Mapping[str, Any], selection: CaptureSelection | None = None) -> str:
    """Build the full literal comparison for a capture with a concrete target."""
    if capture["capture_mode"] == "baseline" and capture.get("merge_base"):
        return branch_sides_command(capture["merge_base"], capture["requested_paths"], selection)
    if capture["capture_mode"] == "branch":
        return captured_branch_comparison(capture, selection=selection)
    flags = ["--cached"] if capture["capture_mode"] == "staged" else []
    return branch_comparison(["git", "diff", *flags, capture["head"]], capture["requested_paths"], selection=selection)


def require_complete_change_surface(command: str, capture: Mapping[str, Any], surface: Sequence[str]) -> None:
    """Require the review surface to cover every changed path selected by the generated comparison."""
    missing = sorted(set(capture["captured_scope_paths"]) - set(surface))
    if not missing or capture["capture_mode"] == "baseline":
        return
    try:
        words = literal_command_words(command)
    except ValueError:
        return
    selection = CaptureSelection.from_tail(words)
    if words != shlex.split(generated_change_comparison(capture, selection)):
        return
    if selection is not None:
        selectors = {PurePosixPath(path) for path in selection.read()}
        missing = [path.as_posix() for path in map(PurePosixPath, missing) if path in selectors or not selectors.isdisjoint(path.parents)]
    if missing:
        msg = "independent review surface omits captured changes: " + ", ".join(missing)
        raise ValueError(msg)


def branch_comparison(prefix: list[str], requested_paths: list[str], *, selection: CaptureSelection | None = None) -> str:
    """Keep the immutable comparison and the capture's literal selection independent of inventory size."""
    if (requested_paths or selection is not None) and "--literal-pathspecs" not in prefix:
        position = prefix.index("diff")
        prefix = [*prefix[:position], "--literal-pathspecs", *prefix[position:]]
    if selection is not None and literal_diff_base(prefix, staged=bool({"--cached", "--staged"}.intersection(prefix))) is not None:
        return selection.diff_command(prefix)
    return shlex.join([*prefix, "--", *(requested_paths or ["."])])


def compact_branch_target(command: str, base: str, paths: list[str], selection: CaptureSelection, *, staged: bool = False) -> str:
    """Compact an explicit template only when its operands already select these literal paths."""
    try:
        words = literal_command_words(command)
        boundary = words.index("--")
    except ValueError:
        return command
    prefix = words[:boundary]
    if words[boundary + 1 :] != paths or not _fixed_diff_words(prefix, base, staged=staged):
        return command
    if "--literal-pathspecs" not in prefix and any(path.startswith(":") or set("*?[\\").intersection(path) for path in paths):
        return command
    return branch_comparison(prefix, paths, selection=selection)


def covers_captured_worktree(command: str, capture: Mapping[str, Any]) -> bool:
    """Recognize a full captured HEAD-to-worktree comparison without executing text."""
    try:
        words = literal_command_words(command)
    except ValueError:
        return False
    boundary = words.index("--") if "--" in words else len(words)
    options = [capture["head"] if word == "HEAD" else word for word in words[:boundary]]
    paths = set(words[boundary + 1 :])
    return fixed_branch_comparison(shlex.join([*options, *words[boundary:]]), capture["head"], capture["requested_paths"]) and (
        not paths or paths == {"."} or paths == set(capture["requested_paths"]) or paths == set(capture["captured_scope_paths"])
    )


def metadata_audit_blockers(record: dict[str, Any], transition: MetadataTransition, *, fresh_current: bool = False) -> list[dict[str, str]]:
    """Check fresh and inherited judgments without presenting old reads as fresh."""
    blockers = [] if fresh_current else _metadata_context_blockers(record, transition)
    inherited = _inherited_metadata_context(record, PurePosixPath(transition.before.repository_root))
    if inherited is not None:
        blockers.extend({**blocker, "evidence_id": inherited["evidence_id"]} for blocker in _metadata_context_blockers(inherited, transition))
    return blockers


def intervening_metadata_blockers(record: dict[str, Any], transitions: tuple[MetadataTransition, ...]) -> list[dict[str, str]]:
    """Reject stale judgments when content reuse crosses a staging transition."""
    if not transitions:
        return []
    return metadata_audit_blockers(record, transitions[-1], fresh_current=tuple(record.get("observed_source_state", ())) == transitions[-1].after.source_state)


def discovery_reconciliation(record: dict[str, Any], transition: MetadataTransition) -> dict[str, Any]:
    """Bind discovery to the combined HEAD-to-worktree change, retaining the original commands."""
    return {
        "basis": "unchanged-reviewed-path-identities" if transition.before.head != transition.after.head else "combined-staged-and-unstaged-content",
        **({"comparison_commit": transition.before.head} if transition.before.head != transition.after.head else {}),
        "head": transition.after.head,
        "before_worktree_fingerprint": transition.before.captured_worktree_fingerprint,
        "after_worktree_fingerprint": transition.after.captured_worktree_fingerprint,
        "commands": [dependency["command"] for dependency in record.get("git_dependencies", []) if dependency["kind"] == "source-discovery"],
        "inspected_paths": record.get("files_inspected", []),
        "nearby_contract_owners": record.get("nearby_contract_owners", []),
        **(
            {"inherited": discovery_reconciliation(inherited, transition), "inherited_evidence_id": inherited["evidence_id"]}
            if (inherited := _inherited_metadata_context(record, PurePosixPath(transition.before.repository_root))) is not None
            else {}
        ),
    }
