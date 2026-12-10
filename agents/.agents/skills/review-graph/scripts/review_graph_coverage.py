"""Explicit audit coverage partitions and content-bound delta decisions."""

from contextlib import suppress
from dataclasses import asdict
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict, cast

from review_graph_git import intervening_metadata_blockers, rechecked_only_paths
from review_graph_instruction_delta import effective_units, instruction_delta_candidate
from review_graph_integrity import canonical_json, changed_identity_keys, digest_json
from review_graph_read_provenance import normalized_read_provenance
from review_graph_reuse import AuditInputIdentity, AuditReuseTransition, ReuseInputError, ReviewSourceSnapshot, verify_reuse_inputs

if TYPE_CHECKING:
    from review_graph_artifact_read import ArtifactRead


def rust_style_candidates(paths: tuple[str, ...]) -> list[dict[str, Any]]:
    """Suggest whole-file groups by Cargo target and module layout for a fresh audit."""
    groups: dict[str, list[str]] = {}
    roles = {"fixtures": "fixture", "benches": "benchmark", "tests": "integration-test", "examples": "example", "src": "module"}
    for path in sorted(paths):
        parts = PurePosixPath(path).parts
        directory = next((name for name in roles if name in parts[:-1]), None)
        if directory is None:
            role = "module" if path.endswith(".rs") else "other"
            target = path
        else:
            role = roles[directory]
            # The crate prefix distinguishes targets with the same name across a workspace.
            target = "/".join(parts[: parts.index(directory) + 2])
        unit_id = role + ":" + target.removesuffix(".rs")
        groups.setdefault(unit_id, []).append(path)
    return [{"unit_id": name, "owned_paths": group} for name, group in groups.items()]


def coverage_execution_view(context: dict[str, Any], reference: dict[str, str]) -> dict[str, Any]:
    """Project verified work and inherited obligations without capture arrays."""
    return {
        "schema_version": 1,
        "proof_reference": reference,
        "evidence_id": context["evidence_id"],
        "units": [
            {
                **{key: value for key, value in unit.items() if key not in {"reason", "input_deltas"}},
                **(
                    {"input_deltas": [{key: value for key, value in delta.items() if key not in {"before", "after"}} for delta in unit["input_deltas"]]}
                    if "input_deltas" in unit
                    else {}
                ),
            }
            for unit in context["units"]
        ],
        "original_findings": context["original_findings"],
        "original_validation_requirements": context["original_validation_requirements"],
        "original_handoffs": context["original_handoffs"],
        "original_audit_context": context.get("original_audit_context", {}),
        "original_git_context": context.get("original_git_context", {}),
        **({"partial_audit": context["partial_audit"]} if context.get("partial_audit") else {}),
        **({"validation_reassessment": context["validation_reassessment"]} if context.get("validation_reassessment") else {}),
    }


def coverage_reference(context: dict[str, Any]) -> dict[str, Any]:
    """Bind native output to verified metadata and its external proof, if any."""
    units = effective_units(context)
    return {
        "schema_version": 1,
        "metadata_field": "expectation.coverage_reuse",
        "digest": digest_json(context),
        "reused_units": sum(unit["disposition"] == "reused" for unit in units),
        "recheck_units": sum(unit["disposition"] == "recheck" for unit in units),
    }


def coverage_diagnostics(payload: dict[str, Any], owned_paths: tuple[str, ...]) -> tuple[str, ...]:
    """Check independent partition facts even when another field is malformed."""
    units = payload.get("coverage_units", [])
    if not isinstance(units, list) or not units or any(not isinstance(unit, dict) for unit in units):
        return ()

    def values(field: str, kind: type) -> list[Any] | None:
        """Flatten a field across coverage units, returning None if a list or any element has the wrong type."""
        groups = [unit.get(field) for unit in units]
        if any(not isinstance(group, list) or any(type(value) is not kind for value in group) for group in groups):
            return None
        return [value for group in groups for value in group]

    errors: list[str] = []
    paths, findings, dependencies = values("owned_paths", str), values("finding_indices", int), values("dependency_paths", str)
    identities = [unit.get("unit_id") for unit in units]
    if all(isinstance(identity, str) for identity in identities) and len(identities) != len(set(identities)):
        errors.append("coverage units must have unique unit identities")
    if paths is not None and (len(paths) != len(set(paths)) or set(paths) != set(owned_paths)):
        errors.append("coverage units must uniquely partition every owned path")
    if findings is not None and isinstance(payload.get("findings"), list) and sorted(findings) != list(range(1, len(payload["findings"]) + 1)):
        errors.append("coverage units must assign every finding exactly once using one-based indices")
    nearby = payload.get("nearby_contract_owners")
    if dependencies is not None and isinstance(nearby, list) and all(isinstance(path, str) for path in nearby):
        missing = sorted(set(nearby) - set(dependencies))
        if missing:
            errors.append("coverage units must account for every inspected nearby dependency using its recorded spelling; missing: " + ", ".join(missing))
    return (*errors, *_recipe_diagnostics(units))


def _recipe_diagnostics(units: list[dict[str, Any]]) -> tuple[str, ...]:
    """Report malformed, repeated, or undeclared recipe dependencies in coverage units."""
    errors: list[str] = []
    for unit in units:
        recipes = unit.get("recipe_dependencies", [])
        if not isinstance(recipes, list) or any(not isinstance(item, dict) or not isinstance(item.get("path"), str) for item in recipes):
            continue
        dependencies = unit.get("dependency_paths")
        valid_dependencies = isinstance(dependencies, list) and all(isinstance(path, str) for path in dependencies)
        if len({item["path"] for item in recipes}) != len(recipes) or (valid_dependencies and any(item["path"] not in dependencies for item in recipes)):
            errors.append("recipe dependencies must uniquely name inspected dependency paths")
    return tuple(errors)


def validate_coverage_units(payload: dict[str, Any], owned_paths: tuple[str, ...]) -> None:
    """Check partition semantics after the caller validates the review payload schema."""
    if errors := coverage_diagnostics(payload, owned_paths):
        raise ValueError("; ".join(errors))


def audit_coverage_units(payload: dict[str, Any], inputs: AuditInputIdentity, root: PurePosixPath) -> list[dict[str, Any]]:
    """Derive units from a schema-validated payload without changing its sealed bytes."""
    validate_coverage_units(payload, inputs.owned_paths)
    if payload.get("coverage_units"):
        return payload["coverage_units"]
    if payload.get("coverage_reuse"):
        return _continued_coverage_units(payload, inputs, root)
    return [
        {
            "unit_id": "whole-audit",
            "owned_paths": list(inputs.owned_paths),
            "dependency_paths": sorted(set(inputs.nearby_contract_owners) | set(inputs.command_read_paths)),
            "dependency_uncertainty": "",
            "finding_indices": list(range(1, len(payload["findings"]) + 1)),
        }
    ]


def _continued_coverage_units(payload: dict[str, Any], inputs: AuditInputIdentity, root: PurePosixPath) -> list[dict[str, Any]]:
    """Retain proved partitions; conservatively group the freshly rechecked surface."""
    context = payload["coverage_reuse"]
    units: list[dict[str, Any]] = []
    assigned: set[int] = set()
    # The compiler has replayed this context and its original evidence. Keep
    # inherited judgments separate from fresh reads; no worker claims new units.
    for unit in effective_units(context):
        if unit["disposition"] != "reused":
            continue
        original_ids = {context["original_findings"][index - 1]["finding_id"] for index in unit["finding_indices"]}
        indices = [
            index
            for index, finding in enumerate(payload["findings"], start=1)
            if any(item["evidence_id"] == context["evidence_id"] and item["finding_id"] in original_ids for item in finding.get("source_findings", []))
        ]
        assigned.update(indices)
        units.append(
            {
                **{key: unit[key] for key in ("unit_id", "owned_paths", "dependency_paths", "dependency_uncertainty")},
                **({"recipe_dependencies": unit["recipe_dependencies"]} if "recipe_dependencies" in unit else {}),
                "finding_indices": indices,
            }
        )
    rechecked = sorted(set(inputs.owned_paths) - {path for unit in units for path in unit["owned_paths"]})
    remaining = sorted(set(range(1, len(payload["findings"]) + 1)) - assigned)
    dependencies = sorted(set(inputs.nearby_contract_owners) | set(inputs.command_read_paths))
    if rechecked:
        units.append(
            {
                "unit_id": "rechecked:" + digest_json([rechecked, dependencies]),
                "owned_paths": rechecked,
                "dependency_paths": dependencies,
                "dependency_uncertainty": "",
                "finding_indices": remaining,
            }
        )
    elif remaining:
        # New findings outside a freshly inspected surface cannot inherit an
        # independence claim. Collapse to a conservative complete audit unit.
        return [
            {
                "unit_id": "whole-audit",
                "owned_paths": list(inputs.owned_paths),
                "dependency_paths": sorted({*dependencies, *(path for unit in units for path in unit["dependency_paths"])}),
                "dependency_uncertainty": "Fresh findings did not have a separately inspected coverage unit.",
                "finding_indices": list(range(1, len(payload["findings"]) + 1)),
            }
        ]
    # When a fresh reader names a previously unassigned artifact, the older
    # judgments still depend on it even though the fresh unit now names it.
    original_paths = {root / path for unit in context["units"] for path in (*unit["owned_paths"], *unit["dependency_paths"])}
    shared_artifacts = {root / proof["path"] for proof in context.get("original_git_context", {}).get("artifact_reads", [])} - original_paths
    declared = {path for unit in units for path in unit["dependency_paths"]}
    shared = {path for path in dependencies if path not in declared or root / path in shared_artifacts}
    for unit in units:
        unit["dependency_paths"] = sorted(set(unit["dependency_paths"]) | shared)
    validate_coverage_units({**payload, "coverage_units": units}, inputs.owned_paths)
    return units


class _Verified(TypedDict):
    """A coverage unit whose original inputs still justify reuse."""

    disposition: Literal["reused"]
    reason: str


class _Rejected(TypedDict):
    """The reason a unit needs inspection and any inputs that failed verification."""

    reason: str
    rejected_inputs: NotRequired[list[dict[str, str]]]


class _Recheck(_Rejected):
    """A unit that requires fresh source inspection."""

    disposition: Literal["recheck"]


class _InstructionReview(_Rejected):
    """A unit with retained instruction changes for a reviewer to assess."""

    disposition: Literal["instruction-review"]
    input_deltas: list[dict[str, Any]]


def _verify_unit(  # noqa: PLR0913 - bind the selected partition and retained bytes to both sources.
    unit: dict[str, Any],
    origin: ReviewSourceSnapshot,
    target: ReviewSourceSnapshot,
    inputs: AuditInputIdentity,
    transition: AuditReuseTransition,
    *,
    retained_after: dict[str, str] | None,
) -> _Verified | _Recheck | _InstructionReview:
    """Reuse a verified unit, request instruction review for a retained delta, or require fresh inspection."""
    try:
        verify_reuse_inputs(origin, target, inputs, transition)
    except ValueError as error:
        failure: _Rejected = {"reason": str(error) or "Coverage inputs could not be verified."}
        if isinstance(error, ReuseInputError) and error.rejected_inputs:
            failure["rejected_inputs"] = error.rejected_inputs
        # Missing bytes or ambiguous dependencies require source reinspection.
        with suppress(OSError, ValueError, KeyError, UnicodeError):
            if deltas := instruction_delta_candidate(unit, origin, target, inputs, transition, retained_after=retained_after):
                return {**failure, "disposition": "instruction-review", "input_deltas": deltas}
        return {**failure, "disposition": "recheck"}
    return {"disposition": "reused", "reason": "Exact content, modes, dependencies, and instructions are unchanged."}


def coverage_decisions(  # noqa: PLR0913 - shared provenance proof plus optional retained replay bytes.
    payload: dict[str, Any],
    origin: ReviewSourceSnapshot,
    target: ReviewSourceSnapshot,
    inputs: AuditInputIdentity,
    transition: AuditReuseTransition,
    *,
    retained_after: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Prove each partition separately; uncertainty always requires fresh inspection."""
    root = PurePosixPath(origin.repository_root)
    units = audit_coverage_units(payload, inputs, root)
    declared = {root / path for unit in units for path in (*unit["owned_paths"], *unit["dependency_paths"])}
    decisions = []
    for unit in units:
        unit_paths = {root / path for path in (*unit["owned_paths"], *unit["dependency_paths"])}
        # Declared paths belong to their units; unassigned reader operands
        # remain conservative dependencies of every judgment.
        command_paths = tuple(path for path in inputs.command_read_paths if root / path in unit_paths or root / path not in declared)
        # A Cargo proof also covers an external manifest whose owning unit is not recorded.
        artifact_reads = tuple(
            proof
            for proof in inputs.artifact_reads
            if proof.operation == "cargo-manifest" or root / proof.path in unit_paths or root / proof.path not in declared
        )
        metadata_blockers = intervening_metadata_blockers(
            {
                **payload,
                **normalized_read_provenance(inputs),
                "artifact_reads": [asdict(proof) for proof in artifact_reads],
                "files_inspected": unit["owned_paths"],
                "nearby_contract_owners": unit["dependency_paths"],
            },
            transition.metadata_transitions,
        )
        reason = canonical_json(metadata_blockers) if metadata_blockers else unit["dependency_uncertainty"]
        if reason:
            decisions.append({**unit, "disposition": "recheck", "reason": reason})
            continue
        unit_inputs = AuditInputIdentity(
            tuple(unit["owned_paths"]),
            tuple(unit["owned_paths"]),
            tuple(unit["dependency_paths"]),
            inputs.instruction_digests,
            inputs.retained_inputs,
            inputs.runtime_inputs,
            inputs.protocol_commands,
            command_paths,
            source_discoveries=inputs.source_discoveries,
            artifact_reads=artifact_reads,
        )
        decision = _verify_unit(unit, origin, target, unit_inputs, transition, retained_after=retained_after)
        decisions.append({**unit, **decision})
    return decisions


def coverage_decision_report(units: list[dict[str, Any]], origin: ReviewSourceSnapshot, target: ReviewSourceSnapshot) -> list[dict[str, Any]]:
    """Explain changed whole-file inputs without changing immutable proof decisions."""
    before, after = dict(origin.repository_path_fingerprints), dict(target.repository_path_fingerprints)
    changed = changed_identity_keys(before, after)
    return [
        {
            **unit,
            "reason_code": unit.get("reason_code")
            or ("dependency-uncertainty" if unit["dependency_uncertainty"] else "verified" if unit["disposition"] == "reused" else "input-proof-failed"),
            "input_changes": {role: sorted(changed.intersection(unit[role])) for role in ("owned_paths", "dependency_paths")},
        }
        for unit in units
    ]


def reused_paths(context: dict[str, Any] | None) -> tuple[str, ...]:
    """Return only paths proved reusable by a compiler-bound delta context."""
    return (
        tuple(cast("str", path) for unit in effective_units(context) if unit["disposition"] == "reused" for path in unit["owned_paths"])
        if context is not None
        else ()
    )


def reused_dependency_paths(context: dict[str, Any] | None) -> tuple[str, ...]:
    """Keep inherited source dependencies separate from this worker's actual reads."""
    if context is None:
        return ()
    return tuple(sorted({cast("str", path) for unit in effective_units(context) if unit["disposition"] == "reused" for path in unit["dependency_paths"]}))


def merge_artifact_reads(current: tuple[ArtifactRead, ...], previous: tuple[ArtifactRead, ...], context: dict[str, Any], root: str) -> tuple[ArtifactRead, ...]:
    """Combine fresh reads with proofs supporting the units this audit inherited."""
    repository = PurePosixPath(root)
    rechecked = rechecked_only_paths(effective_units(context), repository)
    return tuple(dict.fromkeys((*current, *(read for read in previous if read.operation == "cargo-manifest" or repository / read.path not in rechecked))))


def combined_findings(payload: dict[str, Any], context: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Keep reused judgments and original provenance alongside fresh findings."""
    if context is None:
        return payload["findings"]
    indices = {ordinal for unit in effective_units(context) if unit["disposition"] == "reused" for ordinal in unit["finding_indices"]}
    preserved = [
        {
            **{key: value for key, value in finding.items() if key != "finding_id"},
            "source_findings": [{"evidence_id": context["evidence_id"], "finding_id": finding["finding_id"]}],
        }
        for ordinal, finding in enumerate(context["original_findings"], start=1)
        if ordinal in indices
    ]
    return [*preserved, *payload["findings"]]
