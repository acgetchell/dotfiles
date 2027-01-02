"""Construct branch and whole-repository release presets from operator choices."""

import argparse
import json
import shlex
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from review_graph_files import publish_siblings_once
from review_graph_git import generated_change_comparison
from review_graph_plan import (
    DEFAULT_ROUTING_CATALOG,
    DEFAULT_SKILL_ROOT,
    build_routing_projection,
    classify_repository_paths,
    is_whole_repository,
    load_routing_catalog,
    validate_isolation_root,
)
from review_graph_receipts import artifact_reference
from review_graph_results import read_json_object
from review_graph_schema import require_schema, require_schema_definition

if TYPE_CHECKING:
    from collections.abc import Sequence

REFERENCE_ROOT = Path(__file__).resolve().parents[1] / "references"
STARTER_SCHEMA = REFERENCE_ROOT / "schemas" / "bootstrap-starter.schema.json"
STARTER_EXAMPLE = REFERENCE_ROOT / "bootstrap-starter-v1.json"
RELEASE_EXAMPLE = REFERENCE_ROOT / "baseline-release-starter-v1.json"
RUNTIME_SCHEMA = REFERENCE_ROOT / "schemas" / "runtime-operation-inputs.schema.json"


def _starter_mode(capture: dict[str, Any], choices: dict[str, Any]) -> str:
    """Match the operator's scope and delivery branch to the capture."""
    preset = choices.get("preset", "branch")
    mode = "branch" if preset == "branch" else "baseline"
    if capture.get("capture_mode") != mode or not capture.get("captured_scope_paths"):
        if mode == "baseline":
            msg = f"{preset} requires a nonempty baseline capture; recapture with --mode baseline"
            raise ValueError(msg)
        msg = "the just-ci starter requires a nonempty branch capture; use --input for other scopes"
        raise ValueError(msg)
    if mode == "baseline" and capture.get("requested_paths"):
        msg = f"{preset} requires whole-repository capture; remove --path restrictions and recapture with --mode baseline"
        raise ValueError(msg)
    if "delivery_branch" in choices and (mode != "baseline" or not capture.get("merge_base") or choices["delivery_branch"] != capture.get("branch")):
        msg = "delivery_branch requires a baseline capture of that checked-out branch with --base <delivery base>"
        raise ValueError(msg)
    return mode


def _external_artifacts(root: Path, defaults: dict[Path, str], declared: list[dict[str, str]]) -> list[dict[str, str]]:
    """Keep a single grant for each built-in output, including explicit declarations."""
    artifacts = [{"path": str(path), "kind": kind, "repository_status": "outside-repository"} for path, kind in defaults.items()]
    for index, item in enumerate(declared):
        path = Path(item["path"])
        if not path.is_absolute() or not path.resolve().is_relative_to(root):
            msg = f"$.external_artifacts[{index}].path must be absolute and inside artifact_root; use ignored_outputs for repository-relative outputs"
            raise ValueError(msg)
        kind = defaults.get(path.parent.resolve() / path.name)
        if kind is not None:
            if item["kind"] != kind:
                msg = f"$.external_artifacts[{index}].kind must be {kind} for the starter output {path}"
                raise ValueError(msg)
            continue
        artifacts.append({**item, "repository_status": "outside-repository"})
    return artifacts


def starter_template(capture: dict[str, Any], choices: dict[str, Any]) -> dict[str, Any]:
    """Expand choices without inferring authorization, environment, or output policy."""
    require_schema(choices, STARTER_SCHEMA)
    mode = _starter_mode(capture, choices)
    release = choices.get("preset") == "baseline-release"
    repository = Path(capture["repository_root"])
    root = Path(choices["artifact_root"])
    if not root.is_absolute() or not root.is_dir():
        msg = "starter artifact_root must be an existing absolute directory outside the repository"
        raise ValueError(msg)
    validate_isolation_root(str(root), repository)
    root = root.resolve()
    log = root / "ci.log"
    caches = {"UV_CACHE_DIR": root / "uv-cache", "XDG_CACHE_HOME": root / "xdg-cache"}
    overrides = [f"{name}={path}" for name, path in caches.items()]
    if {"path": "target", "kind": "build"} in choices["ignored_outputs"]:
        overrides.append(f"CARGO_TARGET_DIR={repository / 'target'}")
    command = f"{shlex.join(['env', *overrides, 'just', 'ci'])} > {shlex.quote(str(log))} 2>&1"
    ignored = [{**item, "repository_status": "ignored"} for item in choices["ignored_outputs"]]
    for index, item in enumerate(ignored):
        path = Path(item["path"])
        if path.is_absolute() or ".." in path.parts or path.as_posix() != item["path"] or item["path"] == ".":
            msg = (
                f"$.ignored_outputs[{index}].path must be repository-relative (for example .pytest_cache); "
                'declare external output in external_artifacts: [{"path": "/absolute/managed/run/proof/validation/cache", "kind": "cache"}]'
            )
            raise ValueError(msg)
    defaults = dict.fromkeys(caches.values(), "cache")
    defaults[log] = "log"
    external = _external_artifacts(root, defaults, choices.get("external_artifacts", []))
    instructions = set(choices["instruction_paths"])
    if mode == "baseline" and (repository / "AGENTS.md").is_file():
        instructions.add("AGENTS.md")
    return {
        "authorization": choices["authorization"],
        "consulted_routers": choices["consulted_routers"],
        "instruction_paths": sorted(instructions),
        "execution_profile": choices["execution_profile"],
        **({"release_readiness": release} if mode == "baseline" else {}),
        **({"change_target": generated_change_comparison(capture)} if capture.get("merge_base") else {}),
        "routing_overrides": choices.get("routing_overrides", []),
        "captured_path_dispositions": choices.get("captured_path_dispositions", []),
        "review_scope_exclusions": choices.get("review_scope_exclusions", []),
        "validation_requirements": [
            {
                "requirement_id": "repository-ci",
                "commands": [command],
                "working_directories": [str(repository)],
                "environment": "; ".join([choices["environment"], *overrides]),
                "toolchain": choices["toolchain"],
                "features": choices["features"],
                "platform": choices["platform"],
                "artifact_owner": "repository-ci",
                "mutation_lock": "repository validation outputs; serial",
                "request": f"Validate the captured {mode} with the repository just ci gate",
                "requested_scope": mode,
                "authority": "operator-selected repository baseline",
                "selection_reason": f"required repository baseline gate for this {mode} review",
                "mutation_classification": "declared validation outputs only; no source or Git mutation",
                "expected_evidence": f"just ci exit status, elapsed time, and command output in {log}",
                "elapsed_time_budget": choices["elapsed_time_budget"],
                "dependency_policy": "stop-on-failure",
                "meaningful_skips": [],
                "execution_strategy": "sequential",
                "independence_basis": "one serial repository gate",
                "isolation_root": str(root),
                "requires_isolation": False,
                "expected_workspace_effects": [item["path"] for item in ignored],
                "allowed_artifacts": [*external, *ignored],
                "canonical_recipe": "just ci",
                "baseline": True,
            }
        ],
    }


def starter_preflight(plan: dict[str, Any], choices: dict[str, Any], repository_root: str) -> dict[str, Any]:
    """Bind operator observations to the planner's actual unit and exact command."""
    units = plan["coalesced_validation_units"]
    document = {
        "plan": plan,
        "repository_root": repository_root,
        "cache_paths": [artifact["path"] for unit in units for artifact in unit["allowed_artifacts"] if artifact["kind"] == "cache"],
        "command_policy": [{"command": command, **choices["command_policy"]} for unit in units for command in unit["commands"]],
        "execution_prerequisites": [{"node_id": unit["node_id"], **choices["execution_prerequisites"]} for unit in units],
    }
    require_schema_definition(document, RUNTIME_SCHEMA, "preflight-validation")
    return document


def starter_metrics(capture_path: Path, choices_path: Path, planning: dict[str, Any], preflight: dict[str, Any]) -> dict[str, Any]:
    """Measure serialized inputs and operations, without estimating model cost."""
    return {
        "preset": "baseline-release" if planning.get("release_readiness") else planning["capture_mode"],
        "cli_invocations": 1,
        "protocol_operations": ["bootstrap", "preflight-validation"],
        "protocol_operation_count": 2,
        "capture_input_bytes": capture_path.stat().st_size,
        "operator_input_bytes": choices_path.stat().st_size,
        "planning_input_bytes": len(json.dumps(planning, sort_keys=True, separators=(",", ":")).encode()),
        "preflight_input_bytes": len(json.dumps(preflight, sort_keys=True, separators=(",", ":")).encode()),
        "model_tokens": None,
        "provider_cost": None,
    }


def prepare_release(capture: dict[str, Any], artifact_root: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Discover instructions and routing candidates without inventing semantic decisions."""
    choices = json.loads(RELEASE_EXAMPLE.read_bytes())
    choices["artifact_root"] = str(artifact_root.resolve())
    python_examples = capture.get("captured_python_example_paths", [])
    catalog = load_routing_catalog(DEFAULT_ROUTING_CATALOG, skill_roots=(DEFAULT_SKILL_ROOT,), whole_repository=is_whole_repository(capture))
    surfaces = classify_repository_paths(capture["captured_scope_paths"], catalog=catalog, release_readiness=True, python_example_paths=python_examples)
    routers = {
        "cpp": "cpp-review-orchestrator",
        "rust": "rust-review-orchestrator",
        "python": "python-review-orchestrator",
        "documentation": "docs-review-orchestrator",
    }
    choices["consulted_routers"] = ["review-graph", *(router for surface, router in routers.items() if surface in surfaces)]
    choices["instruction_paths"] = starter_template(capture, choices)["instruction_paths"]
    repository = Path(capture["repository_root"])
    discovered = {
        (parent / "AGENTS.md").as_posix()
        for path in capture["captured_scope_paths"]
        for parent in Path(path).parents
        if (repository / parent / "AGENTS.md").is_file()
    }
    return choices, {
        "instruction_paths": sorted(discovered),
        "instruction_policy": (
            "Root instructions are global; nested instructions are discovered per owned or declared dependency path at materialization. "
            "Inspect these instructions for transitive references and declare required instruction_paths explicitly."
        ),
        "routing_projection": build_routing_projection(
            catalog, consulted_routers=choices["consulted_routers"], captured_paths=capture["captured_scope_paths"], python_example_paths=python_examples
        ),
        "coverage_policy": (
            "Candidate matches do not assign ownership. Bootstrap reports captured_path_inventory and blocks whole-repository fanout until every "
            "unassigned path has an explicit assessment. Extend leaf review_surface for owned contracts; use captured_path_dispositions for "
            "dependencies, historical/archive files, or explicit user exclusions. Request independent contract coverage_units when justified."
        ),
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Save reviewable baseline-release operator choices and a bounded discovery view."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("preset", choices=("baseline-release",))
    parser.add_argument("--capture", type=Path, required=True)
    parser.add_argument("--artifact-root", type=Path, required=True, help="existing external validation directory")
    parser.add_argument("--output", type=Path, required=True, help="new operator choices JSON")
    args = parser.parse_args(argv)
    try:
        capture = read_json_object(args.capture)
        choices, discovery = prepare_release(capture, args.artifact_root)
        repository = Path(capture["repository_root"]).resolve()
        if args.output.resolve().is_relative_to(repository):
            msg = "starter output must be outside the reviewed repository"
            raise ValueError(msg)
        discovery_path = args.output.with_suffix(".discovery.json")
        outputs = {
            path: (json.dumps(document, indent=2, sort_keys=True) + "\n").encode() for path, document in ((args.output, choices), (discovery_path, discovery))
        }
        with publish_siblings_once(outputs, mode=0o600, description="starter output", recovery_root=Path(choices["artifact_root"])):
            print(
                json.dumps(
                    {
                        "operator_choices": artifact_reference(args.output),
                        "discovery": artifact_reference(discovery_path),
                        "operator_operations": 1,
                        "serialized_output_bytes": args.output.stat().st_size + discovery_path.stat().st_size,
                        "model_tokens": None,
                        "provider_cost": None,
                        "next_action": (
                            "Inspect routing candidates and unmatched_captured_paths, supply semantic routing_overrides and captured_path_dispositions, "
                            "confirm authorization, outputs and executor prerequisites, "
                            "then bootstrap --starter-config."
                        ),
                    },
                    sort_keys=True,
                )
            )
        return 0
    except (OSError, KeyError, TypeError, ValueError) as error:
        message = "\n".join([str(error), *getattr(error, "__notes__", ())])
        print(json.dumps({"status": "rejected", "message": message}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
