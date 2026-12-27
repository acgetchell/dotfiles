#!/usr/bin/env python3
"""Merge a capture manifest into one schema-valid review-graph planning input."""

import argparse
import json
import shlex
import subprocess
import sys
from collections import ChainMap
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from research_repo_tools.process import ExecutableNotFoundError, format_exception_diagnostics
from review_graph_doi import plan_validation_outputs
from review_graph_git import compact_branch_target, generated_change_comparison
from review_graph_handoffs import SCOPE_MODES, capture_arguments, capture_request, literal_command_words
from review_graph_integrity import MAX_NATIVE_IDENTIFIER_LENGTH, digest_json
from review_graph_plan import DEFAULT_ROUTING_CATALOG, DEFAULT_SKILL_ROOT, PLANNING_SCHEMA, GraphPlan, plan_from_document
from review_graph_preflight import recipe_guidance, shared_cache_warnings, validation_warnings
from review_graph_receipts import artifact_reference, stage_receipt
from review_graph_results import EvaluationRejection, read_json_object
from review_graph_schema import SchemaValidationError, require_schema, require_schema_definition
from review_graph_scope import capture_summary
from review_graph_selection import CaptureSelection
from review_graph_session import bootstrap_frozen, runtime_command, verify_current_snapshot
from review_graph_starter import STARTER_EXAMPLE, STARTER_SCHEMA, starter_metrics, starter_preflight, starter_template
from review_graph_user_instruction import frozen_user_instruction, verified_user_instruction
from review_graph_validation_contracts import validation_reuse_prerequisite

if TYPE_CHECKING:
    from collections.abc import MutableMapping, Sequence

RUNTIME_SCHEMA = Path(__file__).resolve().parents[1] / "references" / "schemas" / "runtime-operation-inputs.schema.json"
_REQUIREMENT_DEFAULTS: dict[str, Any] = {
    "allowed_artifacts": [],
    "baseline": False,
    "canonical_recipe": None,
    "evidence_id": None,
    "expected_workspace_effects": [],
    "isolation_root": None,
    "planning_blocker": None,
    "required": True,
    "requires_isolation": False,
}


def _source_state(capture: dict[str, Any]) -> list[object]:
    """Return the scope, worktree, and repository fingerprints in the order expected by the planner."""
    return [capture.get("scope_fingerprint"), capture.get("captured_worktree_fingerprint"), capture.get("repository_state_fingerprint")]


def _capture_command(capture: dict[str, Any], selection: CaptureSelection | None = None) -> str:
    """Reconstruct the capture command with the original repository, comparison base, and requested paths."""
    return shlex.join(capture_arguments(capture_request(capture, selection), capture.get("repository_root")))


def _long_selection(capture: dict[str, Any], capture_path: Path, template: dict[str, Any]) -> CaptureSelection | None:
    """Share the selection if either generated command exceeds the native field limit."""
    paths = capture.get("requested_paths")
    if not paths:
        return None
    target = template.get("change_target")
    if target is None and isinstance(capture.get("merge_base"), str):
        target = generated_change_comparison(capture)
    commands = [_capture_command(capture)]
    if isinstance(target, str):
        commands.append(target)
    requirements = template.get("validation_requirements")
    if isinstance(requirements, list) and any(isinstance(item, dict) and "doi_check" in item for item in requirements):
        commands.append(_doi_capture_command(capture_arguments(capture_request(capture), capture.get("repository_root"))))
    if all(len(command) <= MAX_NATIVE_IDENTIFIER_LENGTH for command in commands):
        return None
    return CaptureSelection(capture_path.resolve(), digest_json(paths))


def _doi_capture_command(argv: list[str]) -> str:
    """Measure and store the same native argument vector for DOI checks."""
    return json.dumps(argv, separators=(",", ":"))


def recapture_selection(command: str, capture: dict[str, Any]) -> CaptureSelection | None:
    """Rebind a compact recapture to its original selection before rebuilding a repair plan."""
    words = literal_command_words(command)
    if "--paths-from-capture" not in words and "--paths-digest" not in words:
        return None
    selection = CaptureSelection.from_tail(words)
    if selection is None or command != _capture_command(capture, selection) or selection.read() != capture["requested_paths"]:
        msg = "repair recapture differs from the original path selection"
        raise ValueError(msg)
    return selection


def _detach_containers(value: Any) -> Any:
    """Copy each occurrence of a JSON container without coercing values before schema validation."""
    if isinstance(value, dict):
        return {key: _detach_containers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_detach_containers(item) for item in value]
    return value


def _bind_comparison(merged: MutableMapping[str, Any], capture: dict[str, Any], selection: CaptureSelection | None) -> None:
    """Bind a change template to the selected Git side and literal path boundary."""
    mode = capture.get("capture_mode")
    paths = capture.get("captured_scope_paths")
    if mode == "baseline":
        if capture.get("merge_base"):
            merged["concrete_change_target"] = True
            merged["change_target"] = generated_change_comparison(capture, selection)
        else:
            merged.setdefault("concrete_change_target", False)
        return
    if not isinstance(paths, list):
        return
    merged.setdefault("concrete_change_target", bool(paths))
    base = capture.get("merge_base" if mode == "branch" else "head")
    requested = capture.get("requested_paths")
    if mode not in {"branch", "staged", "worktree"} or not isinstance(base, str) or not isinstance(requested, list):
        return
    if "change_target" in merged:
        if selection is not None and isinstance(target := merged["change_target"], str):
            if target == generated_change_comparison(capture):
                merged["change_target"] = generated_change_comparison(capture, selection)
            else:
                merged["change_target"] = compact_branch_target(target, base, requested, selection, staged=mode == "staged")
    elif paths and merged["concrete_change_target"] is True:
        merged["change_target"] = generated_change_comparison(capture, selection)


def bootstrap_document(capture: dict[str, Any], template: dict[str, Any], *, selection: CaptureSelection | None = None) -> dict[str, Any]:
    """Return an independently editable planning document bound to the supplied capture."""
    capture_mode = capture.get("capture_mode")
    captured_paths = capture.get("captured_scope_paths")
    defaults: dict[str, Any] = {"authorization": "review-only", "execution_profile": "grouped", "release_readiness": False, "schema_version": 1}
    if "routing_decisions" not in template:
        defaults["routing_overrides"] = []
    if capture_mode in SCOPE_MODES:
        defaults["scope_mode"] = SCOPE_MODES[capture_mode]
    merged = ChainMap(
        {
            "base_ref": capture.get("base_ref"),
            "branch": capture.get("branch"),
            "capture_mode": capture_mode,
            "captured_path_line_bounds": capture.get("captured_path_line_bounds"),
            "captured_python_example_paths": capture.get("captured_python_example_paths", []),
            "captured_paths": captured_paths,
            "captured_scope_paths": captured_paths,
            "captured_worktree_fingerprint": capture.get("captured_worktree_fingerprint"),
            "head": capture.get("head"),
            "merge_base": capture.get("merge_base"),
            "repository_root": capture.get("repository_root"),
            "repository_state_fingerprint": capture.get("repository_state_fingerprint"),
            "requested_paths": capture.get("requested_paths"),
            "scope_fingerprint": capture.get("scope_fingerprint"),
            "source_state": _source_state(capture),
            "status": capture.get("status", []),
            "untracked_paths": capture.get("untracked_paths", []),
        },
        template,
        defaults,
    )
    if (binding := frozen_user_instruction()) and isinstance(paths := merged.get("instruction_paths", []), list):
        merged["instruction_paths"] = [path for path in paths if path not in (binding["path"], binding["resolved_path"])] + [binding["path"]]
    _bind_comparison(merged, capture, selection)

    raw_requirements = merged.get("validation_requirements", [])
    if isinstance(raw_requirements, list):
        # The plan displays the capture operation. Dispatch always builds its
        # phase-specific argv from the capture selection, never from display text.
        argv = capture_arguments(capture_request(capture, selection), capture.get("repository_root"))
        requirements = []
        for raw in raw_requirements:
            if not isinstance(raw, dict):
                requirements.append(raw)
                continue
            command = _doi_capture_command(argv) if "doi_check" in raw else shlex.join(argv)
            fields = {"capture_command": command, "captured_paths": captured_paths, "source_state": merged["source_state"]}
            requirement = dict(ChainMap(fields, raw, _REQUIREMENT_DEFAULTS))
            if "doi_check" in raw:
                requirement.setdefault("commands", [])
                requirement.setdefault("working_directories", ["."])
            requirements.append(requirement)
        merged["validation_requirements"] = requirements
    return {key: _detach_containers(value) for key, value in merged.items()}


def _write_once(path: Path, value: object) -> None:
    """Create the JSON output, accept byte-identical retries, and reject conflicting content."""
    content = (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()
    try:
        with path.open("xb") as stream:
            stream.write(content)
    except FileExistsError:
        if path.read_bytes() != content:
            msg = f"refusing to overwrite non-identical bootstrap output: {path}"
            raise ValueError(msg) from None


def _parser() -> argparse.ArgumentParser:
    """Define the CLI arguments for capture-based planning, starter preflight, and resumption."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Every graph needs a repository validation requirement with baseline: true. "
            "This marks the repository check, not baseline review scope: a branch just ci unit uses "
            "baseline: true with requested_scope: branch. "
            "For the branch, baseline and baseline-release just-ci presets, use --starter-config. "
            "Its artifact isolation root contains external cache/log output; requires_isolation=false "
            "keeps execution in the captured checkout. Starter mode runs read-only preflight before returning a dispatch command. "
            f"Starter choices: {STARTER_SCHEMA}; example: {STARTER_EXAMPLE}. "
            f"Field contracts: {PLANNING_SCHEMA}#/$defs/validationRequirement"
        ),
    )
    parser.add_argument("--capture", type=Path, required=True, help="capture_scope.py JSON manifest")
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--input", type=Path, help="compact routing and validation template")
    inputs.add_argument("--starter-config", type=Path, help="operator choices for branch (default), baseline or baseline-release")
    parser.add_argument("--resume-from", type=Path, help="saved starter bundle; rerun only preflight with updated operator choices")
    parser.add_argument("--output", type=Path, required=True, help="immutable normalized planning document")
    parser.add_argument("--catalog", type=Path, default=DEFAULT_ROUTING_CATALOG)
    parser.add_argument("--skill-root", action="append", type=Path)
    parser.add_argument("--user-instruction", type=Path, help="bind one installed user-level AGENTS.md by absolute path for every worker")
    parser.add_argument("--python-runner", type=Path, help="explicit Python argv/environment/lock policy, verified and frozen before planning")
    parser.add_argument("--helper-version", help="require this packaged research-repo-tools version in a separate helper environment (Python -E -s)")
    parser.add_argument("--full-output", action="store_true", help="print the complete saved bundle instead of a compact receipt")
    parser.add_argument(
        "--delivery-profile",
        choices=("routine", "certification"),
        default="routine",
        help="routine reports affected verification; certification additionally requires finalize-proof",
    )
    return parser


def _planning_warnings(plan: GraphPlan, root: Path) -> dict[str, list[str]]:
    """Surface static diagnostics before general bootstrap hands off to materialization."""
    units = {unit.node_id: unit for unit in plan.coalesced_validation_units}
    grants = plan_validation_outputs(units, root).grants
    shared = shared_cache_warnings(units.values(), root, grants)
    return {node: notes for node, unit in units.items() if (notes := validation_warnings(unit, grants.get(node, {})) + shared.get(node, []))}


def _starter_preflight(output: dict[str, Any], choices: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    # Import here: runtime also imports bootstrap_document for continuations.
    """Run validation preflight and attach its input, report, and starter metrics to the output bundle."""
    from review_graph_runtime import preflight_validation  # noqa: PLC0415

    document = starter_preflight(output["plan"], choices, output["planning_input"]["repository_root"])
    report = preflight_validation(document)
    output.update(
        preflight_input=document,
        preflight_report=report,
        starter_metrics=starter_metrics(args.capture, args.starter_config, output["planning_input"], document),
    )
    return report


def _path_inventory_reference(output: dict[str, Any], output_path: Path) -> None:
    """Expose the complete inventory through a bounded, digest-bound receipt."""
    if inventory := output["plan"].get("captured_path_inventory"):
        path = output_path.with_suffix(".path-inventory.json")
        _write_once(path, inventory)
        output["captured_path_inventory_reference"] = {
            **artifact_reference(path),
            "captured_path_count": inventory["captured_path_count"],
            "unassigned_path_count": len(inventory["unassigned_captured_paths"]),
            "unassessed_path_count": len(inventory["unassessed_captured_paths"]),
        }


def main(argv: Sequence[str] | None = None) -> int:
    """Normalize, validate, plan, and persist one deterministic bootstrap result."""
    args = _parser().parse_args(argv)
    try:
        if args.user_instruction is not None and verified_user_instruction(str(args.user_instruction)) is None:
            msg = "--user-instruction requires bootstrap from the matching frozen runtime"
            raise ValueError(msg)
        capture = read_json_object(args.capture)
        choices = read_json_object(args.starter_config) if args.starter_config else None
        if args.resume_from:
            if choices is None:
                msg = "--resume-from requires --starter-config"
                raise ValueError(msg)
            return _resume_starter(capture, choices, args)
        template = starter_template(capture, choices) if choices is not None else read_json_object(args.input)
        selection = _long_selection(capture, args.capture, template)
        document = bootstrap_document(capture, template, selection=selection)
        document["independent_review_after_audits"] = args.delivery_profile == "routine" and document["authorization"] == "review-and-fix"
        require_schema(document, PLANNING_SCHEMA)
        root = Path(str(document["repository_root"]))
        plan = plan_from_document(
            document,
            catalog_path=args.catalog,
            skill_roots=tuple(args.skill_root or (DEFAULT_SKILL_ROOT,)),
            repository_root=root,
            control_root=args.output.resolve().with_suffix(".control"),
            delivery_profile=args.delivery_profile,
            selection=selection,
        )
        plan_document = json.loads(json.dumps(asdict(plan)))
        source_state = _source_state(document)
        proof_store = args.output.resolve().parent
        materialization_input = {
            "artifact_store": str(proof_store / "artifacts"),
            "authorization": document["authorization"],
            "duplicate_command_authorizations": {},
            "execution_locations": {},
            "inspection_profile": "shared-read-only",
            "plan": plan_document,
            "repository_root": document["repository_root"],
            "routing_catalog_path": str(args.catalog.resolve()),
            "source_state": source_state,
            "state_verification_command": _capture_command(document, selection),
        }
        lifecycle_input = {"plan": plan_document, "source_state": source_state}
        require_schema_definition(materialization_input, RUNTIME_SCHEMA, "materialize-dispatches")
        for operation in ("compile-node", "finalize-proof", "journal-append", "next-ready", "snapshot-workspace"):
            require_schema_definition(lifecycle_input, RUNTIME_SCHEMA, operation)
        output = {
            "capture": capture,
            **({"review_scope": capture_summary(capture)} if "repository_path_fingerprints" in capture else {}),
            "capture_path": str(args.capture.resolve()),
            "lifecycle_input": lifecycle_input,
            "materialization_input": materialization_input,
            "plan": plan_document,
            "planning_input": document,
            "schema_version": 1,
            "delivery_profile": args.delivery_profile,
            "validation_reuse_prerequisite": validation_reuse_prerequisite(root),
            **recipe_guidance(plan.coalesced_validation_units),
            **({"validation_warnings": _planning_warnings(plan, root)} if choices is None else {}),
        }
        if (reference := verify_current_snapshot()) is not None:
            output["runtime_snapshot"] = reference
        preflight = _starter_preflight(output, choices, args) if choices is not None else None
        dispatch_ready = plan.dispatch_allowed and (preflight is None or preflight["status"] == "ready")
        _path_inventory_reference(output, args.output)
        _write_once(args.output, output)
        receipt = stage_receipt("bootstrap", args.output, output)
        receipt["validation_reuse_prerequisite"] = output["validation_reuse_prerequisite"]
        if preflight is not None:
            receipt.update(
                dispatch_allowed=dispatch_ready,
                preflight_status=preflight["status"],
                blockers=[*plan.blockers, *(blocker for unit in preflight["units"] for blocker in unit["blockers"])],
                starter_metrics=output["starter_metrics"],
                validation_reuse_prerequisite=preflight["validation_reuse_prerequisite"],
            )
        receipt["next_command"] = (
            runtime_command(
                Path(__file__).with_name("review_graph_runtime.py"),
                "materialize-dispatches",
                "--input",
                str(args.output.resolve()),
                "--output",
                str(args.output.resolve().with_suffix(".dispatches.json")),
            )
            if dispatch_ready
            else None
        )
        receipt["next_operation_inputs"] = {"input": str(args.output.resolve()), "current_capture": str(args.capture.resolve())}
        if choices is not None:
            receipt["preflight_retry_command"] = _retry_command(args)
        print(json.dumps(output if args.full_output else receipt, sort_keys=True))
        return 0 if dispatch_ready else 2
    except (ExecutableNotFoundError, KeyError, OSError, TypeError, ValueError, json.JSONDecodeError, subprocess.SubprocessError) as error:
        if isinstance(error, SchemaValidationError):
            output = error.as_dict()
        else:
            output = {"status": "rejected", "message": f"review_graph_bootstrap: {format_exception_diagnostics(error)}"}
        print(json.dumps({**output, "rejection": EvaluationRejection.from_exception(error).as_dict()}, sort_keys=True), file=sys.stderr)
        return 2


def _retry_command(args: argparse.Namespace) -> list[str]:
    """Build a resume command that writes a separate preflight bundle beside the original output."""
    return runtime_command(
        Path(__file__),
        "--resume-from",
        str(args.output.resolve()),
        "--capture",
        str(args.capture.resolve()),
        "--starter-config",
        str(args.starter_config.resolve()),
        "--output",
        str(args.output.resolve().with_suffix(".preflight.json")),
    )


def _resume_starter(capture: dict[str, Any], choices: dict[str, Any], args: argparse.Namespace) -> int:
    """Keep saved routing and identities while refreshing executor observations."""
    output = read_json_object(args.resume_from)
    if "preflight_input" not in output or capture != output.get("capture"):
        msg = "preflight continuation requires the original starter capture and bundle"
        raise ValueError(msg)
    template = starter_template(capture, choices)
    selection = _long_selection(capture, Path(output["capture_path"]), template)
    if selection is not None:
        selection.read()
    document = bootstrap_document(capture, template, selection=selection)
    if "independent_review_after_audits" in output["planning_input"]:
        document["independent_review_after_audits"] = output["planning_input"]["independent_review_after_audits"]
    require_schema(document, PLANNING_SCHEMA)
    if document != output["planning_input"]:
        msg = "preflight continuation cannot change planning choices; bootstrap a new plan"
        raise ValueError(msg)
    report = _starter_preflight(output, choices, args)
    output["starter_metrics"].update(protocol_operations=["preflight-validation"], protocol_operation_count=1)
    ready = output["plan"]["dispatch_allowed"] and report["status"] == "ready"
    _path_inventory_reference(output, args.output)
    _write_once(args.output, output)
    receipt = stage_receipt("bootstrap", args.output, output)
    receipt.update(
        dispatch_allowed=ready,
        preflight_status=report["status"],
        blockers=[*output["plan"]["blockers"], *(blocker for unit in report["units"] for blocker in unit["blockers"])],
        starter_metrics=output["starter_metrics"],
        preflight_retry_command=_retry_command(args),
        next_command=runtime_command(
            Path(__file__).with_name("review_graph_runtime.py"),
            "materialize-dispatches",
            "--input",
            str(args.output.resolve()),
            "--output",
            str(args.output.resolve().with_suffix(".dispatches.json")),
        )
        if ready
        else None,
        next_operation_inputs={"input": str(args.output.resolve()), "current_capture": str(args.capture.resolve())},
    )
    print(json.dumps(output if args.full_output else receipt, sort_keys=True))
    return 0 if ready else 2


if __name__ == "__main__":
    try:
        bootstrap_frozen(_parser().parse_args(), sys.argv[1:])
    except (OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
        print(f"review_graph_bootstrap: {format_exception_diagnostics(error)}", file=sys.stderr)
        raise SystemExit(2) from error
    raise SystemExit(main())
