"""Bound audit provenance and compact native scope rendering."""

from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from review_graph_coverage import coverage_reference
from review_graph_integrity import canonical_json, digest_bytes, digest_json
from review_graph_results import parse_json_object
from review_graph_reuse import audit_inputs_document

if TYPE_CHECKING:
    from collections.abc import Sequence

    from review_graph_reuse import AuditInputIdentity, MetadataTransition

# A JSON Pointer into the bound worker payload. Absolute paths are outside review scope.
INSPECTED_PATHS_POINTER = "/files_inspected"
CONTEXT_READS_REFERENCE = "- Dependency/context reads reference: /nearby_contract_owners"


def needs_native_path_reference(path: str) -> bool:
    """Identify a path that cannot round-trip through a native Markdown path list."""
    return ", " in path or "`" in path or path != path.strip() or path.splitlines() != [path]


def independent_context_line(paths: Sequence[str], files: str, *, section_limit: int | None) -> str | None:
    """Render observed dependencies inline when they fit and can be read unambiguously."""
    if not paths:
        return None
    context = ", ".join(paths)
    if any(map(needs_native_path_reference, paths)) or (section_limit is not None and len((files + context).encode()) > section_limit // 2):
        return CONTEXT_READS_REFERENCE
    return f"- Dependency/context reads: {context}"


def metadata_transition_reference(transitions: tuple[MetadataTransition, ...]) -> dict[str, Any]:
    """Bind bounded native output to the complete verified chain in metadata."""
    if not transitions:
        msg = "metadata transition reference requires a nonempty chain"
        raise ValueError(msg)
    content = canonical_json([asdict(item) for item in transitions]).encode()
    return {
        "schema_version": 1,
        "metadata_field": "evidence.fingerprints.metadata_transitions",
        "digest": digest_bytes(content),
        "byte_count": len(content),
        "transition_count": len(transitions),
        "first_source_state": list(transitions[0].before.source_state),
        "last_source_state": list(transitions[-1].after.source_state),
    }


def canonical_worker_payload(content: bytes, *, bound_payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Recover the embedded or referenced worker payload and check it against the expected canonical payload when supplied."""
    prefix = b"- Canonical worker payload: "
    matches = [line.removeprefix(prefix) for line in content.splitlines() if line.startswith(prefix)]
    reference_prefix = b"- Worker payload reference: "
    references = [line.removeprefix(reference_prefix) for line in content.splitlines() if line.startswith(reference_prefix)]
    if references or bound_payload is not None:
        if len(references) != 1 or matches or bound_payload is None:
            msg = "compiled artifact must contain exactly one reference to its bound canonical worker payload"
            raise ValueError(msg)
        if parse_json_object(references[0]) != worker_payload_reference(bound_payload):
            msg = "canonical worker payload reference differs from its bound metadata"
            raise ValueError(msg)
        return bound_payload
    if len(matches) != 1:
        msg = "compiled artifact must contain exactly one canonical worker payload"
        raise ValueError(msg)
    return parse_json_object(matches[0])


def worker_payload_reference(payload: dict[str, Any]) -> dict[str, Any]:
    """Identify the complete canonical payload in the report's metadata artifact."""
    content = canonical_json(payload).encode()
    return {
        "schema_version": 1,
        "metadata_field": "expectation.canonical_worker_payload",
        "digest": digest_bytes(content),
        "byte_count": len(content),
        "coverage_units": len(payload.get("coverage_units", [])),
    }


def audit_input_reference(inputs: AuditInputIdentity) -> dict[str, Any]:
    """Bind the full input identity, including retained instruction text."""
    return {"schema_version": 1, "metadata_field": "expectation.audit_input_identity", "digest": digest_json(audit_inputs_document(inputs))}


def independent_scope_body(scope: str, inputs: AuditInputIdentity, *, section_limit: int) -> str:
    """Keep small independent identities inline and bound large ones by digest."""
    inline = scope + "\n- Audit input identity: " + canonical_json(audit_inputs_document(inputs))
    if len(inline.encode()) <= section_limit:
        return inline
    return scope + "\n- Audit input identity reference: " + canonical_json(audit_input_reference(inputs))


def review_scope_body(
    payload: dict[str, Any], *, mode: str, audit_inputs: AuditInputIdentity | None, coverage_reuse: dict[str, Any] | None, compact: bool = False
) -> str:
    """Render exact inline provenance or a bounded, digest-backed metadata view."""
    if compact:
        lines = [
            "- Files: bundle-only synthesis"
            if mode == "synthesis" and not payload["files_inspected"]
            else f"- Files: {len(payload['files_inspected'])} inspected paths; full list in bound worker payload",
            f"- Nearby contract owners: {len(payload['nearby_contract_owners'])} context paths; full list in bound worker payload",
            f"- Worker payload reference: {canonical_json(worker_payload_reference(payload))}",
        ]
    else:
        canonical_payload = canonical_json(payload)
        lines = [
            f"- Files: {', '.join(payload.get('files_inspected', [])) or ('bundle-only synthesis' if mode == 'synthesis' else 'blocked-before-inspection')}",
            f"- Nearby contract owners: {', '.join(payload.get('nearby_contract_owners', [])) or 'none'}",
            f"- Worker payload digest: {digest_bytes(canonical_payload.encode())}",
            f"- Canonical worker payload: {canonical_payload}",
        ]
    if audit_inputs is not None:
        inputs = audit_inputs_document(audit_inputs)
        if compact:
            reference = audit_input_reference(audit_inputs)
            lines.append(f"- Audit input identity reference: {canonical_json(reference)}")
        else:
            lines.append(f"- Audit input identity: {canonical_json(inputs)}")
    if coverage_reuse is not None:
        lines.append(f"- Coverage reuse reference: {canonical_json(coverage_reference(coverage_reuse))}")
    return "\n".join(lines)
