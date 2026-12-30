"""Small worker execution views; canonical provenance stays in immutable sidecars."""

import json
import shlex
import subprocess
import sys
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

from review_graph_integrity import digest_bytes
from review_graph_isolation import ISOLATION_INSTRUCTIONS
from review_graph_reads import PACKET_COMPLETENESS_QUERY, PACKET_EXCERPTS_QUERY, excerpt_query
from review_graph_results import parse_json_object

TIMING_LEDGER_INSTRUCTIONS = (
    "Copy elapsed_seconds exactly for started commands only. Retain launch-failed receipts. "
    "Omit only an unstarted suffix. Before later independent commands, keep a blocked row with exit_code and elapsed set to null. "
)

_EXECUTION_FIELDS = (
    "node_id",
    "mode",
    "skill_id",
    "skill_path",
    "reference_paths",
    "instruction_paths",
    "instruction_context",
    "required_read_paths",
    "captured_path_inventory_reference",
    "provenance_examples",
    "repository_root",
    "authorization",
    "state_verification_command",
    "handoff_destinations",
    "execution_context",
    "owned_paths",
    "review_scope_exclusions",
    "command_policy",
    "worker_payload_path",
    "coverage_reuse",
    "coverage_unit_candidates",
    "shared_inspection_evidence",
    "executor_requirements",
    "workspace_policy",
    "predecessor_evidence_ids",
    "selection_reason",
    "synthesis_examples",
    "change_target",
    "planned_paths",
    "planned_path_line_bounds",
    "adversarial_checks",
    "adversarial_check_ids",
    "source_state",
    "validation_unit",
    "launch_recovery",
    "execution_recovery",
    "timing_prerequisite",
    "validation_observations",
    "audit_observations",
    "fix_observations",
    "source_discovery",
    "artifact_read_command",
)


def audit_coverage_guidance(context: dict[str, Any] | None) -> str:
    """Describe the coverage decisions this worker can actually submit."""
    if context is None:
        return (
            " For a broad fresh audit, optional coverage_units partition every owned path and every finding exactly once. "
            "Give each unit a unique unit_id, one-based finding_indices and all whole-file dependency_paths, including relevant nearby_contract_owners. "
            'Use dependency_uncertainty="" for known boundaries and [] for empty findings or dependencies. '
            "Omit coverage_units to retain one conservative whole-audit unit."
        )
    pending = [unit["unit_id"] for unit in context["units"] if unit["disposition"] == "recheck"]
    guidance = (
        f" Put only the owned_paths of recheck units {pending!r} and any units requiring new inspection in files_inspected. "
        "Follow coverage_reuse.units. Inspect pending units, retain findings from reused units with their original evidence IDs, "
        "and reconcile inherited validations and handoffs. Never claim fresh reads of reused paths. The full proof is at proof_reference."
    )
    if any(unit["disposition"] == "instruction-review" for unit in context["units"]):
        guidance += (
            " For instruction-review, assess each delta's rules, commands, applicability and obligations. "
            "A fresh worker may submit instruction_reconciliations with reasons for all four dimensions and actual changed-document reads. "
            "Only unchanged judgments preserve evidence. Material changes require full affected-unit inspection, and uncertainty blocks acceptance. "
            "Without reconciliation, inspect all pending units. Read full before/after documents from the bound proof."
        )
    return guidance


def _dispatch_read_instructions(dispatch: dict[str, Any]) -> str:
    """Give workers literal reads of the skill and packet selected for this node."""
    skill_command = shlex.join(["cat", "--", dispatch["skill_path"]])
    instructions = (
        f" Load the dispatched skill by running {skill_command}. This read satisfies skill loading. "
        "Resolve conditional references relative to this copy and record this exact path when reporting the read. "
        "A separate catalog lookup is unnecessary."
    )
    if dispatch.get("skill_id") in {"python-style-hygiene", "rust-style-hygiene"} and dispatch.get("source_discovery"):
        instructions += (
            " For scanner reuse, run source_discovery.command[0] as the interpreter with -I, the absolute embedded scanner from reference_paths, "
            "-- and every applicable pending owned file once. Use one separate literal invocation on captured worktree bytes."
        )
    if packet := dispatch.get("shared_inspection_evidence"):
        path = packet["source_packet_path"]
        instructions += (
            f" For excerpt completeness run {shlex.join(['jq', PACKET_COMPLETENESS_QUERY, path])}. "
            f"To read the supplied excerpts run {shlex.join(['jq', PACKET_EXCERPTS_QUERY, path])}."
        )
        if owned := dispatch.get("owned_paths"):
            instructions += f" For one owned path use {shlex.join(['jq', excerpt_query(owned[0]), path])}."
    if dispatch.get("artifact_read_command") and any(path.endswith(".ipynb") for path in dispatch.get("owned_paths", [])):
        instructions += (
            " notebook-inspect inventories annotated tests/semgrep/ rule fixtures as raw text. Read their text and check the rules, "
            "without executing them. Report malformed notebooks."
        )
    return instructions


def independent_publication_guidance(dispatch: dict[str, Any]) -> str:
    """Supply the recovery steps and the exact read-only command before the ledger is bound."""
    schema = dispatch["payload_schema"]
    fields = ", ".join(schema["required_shape"]["findings"][0])
    guide = Path(schema["path"]).parents[1] / "typed-results.md"
    preflight = shlex.join(dispatch["worker_payload_persistence"]["review_command"])
    return (
        f" Each finding requires {fields}. Use owner for the responsible reviewer (for example python.parse) and remediation for the proposed fix. "
        f"For recovery details before the first publication, run {shlex.join(['cat', '--', str(guide)])} and record the read in nearby_contract_owners. "
        "Before publishing and before correcting, send the proposed JSON on stdin to the read-only preflight command below.\n"
        f"{preflight}\n"
        "Preflight consumes no attempt. A rejection binds valid values and the entire command history. "
        "If retry_allowed is true, fill missing fields from evidence in one correction. "
        "Keep each direct-stdin preflight in order, then append one publication. Further inspection requires stopping and reporting the blocker."
    )


def _publication_instructions(mode: str) -> str:
    """Describe safe byte transport and only the file bindings the worker can record."""
    guidance = (
        " Use noninteractive stdin. Pasting JSON into an interactive terminal can truncate long lines. "
        "Run the read-only review_command before publish_command with identical bytes. Preflight consumes no attempt. "
        "If retry_allowed is false, stop and report the rejection. Preserve the original bytes and receipt."
    )
    if mode in {"audit", "independent-review"}:
        guidance += (
            " Record shlex.join(argv) for direct stdin without publication_inputs. Alternatively use a registered external file. "
            "List review and publish in publication_inputs with the same absolute path and append ' < ' plus shlex.quote(path) to each command. "
            "Keep rejected files, commands_executed and valid findings. Only if retry_allowed is true, correct diagnosed fields "
            "and append the new operations in order."
        )
    return guidance


def _view_commands(entry: dict[str, Any]) -> dict[str, list[str]]:
    """Replay the command layout bound by the canonical input, independently of the sidecar."""
    persistence = entry["dispatch"]["worker_payload_persistence"]
    commands: dict[str, list[str]] = {"publish_command": persistence["publish_command"]}
    version = entry.get("execution_view_version", 1 if "execution_view_instructions" in entry else 2)
    if version == 2:
        commands["review_command"] = persistence["review_command"]
    elif version != 1:
        msg = "unsupported execution view version"
        raise ValueError(msg)
    return commands


def _render_execution_view(entry: dict[str, Any], canonical_bytes: bytes) -> bytes:
    """Preserve semantic tasks and commands without duplicating compiler identities."""
    dispatch = entry["dispatch"]
    mode = dispatch["mode"]
    schema = dispatch["payload_schema"]
    view = {
        "schema_version": 1,
        "dispatch": {key: dispatch[key] for key in _EXECUTION_FIELDS if key in dispatch},
        "payload_schema": {
            key: schema[key] for key in ("path", "digest", "template", "completed_example", "required_fields", "optional_shapes") if key in schema
        },
        "canonical_input": {"path": entry["worker_input_path"], "digest": digest_bytes(canonical_bytes)},
        "self_dispatch_recovery": {
            "worker_execution_path": entry["worker_execution_path"],
            "worker_input_path": entry["worker_input_path"],
            "policy": "Use these exact paths; if missing, ask the coordinator to resend this node's ready_dispatches entry. Never infer schedule paths.",
        },
        **_view_commands(entry),
        "instructions": (
            "Read skill/instructions and conditional references, then perform only this dispatched contract. Read the payload schema before publication. "
            "Follow instruction_context.reload_policy after compaction or fresh-worker continuation; disk identities never attest a completed read. "
            "Publish semantic JSON through publish_command. The runtime assembles provenance, canonical evidence and receipts. "
            "Record exact text for each actual shell execution in commands_executed, including newlines; prose is not command provenance. "
            "Independent bounded cat/sed/rg reads run together may occupy one newline-separated entry; never split or infer past executions. "
            "Exact generated instruction, capture and discovery operations may share newline-separated entries with bounded reads. "
            "Use bounded cat/sed/rg for repository files. Only on own protocol inputs, "
            "jq accepts keys, '.dispatch | keys' or up to 16 comma-separated literal field paths "
            "of at most eight components each. Limit the whole query to 1,024 characters. "
            "Inspect publication reuse_eligibility diagnostics before acceptance; unknown commands and unbound external reads prevent reuse. "
            "Record truthful limitations. Command policy is authoritative; delegate validator-owned checks. "
            "Use handoff_destinations to choose an exact catalog_id for handoffs. "
            "Use the shared read-only source packet when supplied; each specialist makes its own judgment. "
            "Navigation gives lexical declaration spans, not complete inspection. Every complete:false excerpt requires direct reads of missing bodies "
            "and omitted declarations; packet observations alone do not establish complete coverage. "
            "Full provenance and recovery commands are available through canonical_input when needed."
        ),
    }
    view["instructions"] += _dispatch_read_instructions(dispatch)
    if dispatch.get("artifact_read_command"):
        view["instructions"] += (
            " After the before capture, use source_discovery for path selection. Append an operation and literal path to artifact_read_command: "
            "inventory for SHA-256, image header and JSON keys, notebook-inspect for notebook structure, archive-list for a captured tar, "
            "removed-blob for a deleted comparison file, or cargo-manifest for an absolute registry Cargo.toml. "
            "Place -- before a path beginning with a hyphen. Non-UTF-8 removed blobs report encoding and base64 data. "
            "For removed blobs over 64 KiB, while truncated:true repeat removed-blob --offset <next_offset> -- <path>. "
            "Join decoded bytes before UTF-8 decoding. Log each command and any gaps."
        )
    if "provenance_examples" in dispatch:
        view["instructions"] += (
            " provenance_examples are illustrative fragments, not performed work; merge only actual reads/commands. "
            "files_inspected is owned-only; record required instruction reads there or in nearby_contract_owners according to scope. "
            "git_dependencies[].command is singular and matches an exact commands_executed entry. "
            "source-discovery permits only a plain local git diff with optional HEAD; fixed-base branch comparisons use head. "
            "Replace origin/main with the captured base."
        )
    view["instructions"] += _publication_instructions(mode)
    if mode == "audit":
        if dispatch.get("fresh_context"):
            view["instructions"] += " " + ISOLATION_INSTRUCTIONS
        view["instructions"] += audit_coverage_guidance(dispatch.get("coverage_reuse"))
        view["instructions"] += (
            " Give each finding one inspected primary path in location, optionally with a line or range (src/module.py:12-18). "
            "Put other affected paths in evidence. Write each finding field on one nonblank line. Finish all reads before publishing."
            " Put source gaps in scope_limitations, uncertainty in unresolved_uncertainties, platform caveats in requirement-bound validation_limits. "
            "Unavailable checks block readiness independently of source judgments; failed checks reopen their owning contract. "
            "Record exact Git commands with semantic git_dependencies; unknown dependencies remain conservative."
        )
    elif mode == "independent-review":
        view["instructions"] += " " + ISOLATION_INSTRUCTIONS
        view["instructions"] += independent_publication_guidance(dispatch)
        view["instructions"] += (
            " Work fresh and conclusion-blind from raw source only. Account for every owned path and dispatched adversarial check. "
            "Pending/delegated tests are not passed checks. Observe before/after captures; "
            "incomplete inspection or semantic uncertainty requires blocked status."
        )
    elif mode == "fix":
        view["dispatch"].pop("state_verification_command", None)
        view["instructions"] += (
            " Run fix_observations.before.capture_command before editing. Address authorized findings within planned_paths. "
            "Run fix_observations.after.capture_command after editing and report every changed path before publishing."
        )
    elif mode == "validation":
        view["dispatch"].pop("state_verification_command", None)
        view["instructions"] += (
            " Apply executor permissions; report blocked if unavailable. Omit artifacts (runtime owns snapshots/digests). "
            "Before execution, run validation_observations.before.capture_command then its workspace_command. "
            "Read the prepared timing manifest. Execute its exact launches in the dispatched environment and retain receipts. "
            f"{TIMING_LEDGER_INSTRUCTIONS}"
            "An existing receipt is an execution attempt: recover it without rerunning. "
            "After execution, run validation_observations.after.capture_command then its workspace_command before publishing. "
            "For reconcile-transition or recapture-source, publish once and return the action to the coordinator without rerunning the check. "
            "If validation_observations is absent, obtain both observations from the coordinator. "
            "executions[].artifact_paths contains exact allowed output roots only; children belong in evidence text."
            " Declare semantic git_dependencies for the whole invoked recipe; [] means source-only, omission remains conservative."
        )
    else:
        view["instructions"] += (
            "When supplied, read captured_path_inventory_reference and retain dependency, historical/archive and user-excluded dispositions "
            "in the coverage assessment. "
            "These assessments do not establish owned audit coverage. "
            " Write validation_requirements[].reason and expected_evidence as one nonblank line each. Join predecessor rationales with spaces. "
            "Use the hashed synthesis bundle and accepted predecessor IDs. Report readiness separately from proof and local validation. "
            "One diagnostic-guided schema retry and one consolidated semantic correction are permitted; another failure blocks the node."
        )
    if "audit_observations" in dispatch:
        view["dispatch"].pop("state_verification_command", None)
        view["instructions"] += (
            " Run capture commands verbatim, without shell prefixes or exports. "
            "Before inspection, run audit_observations.before.capture_command and require its completed compact receipt. "
            "After inspection, run audit_observations.after.capture_command. These commands persist complete immutable captures and receipts; "
            "compile-node requires those exact files. Never copy expected fingerprints into a capture or reconstruct a missing before observation."
        )
    instructions = entry.get("execution_view_instructions", view["instructions"])
    if not isinstance(instructions, str) or not instructions:
        msg = "execution view instructions must be nonempty bound text"
        raise ValueError(msg)
    view["instructions"] = instructions
    return (json.dumps(view, indent=2, sort_keys=True) + "\n").encode()


type ExecutionRenderer = Callable[[dict[str, Any], bytes], bytes]


def bind_execution_instructions(entry: dict[str, Any], *, renderer: ExecutionRenderer | None = None) -> None:
    """Bind new guidance before hashing the canonical input, without a digest cycle."""
    candidate = {key: value for key, value in entry.items() if key not in {"execution_view_instructions", "execution_view_version"}}
    canonical_bytes = (json.dumps(candidate, indent=2, sort_keys=True) + "\n").encode()
    if renderer is None:
        renderer = materialization_renderer(entry["dispatch"].get("runtime_snapshot"))
    view = parse_json_object(renderer(candidate, canonical_bytes))
    instructions = view.get("instructions")
    if not isinstance(instructions, str) or not instructions:
        msg = "execution renderer did not produce nonempty instruction text"
        raise ValueError(msg)
    entry["execution_view_instructions"] = instructions
    if "review_command" in view:
        entry["execution_view_version"] = 2
    else:
        entry.pop("execution_view_version", None)


@lru_cache(maxsize=128)
def _frozen_view(scripts: str, manifest_digest: str, canonical_bytes: bytes) -> bytes:
    """Render only after the caller verifies the complete immutable runtime inventory."""
    renderer = Path(__file__).with_name("render_frozen_view.py")
    try:
        result = subprocess.run(  # noqa: S603 - original interpreter and verified frozen renderer, no submitted commands.
            [sys.executable, "-E", "-s", "-P", "-B", str(renderer), scripts], input=canonical_bytes, capture_output=True, check=True, timeout=30
        )
    except subprocess.TimeoutExpired as error:
        msg = "historical execution renderer exceeded 30 seconds; preserve the snapshot and retained Python runtime"
        raise ValueError(msg) from error
    except subprocess.CalledProcessError as error:
        diagnostic = (error.stderr or b"").decode("utf-8", errors="backslashreplace")[-1000:]
        msg = f"historical execution renderer exited {error.returncode}; retained runtime diagnostic: {diagnostic}"
        raise ValueError(msg) from error
    view = parse_json_object(result.stdout)
    if view.get("schema_version") != 1 or not isinstance(view.get("instructions"), str) or not view["instructions"]:
        msg = "historical execution renderer produced an invalid view"
        raise ValueError(msg)
    return result.stdout


def _historical_renderer(reference: dict[str, str]) -> Path | None:
    """Use the retained installation's renderer and imports outside the active snapshot."""
    from review_graph_session import verify_snapshot  # noqa: PLC0415 - avoid the runtime/session initialization cycle.

    manifest = verify_snapshot(reference)
    relative = "skills/review-graph/scripts/review_graph_views.py"
    if relative not in dict(manifest.files):
        msg = "frozen runtime lacks the execution view renderer"
        raise ValueError(msg)
    renderer = Path(reference["path"]).parent / relative
    return None if renderer == Path(__file__).resolve() else renderer


def materialization_renderer(reference: dict[str, str] | None) -> ExecutionRenderer:
    """Bind guidance with the verified runtime selected for the dispatch."""
    if reference is None or _historical_renderer(reference) is None:
        return _render_execution_view

    def render(_entry: dict[str, Any], canonical_bytes: bytes) -> bytes:
        renderer = _historical_renderer(reference)
        if renderer is None:
            return _render_execution_view(_entry, canonical_bytes)
        return _frozen_view(str(renderer.parent), reference["digest"], canonical_bytes)

    return render


def execution_view_bytes(entry: dict[str, Any], canonical_bytes: bytes) -> bytes:
    """Render the saved, digest-bound instructions of a current execution view."""
    if not entry.get("execution_view_instructions"):
        msg = "execution view lacks bound instructions; rematerialize the dispatch"
        raise ValueError(msg)
    return _render_execution_view(entry, canonical_bytes)
