"""Proof and reconciliation for the optional authorized commit/CI handoff."""

import re
import shlex
import shutil
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from capture_scope import _run_git, _scope_data, _status, committed_tree_entries
from review_graph_git import _source_discovery_command, fixed_branch_comparison, metadata_audit_blockers
from review_graph_handoffs import literal_command_words
from review_graph_integrity import canonical_json, digest_bytes, digest_json
from review_graph_results import parse_json_object, parse_json_value
from review_graph_reuse import CommitHandoffTransition, source_snapshot
from review_graph_schema import require_schema_definition
from review_graph_selection import CaptureSelection, branch_sides_command
from review_graph_validation import VerifiedValidationRecord

if TYPE_CHECKING:
    from review_graph_plan import GraphPlan
    from review_graph_reuse import MetadataTransition


def verify_commit_transition(transition: CommitHandoffTransition) -> None:
    """Replay path, boundary, authorization, and retained-history identities."""
    proof = transition.commit_handoff
    schema = Path(__file__).resolve().parents[1] / "references" / "schemas" / "runtime-operation-inputs.schema.json"
    require_schema_definition(proof, schema, "commitHandoff")
    verify_commit_identity(transition)
    retained = {}
    for item in proof["preserved_files"]:
        path = Path(item["path"])
        content = path.read_bytes() if path.resolve() == path and path.is_file() else None
        if content is None or digest_bytes(content) != item["digest"]:
            msg = f"commit handoff history missing or changed: {path}"
            raise ValueError(msg)
        if path.name in retained:
            msg = f"commit handoff history has a duplicate name: {path.name}"
            raise ValueError(msg)
        retained[path.name] = content
    declarations = _history_object(retained, "reconciliation.json")
    if any(proof[key] != declarations.get(key) for key in ("authorization", "native_ci")):
        msg = "commit handoff policy differs from immutable reconciliation history"
        raise ValueError(msg)
    for policy in proof["preserved_evidence"].values():
        policies = _history_mapping(declarations.get(policy["kind"]), f"reconciliation.{policy['kind']}")
        declared = policies.get(policy["node_id"])
        record = _history_record(retained, policy["node_id"] + ".metadata_path")
        if policy["policy"] != declared or policy["record_digest"] != digest_json(record):
            msg = "preserved commit evidence differs from its immutable reconciliation history"
            raise ValueError(msg)
    for key, snapshot in (("previous_capture", transition.before), ("new_capture", transition.after)):
        if source_snapshot(_history_object(retained, key + ".json")) != snapshot:
            msg = "commit handoff capture differs from retained history"
            raise ValueError(msg)
    _verify_retained_records(proof, retained)


def _history_mapping(value: Any, name: str) -> dict[str, Any]:
    """Reject malformed retained JSON before using object fields."""
    if not isinstance(value, dict):
        msg = f"commit handoff history {name} must be an object"
        raise TypeError(msg)
    return value


def _history_object(retained: dict[str, bytes], name: str) -> dict[str, Any]:
    """Decode a required object from retained commit history and reject missing entries."""
    if name not in retained:
        msg = f"commit handoff history is missing {name}"
        raise ValueError(msg)
    return _history_mapping(parse_json_value(retained[name]), name)


def _history_record(retained: dict[str, bytes], name: str) -> dict[str, Any]:
    """Extract a normalized history record and require a nonblank evidence ID."""
    record = _history_mapping(_history_object(retained, name).get("normalized_record"), name + ".normalized_record")
    if not isinstance(record.get("evidence_id"), str) or not record["evidence_id"].strip():
        msg = f"commit handoff history {name} requires an evidence_id"
        raise ValueError(msg)
    return record


def _verify_retained_records(proof: dict[str, Any], retained: dict[str, bytes]) -> None:
    """Bind native replacement and record mappings to the original archived plan."""
    original_plan = _history_object(retained, "plan.json")
    units = original_plan.get("coalesced_validation_units")
    if not isinstance(units, list) or any(not isinstance(unit, dict) or not isinstance(unit.get("node_id"), str) for unit in units):
        msg = "commit handoff history plan requires validation units with node_id strings"
        raise ValueError(msg)
    native_units = {unit["node_id"]: unit for unit in units if unit["node_id"] in proof["native_ci"]}
    if canonical_json(proof["previous_native_units"]) != canonical_json(native_units):
        msg = "native replacement differs from its retained execution identity"
        raise ValueError(msg)
    original_records = [_history_record(retained, name) for name in retained if name.endswith(".metadata_path")]
    if proof["source_records"] != {record["evidence_id"]: digest_json(record) for record in original_records}:
        msg = "commit source records differ from original immutable evidence"
        raise ValueError(msg)


def verify_commit_identity(transition: CommitHandoffTransition) -> None:
    """Check identity and scope before publishing any history files."""
    before, after = transition.before, transition.after
    stable = ("repository_root", "capture_mode", "base_ref", "merge_base", "requested_paths", "repository_path_fingerprints", "repository_symlink_paths")
    if before.capture_mode not in {"baseline", "worktree", "branch"} or any(getattr(before, key) != getattr(after, key) for key in stable):
        msg = "commit handoff requires identical complete paths, modes, and repository boundaries in baseline/worktree/branch scope"
        raise ValueError(msg)
    if before.capture_mode == "branch" and (before.captured_scope_paths != after.captured_scope_paths or before.merge_base is None):
        msg = "branch commit handoff requires unchanged scope and a fixed comparison base"
        raise ValueError(msg)
    if before.head == after.head or not bool(after.branch):
        msg = "commit handoff requires a new commit on a named branch"
        raise ValueError(msg)
    proof = transition.commit_handoff
    if not isinstance(proof, dict) or not isinstance(proof.get("authorization"), dict):
        msg = "commit handoff requires an authorization object"
        raise TypeError(msg)
    authorization = proof["authorization"]
    if (
        authorization.get("operation") != "branch-commit"
        or authorization.get("repository_root") != before.repository_root
        or authorization.get("branch") != after.branch
        or authorization.get("source_state") != list(before.source_state)
        or not isinstance(authorization.get("user_authorization"), str)
        or not authorization["user_authorization"].strip()
        or proof.get("parent_commit") != before.head
        or proof.get("commit") != after.head
    ):
        msg = "commit handoff requires explicit user authorization for this source, repository, and branch"
        raise ValueError(msg)


def verify_live_commit(previous: dict[str, Any], current: dict[str, Any]) -> str:
    """Independently capture the clean committed tree and require a direct descendant."""
    before, after = source_snapshot(previous), source_snapshot(current)
    before.verify()
    after.verify()
    git = shutil.which("git")
    if git is None:
        msg = "commit handoff requires Git"
        raise ValueError(msg)
    root = Path(after.repository_root)
    observed = _scope_data(git, root, after.capture_mode, after.base_ref, after.requested_paths)
    if source_snapshot(observed) != after:
        msg = "commit handoff live capture differs from supplied new_capture"
        raise ValueError(msg)
    # A scoped status misses uncommitted files elsewhere in the repository.
    if _status(root, ()):
        msg = "commit handoff requires a clean complete repository after committing"
        raise ValueError(msg)
    parents = _run_git(git, root, ("rev-list", "--parents", "-n", "1", after.head)).decode().split()
    if parents != [after.head, before.head]:
        msg = "commit handoff must be a single direct child of the captured HEAD; merges and rebases require replanning"
        raise ValueError(msg)
    # Git's clean status can hide assume-unchanged/skip-worktree and filtered bytes.
    # Compare every committed blob and mode to the captured path identity.
    # Branch captures retain deletion tombstones; committed trees omit those paths.
    present_paths = {path: identity for path, identity in after.repository_path_fingerprints if identity != "absent"}
    if _committed_path_fingerprints(git, root, after.head) != present_paths:
        msg = "committed tree bytes or modes differ from the complete reviewed path identities"
        raise ValueError(msg)
    return before.head


def _committed_path_fingerprints(git: str, root: Path, head: str) -> dict[str, str]:
    """Reuse Git's committed blob IDs and modes without rereading their bytes."""
    committed = {}
    for raw_path, kind, identity in committed_tree_entries(git, root, head):
        if kind != b"blob" or identity.mode not in {"100644", "100755", "120000"}:
            msg = "commit handoff cannot prove submodule tree identities; replan required"
            raise ValueError(msg)
        committed[raw_path.decode("utf-8", "surrogateescape")] = identity.serialize()
    return committed


def commit_node_reasons(mode: str, record: dict[str, Any], transition: CommitHandoffTransition) -> list[dict[str, str]]:
    """Reuse only a reconciled immutable record; default to a fresh execution."""
    proof = transition.commit_handoff
    if mode == "audit":
        return metadata_audit_blockers(record, transition)
    policy = proof.get("preserved_evidence", {}).get(record.get("evidence_id"))
    if policy is not None and policy["record_digest"] == digest_json(record):
        return []
    return [{"reason_code": f"{mode}-commit-policy", "reason": "No verified source-only reconciliation for this exact immutable evidence."}]


def reconciliation_policy(
    document: dict[str, Any], records: dict[str, dict[str, Any] | VerifiedValidationRecord], entries: dict[str, dict[str, Any]], transition: MetadataTransition
) -> dict[str, Any]:
    """Bind explicit execution/comparison declarations to accepted evidence identities."""
    preserved: dict[str, Any] = {}
    # Validation applicability is evaluated by the runtime's typed record API.
    # The resulting binding preserves history without rewriting execution IDs.
    for node_id, trusted in records.items():
        if not isinstance(trusted, VerifiedValidationRecord):
            continue
        from review_graph_runtime import _metadata_node_reasons  # noqa: PLC0415 - runtime owns artifact observations.

        if _metadata_node_reasons("validation", (), trusted, transition):
            continue
        record = trusted.to_document()
        binding = trusted.record.contract_binding
        if binding is None:
            msg = "verified reusable validation requires its contract binding"
            raise ValueError(msg)
        policy = {
            "contract_id": binding.contract.contract_id,
            "command_identity_digest": trusted.record.command_digest,
            "environment_digest": trusted.record.environment_digest,
            "original_evidence_id": trusted.record.evidence_id,
            "target_source_state": list(transition.after.source_state),
        }
        preserved[trusted.record.evidence_id] = {"record_digest": digest_json(record), "policy": policy, "node_id": node_id, "kind": "validation_records"}
    for node_id, policy in document.get("independent_reviews", {}).items():
        trusted = records.get(node_id, {})
        if isinstance(trusted, VerifiedValidationRecord):
            msg = "independent review policy cannot name a validation record"
            raise TypeError(msg)
        record = trusted
        dispatch = entries.get(node_id, {}).get("dispatch", {})
        # A free-form target alone cannot identify the comparison revision.
        if (
            dispatch.get("mode") != "independent-review"
            or record.get("status") not in {"completed", "no-findings"}
            or policy.get("change_target") != dispatch["change_target"]
            or policy.get("comparison_commit") != comparison_commit(transition)
            or not policy.get("reason", "").strip()
            or "commands_executed" not in record
            or not _handoff_comparison(dispatch["change_target"], transition)
        ):
            msg = "independent review reuse requires its original change target and captured comparison commit"
            raise ValueError(msg)
        if blockers := metadata_audit_blockers(record, transition):
            raise ValueError("independent review requires current Git-sensitive inspection: " + canonical_json(blockers))
        preserved[record["evidence_id"]] = {"record_digest": digest_json(record), "policy": policy, "node_id": node_id, "kind": "independent_reviews"}
    return preserved


def _unchanged_comparison(target: str, head: str) -> bool:
    """Prove a local worktree comparison against its captured immutable HEAD."""
    try:
        words = literal_command_words(target)
    except ValueError:
        return False
    options = words[: words.index("--")] if "--" in words else words
    if {"--cached", "--staged"} & set(options) or not {"HEAD", head} & set(options):
        return False
    return _source_discovery_command(shlex.join(["HEAD" if word == head else word for word in words]))


def comparison_commit(transition: MetadataTransition) -> str:
    """Branch repairs keep their original merge base even as HEAD advances."""
    return transition.before.merge_base if transition.before.capture_mode == "branch" and transition.before.merge_base is not None else transition.before.head


def _handoff_comparison(target: str, transition: MetadataTransition) -> bool:
    """Accept branch comparisons only against an immutable captured base SHA."""
    comparison = comparison_commit(transition)
    if transition.before.capture_mode != "branch":
        return _unchanged_comparison(target, comparison)
    return fixed_branch_comparison(target, comparison, transition.before.requested_paths)


def pin_independent_rechecks(plan: GraphPlan, transition: CommitHandoffTransition) -> GraphPlan:
    """Keep fresh reviews on the original comparison even after HEAD moves."""
    preserved = {item["node_id"] for item in transition.commit_handoff["preserved_evidence"].values()}
    nodes = []
    for node in plan.actual_worker_nodes:
        if node.mode == "independent-review" and node.node_id not in preserved:
            target = node.change_target or ""
            if "--branch-sides" in target and transition.before.capture_mode == "branch":
                words = literal_command_words(target)
                selection = CaptureSelection.from_tail(words)
                paths = transition.before.requested_paths
                if target == branch_sides_command(comparison_commit(transition), paths, selection) and (selection is None or selection.read() == list(paths)):
                    # A fresh worker can re-run all three sides at the new HEAD over the original base.
                    nodes.append(node)
                    continue
            if not _handoff_comparison(target, transition):
                msg = "commit handoff cannot pin the independent comparison target; replan required"
                raise ValueError(msg)
            words = literal_command_words(target)
            boundary = words.index("--") if "--" in words else len(words)
            pinned = [comparison_commit(transition) if word == "HEAD" else word for word in words[:boundary]]
            node = replace(node, change_target=shlex.join([*pinned, *words[boundary:]]))
        nodes.append(node)
    return replace(plan, actual_worker_nodes=tuple(nodes))


def native_target(transitions: tuple[MetadataTransition, ...], node_id: str) -> dict[str, Any] | None:
    """Find the latest exact commit obligation in a composed metadata chain."""
    for transition in reversed(transitions):
        if isinstance(transition, CommitHandoffTransition) and node_id in transition.commit_handoff["native_ci"]:
            return {**transition.commit_handoff["native_ci"][node_id], "commit": transition.after.head}
    return None


def verify_native_results(payload: dict[str, Any], target: dict[str, Any] | None) -> None:
    """Require all named native targets to succeed on the exact new commit."""
    if target is None or payload["status"] != "passed":
        return
    results = payload.get("native_ci", [])
    expected = {(item["name"], item["target"]) for item in target["checks"]}
    actual = {(item["name"], item["target"]) for item in results}
    if (
        actual != expected
        or len(results) != len(expected)
        or any(item["head_sha"] != target["commit"] or item["conclusion"] != "success" or not item["url"].startswith("https://") for item in results)
    ):
        msg = "native CI requires successful results for every exact-commit check and native target"
        raise ValueError(msg)


def replacement_native_units(document: dict[str, Any], plan: GraphPlan, lifecycle: dict[str, str], head: str) -> GraphPlan:
    """Replace only pending native executions, retaining logical requirement ownership."""
    targets = document["native_ci"]
    units = {unit.node_id: unit for unit in plan.coalesced_validation_units}
    if not targets or not set(targets) <= units.keys():
        msg = "commit handoff requires existing native validation node IDs"
        raise ValueError(msg)
    for node_id, target in targets.items():
        commands = target["commands"]
        checks = target["checks"]
        if (
            lifecycle.get(node_id, "pending") not in {"pending", "blocked"}
            or not commands
            or len(commands) != len(units[node_id].working_directories)
            or any(re.search(rf"(?<![0-9a-f]){re.escape(head)}(?![0-9a-f])", command) is None for command in commands)
            or not checks
            or len({(item["name"], item["target"]) for item in checks}) != len(checks)
        ):
            msg = "native replacement requires pending/blocked checks, unique targets, and commands naming the new exact commit"
            raise ValueError(msg)
        units[node_id] = replace(units[node_id], commands=tuple(commands), planning_blocker=None)
    return replace(plan, coalesced_validation_units=tuple(units.values()))


def history_files(document: dict[str, Any], sources: dict[str, dict[str, Any]]) -> dict[str, bytes]:
    """Retain both raw captures and the original lifecycle/journal/dispatch history."""
    result = {name + ".json": canonical_json(document[name]).encode() for name in ("previous_capture", "new_capture", "plan")}
    for field in ("journal_path", "dispatches_path"):
        result[field] = Path(document[field]).read_bytes()
    result["reconciliation.json"] = canonical_json(
        {key: document.get(key, {}) for key in ("authorization", "validation_records", "independent_reviews", "native_ci", "external_metadata_transitions")}
    ).encode()
    for node_id, source in sources.items():
        metadata_bytes = Path(source["metadata_path"]).read_bytes()
        metadata = parse_json_object(metadata_bytes)
        for key, path in {**source, "worker_payload_path": metadata.get("worker_payload_path")}.items():
            if path:
                result[f"{node_id}.{key}"] = metadata_bytes if key == "metadata_path" else Path(path).read_bytes()
    return result
