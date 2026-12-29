"""Narrow preflight relocation of an unstarted Cargo build output."""

import re
import shlex
import shutil
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from capture_scope import _run_git
from review_graph_handoffs import literal_command_tokens
from review_graph_integrity import canonical_json
from review_graph_plan import ValidationArtifact, _verified_artifact_status
from review_graph_preflight import outputs_overlap
from review_graph_timing import timing_evidence_paths

if TYPE_CHECKING:
    from review_graph_plan import ValidationUnit

RELOCATION = "preflight-build-directory"


def _workload(command: str, location: Path, logs: set[str]) -> tuple[str, str]:
    """Only a literal leading assignment may differ, preserving any declared log redirect."""
    suffix = next((tail for log in logs if command.endswith(tail := f" > {shlex.quote(log)} 2>&1")), "")
    tokens = literal_command_tokens(command.removesuffix(suffix))
    words = [word for word, _, _ in tokens]
    index = int(words[0] == "env")
    while index < len(words) and re.match(r"^[a-zA-Z_]\w*=", words[index]):
        if words[index] == f"CARGO_TARGET_DIR={location}":
            break
        index += 1
    if (
        index >= len(words) - 1
        or words[index] != f"CARGO_TARGET_DIR={location}"
        or (words[0] != "env" and not command.lstrip().startswith("CARGO_TARGET_DIR="))
        or command.count("CARGO_TARGET_DIR") != 1
        or any(word.startswith(("--target-dir", "--config", "CARGO_BUILD_TARGET_DIR=")) for word in words)
    ):
        msg = "expected one literal CARGO_TARGET_DIR assignment and no competing Cargo output settings"
        raise ValueError(msg)
    # Shell quoting can turn a later assignment into the executable.
    _, start, end = tokens[index]
    return command[:start], command[end:]


def _replacement_command(unit: ValidationUnit, change: dict[str, Any], root: Path) -> str:
    decisions = change["command_policy"]
    allowed = [item["command"] for item in decisions if item["disposition"] == "allowed"]
    held = tuple(item["command"] for item in decisions if item["disposition"] == "blocked")
    if len(allowed) != 1 or len(held) != 1 or held != unit.commands or not all(item["reason"].strip() for item in decisions):
        msg = "require an explicit hold for the original command and approval of one replacement"
        raise ValueError(msg)
    logs = {artifact.path for artifact in unit.allowed_artifacts if artifact.kind == "log"}
    if _workload(held[0], Path(change["from"]), logs) != _workload(allowed[0], root / "target", logs):
        msg = "a build directory change must preserve the exact workload"
        raise ValueError(msg)
    return str(allowed[0])


def relocated_unit(unit: ValidationUnit, change: dict[str, Any], root: Path, *, rule: str) -> ValidationUnit:
    """Reconstruct the full replacement deterministically from the original unit."""
    old = change["from"]
    if (
        not change["maintainer_decision"].strip()
        or change["to"] != "target"
        or change["exclusive"] is not True
        or change["quiescent"] is not True
        or unit.node_id != change["node_id"]
        or not unit.required
        or unit.requires_isolation
        or unit.working_directories != (str(root),)
        or unit.planning_blocker is not None
        or unit.evidence_ids
        or not unit.mutation_lock.strip()
        or unit.mutation_lock.lower() in {"none", "shared", "repository read-only"}
    ):
        msg = "relocation requires an exclusive unstarted checkout build, maintainer decision and unchanged isolation"
        raise ValueError(msg)
    original = ValidationArtifact(old, "build", "outside-repository", "isolated-output-directory")
    if unit.allowed_artifacts.count(original) != 1 or "target" in unit.expected_workspace_effects:
        msg = "expected one declared disposable external build directory"
        raise ValueError(msg)
    command = _replacement_command(unit, change, root)
    artifact = ValidationArtifact("target", "build", "ignored", "repository-rule", status_rule=rule)
    environment = unit.environment.replace(f"CARGO_TARGET_DIR={old}", f"CARGO_TARGET_DIR={root / 'target'}")
    if old in environment or old in command:
        msg = "replacement still refers to the old location"
        raise ValueError(msg)
    return replace(
        unit,
        environment=environment,
        commands=(command,),
        allowed_artifacts=tuple(artifact if item == original else item for item in unit.allowed_artifacts),
        expected_workspace_effects=(*unit.expected_workspace_effects, "target"),
    )


def require_unstarted(entry: dict[str, Any], unit: ValidationUnit, events: tuple[dict[str, Any], ...]) -> None:
    """An empty current status alone cannot prove that an invalidated attempt never started."""
    dispatch = entry["dispatch"]
    manifest = Path(dispatch["timing_prerequisite"]["manifest_path"])
    paths = timing_evidence_paths(manifest, unit.node_id, len(unit.commands))
    paths.update(Path(entry[key]) for key in ("worker_payload_path", "artifact_path", "metadata_path"))
    for observation in dispatch["validation_observations"].values():
        paths.update(Path(observation[key]) for key in ("capture_path", "workspace_path"))
    if any(item["node_id"] == unit.node_id for item in events) or any(path.exists(follow_symlinks=False) for path in paths):
        msg = "build directory change requires an unstarted validator without launch, observation or journal history"
        raise ValueError(msg)


def checked_rule(entries: dict[str, dict[str, Any]], unit: ValidationUnit, change: dict[str, Any], root: Path) -> str:
    """Verify both path boundaries and disallow overlap even with serialized writers."""
    old, target = Path(change["from"]), root / "target"
    if str(old) != change["from"] or old.resolve() != old or target.resolve() != target or old == target:
        msg = "aliased or unsafe build directory"
        raise ValueError(msg)
    _verified_artifact_status(str(old), "outside-repository", root, unit.isolation_root)
    _, rule = _verified_artifact_status("target", "ignored", root)
    git = shutil.which("git")
    if git is None or _run_git(git, root, ["ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "target"]):
        msg = "target must contain only ignored disposable products"
        raise ValueError(msg)
    for node, entry in entries.items():
        grants = entry["dispatch"].get("timing_prerequisite", {}).get("write_paths", {})
        for path in grants:
            if node == unit.node_id and Path(path) == old:
                continue
            if any(outputs_overlap(Path(path).resolve(), location) for location in (old, target)):
                msg = f"shared build directory grant: {path}"
                raise ValueError(msg)
    if rule is None:
        msg = "the project target needs a tracked ignore rule"
        raise ValueError(msg)
    return rule


def depends_on_location(record: dict[str, Any], change: dict[str, Any]) -> bool:
    """Conservatively reroute judgments mentioning the old path or variable."""
    text = canonical_json(record)
    # Match the escaped path even when it occurs inside a longer rationale.
    previous = canonical_json(change["from"])[1:-1]
    return previous in text or "CARGO_TARGET_DIR" in text or record["node_id"] in change.get("reinspect_node_ids", [])
