"""Bind external instruction and own-protocol reads independently of source paths."""

import base64
import re
import shlex
from copy import deepcopy
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from review_graph_artifact_read import ArtifactRead, bind_artifact_read
from review_graph_control import read_control_file
from review_graph_discovery import SourceDiscovery, bind_discovery, load_reader_snapshot, reader_state
from review_graph_execution import interpreter_identity
from review_graph_files import open_regular_file
from review_graph_git_objects import GitPathIdentity, git_object_id
from review_graph_handoffs import literal_command_words
from review_graph_integrity import canonical_json, digest_bytes, digest_json
from review_graph_reads import PACKET_COMPLETENESS_QUERY, PACKET_EXCERPTS_QUERY, excerpt_query, ledger_commands, scanner_argv, shell_words, source_read_operands
from review_graph_results import EvaluationBoundaryError, parse_json_object, read_json_object
from review_graph_schema import SchemaDiagnostic, SchemaValidationError, load_schema, resolve_schema_ref, schema_diagnostics
from review_graph_selection import CaptureSelection
from review_graph_user_instruction import user_read_identity

if TYPE_CHECKING:
    from collections.abc import Collection


class MissingReadProvenanceError(ValueError):
    """A completed judgment omitted required instruction declarations."""


@dataclass(frozen=True)
class BoundRuntimeReads:
    """Compiler-verified external inputs, exact executions and selection dependencies."""

    inputs: tuple[tuple[str, str], ...]
    commands: tuple[str, ...]
    discoveries: tuple[SourceDiscovery, ...]
    artifacts: tuple[ArtifactRead, ...]


def file_identity(path: str) -> str:
    """Read one concrete regular file without symlink traversal."""
    target = Path(path)
    if not target.is_absolute() or target.resolve() != target or not target.is_file():
        msg = f"runtime read requires an existing absolute regular file without symlinks: {path}"
        raise ValueError(msg)
    return digest_bytes(target.read_bytes())


def verify_runtime_inputs(inputs: tuple[tuple[str, str], ...], repository: str) -> None:
    """Reject changed, missing, or repository files relabelled as external reads."""
    root = Path(repository)
    for path, digest in inputs:
        if Path(path).is_relative_to(root) or (user_read_identity(path) or file_identity(path)) != digest:
            msg = f"runtime read identity changed or is not external: {path}"
            raise ValueError(msg)


def require_instruction_reads(dispatch: dict[str, Any], payload: dict[str, Any]) -> None:
    """Check declarations, not comprehension or whether a command actually ran."""
    if payload.get("status") not in {"completed", "no-findings"}:
        return
    root = Path(dispatch.get("repository_root", "."))
    declared = {str(root / path) for path in payload.get("nearby_contract_owners", [])}
    # An instruction under owned scope is correctly recorded in files_inspected.
    declared.update(str(root / path) for path in payload.get("files_inspected", []))
    missing = set(dispatch.get("required_read_paths", [])) - declared
    if missing:
        msg = "required instruction-read provenance missing from nearby_contract_owners (or owned files_inspected): " + ", ".join(sorted(missing))
        raise MissingReadProvenanceError(msg)


def _capture_arguments_match(arguments: list[str], requested_paths: tuple[str, ...]) -> bool:
    """Recognize the capture interface and bind any retained selectors to the observed output."""
    arguments = [word for word in arguments if not word.startswith("--output=")]
    options = arguments[::2]
    allowed = {"--mode", "--repo", "--base", "--path", "--output"}
    retained = {"--paths-from-capture", "--paths-digest"}
    if len(arguments) % 2 or set(options) - allowed - retained:
        return False
    if retained.isdisjoint(options):
        return True
    selection = CaptureSelection.from_tail(arguments)
    return selection is not None and retained.isdisjoint(options[:-2]) and "--path" not in options and selection.read() == list(requested_paths)


def _capture_output(command: str, dispatch: dict[str, Any]) -> str | None:  # noqa: PLR0911 - reject every unbound protocol boundary.
    """Bind the framework's exact capture operation and its observed JSON output."""
    prefix = dispatch.get("state_verification_command", "")
    observation = next((item for item in dispatch.get("audit_observations", {}).values() if command == item["capture_command"]), None)
    if not prefix or (observation is None and not command.startswith(prefix + " > ")):
        return None
    from review_graph_execution import command_prefix  # noqa: PLC0415 - optional bound runner identity.
    from review_graph_session import ORIGIN_FILE, runtime_command  # noqa: PLC0415 - optional framework capture identity.

    suffix = shlex.quote(observation["capture_path"]) if observation is not None else command[len(prefix) + 3 :]
    try:
        words = literal_command_words(prefix)
        outputs = shlex.split(suffix)
    except ValueError:
        return None
    if len(outputs) != 1 or suffix != shlex.quote(outputs[0]):
        return None
    executable = runtime_command(Path(__file__).with_name("capture_scope.py"))
    if reference := dispatch.get("runtime_snapshot"):
        root = Path(reference["path"]).parent
        executable = command_prefix(dispatch.get("execution_context"))
        if (origin_path := root / ORIGIN_FILE).is_file() and read_json_object(origin_path)["helper_version"] is not None:
            executable.extend(("-E", "-s"))
        executable.append(str(root / "skills/review-graph/scripts/capture_scope.py"))
    if words[: len(executable)] != executable:
        return None
    path = outputs[0]
    if Path(path).is_relative_to(Path(dispatch["repository_root"])):
        return None
    from review_graph_reuse import source_snapshot  # noqa: PLC0415 - identity module cycle, parsed only for protocol captures.

    try:
        file_identity(path)
        snapshot = source_snapshot(read_json_object(Path(path)))
        if not _capture_arguments_match(words[len(executable) :], snapshot.requested_paths):
            return None
    except OSError, ValueError, TypeError:
        # A failed capture stays in the ledger as an unclassified command. It
        # cannot certify protocol provenance or prevent a blocked submission.
        return None
    states = [tuple(dispatch["source_state"])]
    states.extend(
        tuple(item["after"][key] for key in ("scope_fingerprint", "captured_worktree_fingerprint", "repository_state_fingerprint"))
        for item in dispatch.get("external_metadata_transitions", [])
    )
    return path if snapshot.repository_root == dispatch["repository_root"] and snapshot.source_state in states else None


def _instruction_read(command: str, dispatch: dict[str, Any]) -> dict[str, str] | None:
    """Recognize only this dispatch's verified, bounded full-text reader."""
    context = dispatch.get("instruction_context")
    words = shell_words(command)
    if context is None or words is None:
        return None
    prefix = context["read_command"]
    suffix = words[len(prefix) :]
    if words[: len(prefix)] != prefix or len(suffix) != 4 or suffix[0] != "--path" or suffix[2] != "--chunk":
        return None
    if suffix[1] not in dispatch["instruction_paths"]:
        return None
    try:
        chunk = int(suffix[3])
    except ValueError:
        return None
    from review_graph_instructions import InstructionChunkOutOfRangeError, load_manifest, read_manifest_chunk  # noqa: PLC0415 - bounded reader uses this module's file identity helper.

    reference = context["manifest"]
    manifest_path = Path(reference["path"])
    manifest = load_manifest(manifest_path, reference["digest"])
    try:
        read_manifest_chunk(manifest, suffix[1], chunk)
    except InstructionChunkOutOfRangeError:
        # A failed read remains an unclassified command in blocked evidence.
        return None
    record = next((item for item in manifest["files"] if item["path"] == suffix[1]), None)
    if record is None:
        msg = "instruction file is not in the bound manifest"
        raise ValueError(msg)
    return {
        reference["path"]: reference["digest"],
        record["snapshot_path"]: record["digest"],
        record["path"]: user_read_identity(record["path"]) or record["digest"],
    }


def _payload_input(path: str, dispatch: dict[str, Any], payload: dict[str, Any]) -> dict[str, str]:
    """Bind only a regular external file containing this node's actual semantic payload."""
    if Path(path).is_relative_to(Path(dispatch["repository_root"])):
        msg = "protocol payload input must be outside the source repository"
        raise ValueError(msg)
    digest = file_identity(path)
    content = Path(path).read_bytes()
    if digest_bytes(content) != digest or canonical_json(parse_json_object(content)) != canonical_json(payload):
        msg = "protocol payload input differs from the submitted worker payload"
        raise ValueError(msg)
    return {path: digest}


def rejected_entries(value: Any) -> list[Any]:
    """Recover the ordered slots of a rejected flat collection, including redundant array wrappers.

    None at the field boundary is absent. Inside an array it occupies a repairable slot.
    Objects, strings (including newlines), and duplicates stay intact.
    """
    pending = [] if value is None else [value]
    entries = []
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(reversed(item))
        else:
            entries.append(item)
    return entries


def _recorded_text(value: Any) -> list[str]:
    """Keep every string in order. Malformed non-text entries remain in the immutable receipt."""
    return [entry for entry in rejected_entries(value) if isinstance(entry, str)]


def rejected_read_ledgers(payload: dict[str, Any]) -> dict[str, list[str]]:
    """Use the same recorded text for isolation checks and corrections."""
    return {key: _recorded_text(payload.get(key)) for key in ("files_inspected", "nearby_contract_owners", "commands_executed")}


class PublicationOperation(StrEnum):
    """Operations issued by a worker's persistence contract."""

    REVIEW = "review"
    PUBLISH = "publish"
    PERSIST = "persist"


@dataclass(frozen=True, slots=True)
class PublicationFile:
    """An explicit redirect attached to exactly one operation."""

    operation: PublicationOperation
    path: str

    def __post_init__(self) -> None:
        """Reject malformed file operations before binding or retrying."""
        if not isinstance(self.operation, PublicationOperation) or not isinstance(self.path, str) or not Path(self.path).is_absolute():
            msg = f"publication inputs require an operation and an absolute path, received {self.path!r}"
            raise ValueError(msg)

    @classmethod
    def parse(cls, raw: object) -> PublicationFile:
        """Keep the exact pathname spelling, including on rejected submissions."""
        match raw:
            case {"operation": str(op), "path": str(path)} if len(raw) == 2 and op in PublicationOperation:
                return cls(PublicationOperation(op), path)
            case _:
                msg = "publication inputs require an operation and an absolute path"
                raise ValueError(msg)


def publication_files(payload: dict[str, Any]) -> tuple[PublicationFile, ...]:
    """Parse before consulting files or attempting a correction."""
    rows = payload.get("publication_inputs", [])
    if not isinstance(rows, list):
        msg = "publication inputs require an operation and an absolute path"
        raise ValueError(msg)  # noqa: TRY004 - malformed submission errors are recoverable by the publication protocol.
    return tuple(map(PublicationFile.parse, rows))


def isolation_attempts(document: dict[str, Any]) -> list[str]:
    """List the node's retained isolation failures, excluding separate receipt files."""
    target = Path(document["worker_payload_path"])
    return sorted(str(path) for path in target.parent.glob(f"{document['node_id']}.isolation-rejected.*.json") if not path.name.endswith(".receipt.json"))


def correction_owner(dispatch: dict[str, Any]) -> str:
    """A clean isolation replacement has its own ledger and one correction."""
    node = str(dispatch["node_id"])
    return f"{node}.replacement" if isolation_attempts(dispatch) else node


def stdin_rejections(dispatch: dict[str, Any]) -> list[Path]:
    """Find only the active worker's retained submissions."""
    if "worker_payload_path" not in dispatch or "node_id" not in dispatch:
        return []
    return list(Path(dispatch["worker_payload_path"]).parent.glob(f"{correction_owner(dispatch)}.stdin-rejected.*.json"))


def read_stdin_rejection(receipt_path: Path, owner: str) -> tuple[dict[str, Any], str]:
    """Verify the retained receipt before using either the rejection history or its attempt budget."""
    with open_regular_file(receipt_path, requirement="expected regular stdin rejection receipt", wrap_open_error=True) as stream:
        content = stream.read()
    digest = digest_bytes(content)
    if receipt_path.name != f"{owner}.stdin-rejected.{digest.removeprefix('sha256:')}.json":
        msg = "publication rejection receipt digest changed"
        raise ValueError(msg)
    return parse_json_object(content), digest


def _only_reported_repairs(dispatch: dict[str, Any], receipt: dict[str, Any], payload: dict[str, Any]) -> bool:
    """Reconstruct the only permitted correction from the sealed receipt and compare the whole submission."""
    expected: dict[str, Any] = deepcopy(receipt["payload"])
    # File operations are verified separately. Inspection commands cannot change.
    if "publication_inputs" in payload:
        expected["publication_inputs"] = payload["publication_inputs"]
    # An incomplete request can be reported alongside an invalid location.
    # Allow the same structural repair as a standalone schema rejection.
    if "validation_requirements" in payload and not receipt.get("requires_dispatch_restore") and receipt.get("invalid_locations"):
        schema = _judgment_schema(dispatch)
        field = schema["properties"]["validation_requirements"]
        if preserves_field(schema, field, expected.get("validation_requirements"), payload["validation_requirements"]):
            expected["validation_requirements"] = payload["validation_requirements"]
    try:
        for index in receipt["invalid_locations"]:
            expected["findings"][index]["location"] = payload["findings"][index]["location"]
    except IndexError, KeyError, TypeError:
        return False
    return canonical_json(expected) == canonical_json(payload)


def _preserves_items(root: dict[str, Any], field: dict[str, Any], original: Any, corrected: Any) -> bool:
    """Keep ordered evidence after repairing an array's shape."""
    # A scalar command still records one invocation. Deduplication is legal only
    # for arrays whose schema requires unique values, never for command ledgers.
    entries = rejected_entries(original)
    if field.get("uniqueItems"):
        entries = list({canonical_json(item): item for item in entries}.values())
    replacements = corrected if isinstance(corrected, list) else []
    if field["items"].get("type") == "string" and len(replacements) < len(entries):
        # Removing a placeholder can move later text, but cannot change its order or multiplicity.
        remaining = iter(replacements)
        return all(value in remaining for value in entries if isinstance(value, str) and value.strip())
    if len(replacements) < len(entries) and ("properties" in field["items"] or "oneOf" in field["items"]):
        return False  # A malformed finding or validation record retains its slot.
    return all(preserves_field(root, field["items"], value, replacements[index] if index < len(replacements) else None) for index, value in enumerate(entries))


def preserves_field(root: dict[str, Any], field: dict[str, Any], original: Any, corrected: Any) -> bool:
    """Keep every valid value in place when repairing a malformed container."""
    if canonical_json(original) == canonical_json(corrected):
        return True
    if "$ref" in field:
        field = resolve_schema_ref(root, field["$ref"])
    if not schema_diagnostics(original, {**field, "$defs": root.get("$defs", {})}):
        return False
    if "items" in field:
        return _preserves_items(root, field, original, corrected)
    if isinstance(original, list):
        # A wrapped scalar can be unwrapped only when it identifies one value.
        entries = rejected_entries(original)
        return len(entries) == 1 and preserves_field(root, field, entries[0], corrected)
    if isinstance(original, dict):
        # Validation requirements and Git dependencies have multiple allowed shapes.
        fields = {key: spec for shape in field.get("oneOf", [field]) for key, spec in shape.get("properties", {}).items()}
        values = corrected if isinstance(corrected, dict) else {}
        return bool(fields) and all(preserves_field(root, fields[key], value, values.get(key)) for key, value in original.items() if key in fields)
    # A non-text placeholder in a record slot carries no record fields.
    # Retain free text and scalar attestations even when the schema rejects them.
    placeholder = bool(field.get("type") == "object" and isinstance(corrected, dict) and not isinstance(original, str))
    return placeholder or original is None or (isinstance(original, str) and not original.strip())


def permits_attestation_repair(dispatch: dict[str, Any], payload: dict[str, Any]) -> bool:
    """A supplied attestation can be unwrapped, never reversed or coerced."""
    schema = _judgment_schema(dispatch)
    facts = {"source_mutated": False, "git_mutated": False, "command_policy_attested": True}
    facts.update({key: field["const"] for key, field in schema["properties"].items() if isinstance(field.get("const"), bool)})
    return all(len(values := rejected_entries(payload[key])) == 1 and values[0] is facts[key] for key in payload.keys() & facts.keys())


def _judgment_schema(dispatch: dict[str, Any]) -> dict[str, Any]:
    name = "independent-payload" if dispatch["mode"] == "independent-review" else "review-payload"
    return load_schema(Path(__file__).resolve().parents[1] / "references/schemas" / f"{name}.schema.json")


def _bound_finding_diagnostics(schema: dict[str, Any], original: dict[str, Any], payload: dict[str, Any]) -> list[SchemaDiagnostic]:
    """Report changes to supplied fields even when another finding is incomplete."""
    shape = schema["properties"]["findings"]["items"]
    diagnostics = []
    proposed = payload.get("findings")
    if not isinstance(proposed, list):
        return []
    for index, (before, after) in enumerate(zip(rejected_entries(original.get("findings")), proposed, strict=False)):
        if not isinstance(before, dict) or not isinstance(after, dict):
            continue
        missing = [key for key in shape["required"] if key not in before]
        guidance = f" Supply the missing {', '.join(missing)} from evidence." if missing else ""
        for key, field in shape["properties"].items():
            if key in before and key in after and not preserves_field(schema, field, before[key], after[key]):
                diagnostics.append(
                    SchemaDiagnostic(
                        f"$.findings[{index}].{key}",
                        "boundField",
                        "publication correction requires preserving this bound value." + guidance,
                        "original finding value",
                    )
                )
    return diagnostics


def _preserves_judgments(dispatch: dict[str, Any], receipt: dict[str, Any], payload: dict[str, Any]) -> bool:
    """Use the same repair rule for audit and independent-review evidence."""
    schema = _judgment_schema(dispatch)
    original: dict[str, Any] = receipt["payload"]
    # Coverage partitions can repair missing or misspelled dependency
    # references. The underlying read ledgers remain immutable.
    if "coverage_units" in original and "coverage_units" in payload:
        original = deepcopy(original)
        for before, after in zip(rejected_entries(original["coverage_units"]), payload["coverage_units"], strict=False):
            if isinstance(before, dict) and isinstance(before.get("dependency_paths"), list):
                paths = _recorded_text(before["dependency_paths"])
                declared = _recorded_text(original.get("nearby_contract_owners"))
                if all(path in after["dependency_paths"] for path in paths if path in declared):
                    before["dependency_paths"] = after["dependency_paths"]
    checked_separately = {"publication_inputs", "commands_executed", "files_inspected", "nearby_contract_owners"}
    # Reassessments are inadmissible unless requested by the immutable dispatch.
    if not (dispatch.get("coverage_reuse") or {}).get("validation_reassessment"):
        checked_separately.add("validation_reassessments")
    return all(
        preserves_field(schema, schema["properties"][key], original[key], payload.get(key))
        for key in (original.keys() & schema["properties"].keys()) - checked_separately
    )


type Publication = PublicationOperation | PublicationFile


def _publication_commands(dispatch: dict[str, Any], rows: tuple[PublicationFile, ...]) -> tuple[Publication, ...]:
    """A bare operation represents direct stdin. A registered file requires a redirect."""
    operations = rows or (PublicationOperation.REVIEW, PublicationOperation.PUBLISH)
    persistence = dispatch.get("worker_payload_persistence", {})
    return tuple(op for op in operations if persistence.get(f"{op.operation if isinstance(op, PublicationFile) else op}_command"))


def _matches_publication(command: str, dispatch: dict[str, Any], publication: Publication) -> bool:
    """Check exact argv and parse only the single literal operand following the redirect."""
    op = publication.operation if isinstance(publication, PublicationFile) else publication
    argv = shlex.join(dispatch["worker_payload_persistence"][f"{op}_command"])
    if isinstance(publication, PublicationOperation):
        return command == argv
    prefix = argv + " < "
    if not command.startswith(prefix):
        return False
    try:
        return literal_command_words(command[len(prefix) :]) == [publication.path]
    except ValueError:
        return False


def _matches_correction(commands: list[str], dispatch: dict[str, Any], rows: tuple[PublicationFile, ...]) -> bool:
    operations = _publication_commands(dispatch, rows)
    if not rows and dispatch["mode"] in {"audit", "independent-review"} and operations == (PublicationOperation.REVIEW, PublicationOperation.PUBLISH):
        # A failed preview consumes no attempt. Retain each direct-stdin preview before the one real submission.
        return (
            bool(commands)
            and _matches_publication(commands[-1], dispatch, operations[-1])
            and all(_matches_publication(command, dispatch, operations[0]) for command in commands[:-1])
        )
    if len(commands) not in (1, len(operations)) or len(commands) > len(operations):
        return False
    # A Python preflight registers the file without executing a shell command.
    return all(_matches_publication(cmd, dispatch, op) for cmd, op in zip(commands, operations[-len(commands) :], strict=True))


def _preserves_history(dispatch: dict[str, Any], receipt: dict[str, Any], payload: dict[str, Any]) -> bool:
    """Keep all invocations and each required path in first-read order."""
    if receipt.get("retry_allowed") is False and not receipt.get("requires_dispatch_restore"):
        return False
    independent = dispatch["mode"] == "independent-review"
    for key, entries in rejected_read_ledgers(receipt["payload"]).items():
        if key == "files_inspected" or (independent and key == "nearby_contract_owners"):
            entries = list(dict.fromkeys(entries))
        if payload.get(key, [])[: len(entries)] != entries:
            return False
        if key == "commands_executed" and payload.get(key, []) != entries:
            current = publication_files(payload)[len(publication_files(receipt["payload"])) :]
            if not _matches_correction(payload[key][len(entries) :], dispatch, current):
                return False
            # Compare judgments without the correction commands. File bytes are bound separately.
            payload = {**payload, key: entries}
    if receipt.get("invalid_locations") or receipt.get("requires_dispatch_restore"):
        return _only_reported_repairs(dispatch, receipt, payload)
    return _preserves_judgments(dispatch, receipt, payload)


@dataclass(frozen=True, slots=True)
class PublicationBindings:
    """Verified input files and the ledger prefix backed by an original direct-stdin receipt."""

    files: tuple[PublicationFile, ...]
    inputs: dict[str, str]
    direct_prefix: int = 0


def rejected_payload(content: bytes) -> dict[str, Any] | None:
    """An unreadable submission binds its original bytes but supplies no correctable evidence."""
    try:
        return parse_json_object(content)
    except EvaluationBoundaryError:
        return None


def _verified_rejection(dispatch: dict[str, Any], receipt_path: Path) -> tuple[dict[str, Any], str]:
    """Authenticate the original bytes and dispatch before comparing any proposed fields."""
    owner = correction_owner(dispatch)
    receipt, digest = read_stdin_rejection(receipt_path, owner)
    previous = receipt["payload"]
    content = base64.b64decode(receipt["content_base64"], validate=True)
    if (
        receipt["node_id"] != dispatch["node_id"]
        or receipt["owner"] != owner
        or receipt["contract_digest"] != digest_json(read_json_object(Path(dispatch["worker_payload_persistence"]["input_path"])))
        or digest_bytes(content) != receipt["payload_digest"]
        or canonical_json(rejected_payload(content)) != canonical_json(previous)
        or (previous is None and (receipt.get("retry_allowed") is not False or receipt.get("requires_dispatch_restore")))
    ):
        msg = "publication correction requires this node's original rejection, contract and read history"
        raise ValueError(msg)
    return receipt, digest


def preview_retry_state(dispatch: dict[str, Any]) -> tuple[int, bool]:
    """Report the active worker's retained budget without recording the preview as an attempt."""
    attempts = stdin_rejections(dispatch)
    if len(attempts) >= 2:
        return 2, False
    if not attempts:
        return 1, True
    first, _ = _verified_rejection(dispatch, attempts[0])
    return 1, first.get("retry_allowed") is True


def incomplete_finding_diagnostics(dispatch: dict[str, Any], payload: dict[str, Any]) -> list[SchemaDiagnostic]:
    """Supplement structural errors with evidence conflicts from the same independent review."""
    attempts = stdin_rejections(dispatch)
    if dispatch["mode"] != "independent-review" or len(attempts) != 1:
        return []
    receipt, _ = _verified_rejection(dispatch, attempts[0])
    if receipt["payload"] is None:
        return []
    return _bound_finding_diagnostics(_judgment_schema(dispatch), receipt["payload"], payload)


def _require_preserved_history(dispatch: dict[str, Any], receipt: dict[str, Any], payload: dict[str, Any]) -> None:
    """Explain a conflicting finding without changing the rules for accepting evidence."""
    if _preserves_history(dispatch, receipt, payload):
        return
    if dispatch["mode"] == "independent-review" and receipt.get("retry_allowed"):
        schema = _judgment_schema(dispatch)
        if diagnostics := _bound_finding_diagnostics(schema, receipt["payload"], payload):
            raise SchemaValidationError(schema["$id"], tuple(diagnostics))
    msg = "publication correction requires this node's original rejection, findings, validation requirements, failed checks and read history"
    raise ValueError(msg)


def _original_submission(dispatch: dict[str, Any], payload: dict[str, Any], submitted_digest: str | None) -> PublicationBindings:
    """Bind the first submission and enforce one correction for every transport."""
    attempts = stdin_rejections(dispatch)
    if not attempts:
        return PublicationBindings((), {})
    if len(attempts) > 1:
        msg = "publication correction exhausted. Retain both rejected submissions."
        raise ValueError(msg)
    receipt_path = attempts[0]
    receipt, digest = _verified_rejection(dispatch, receipt_path)
    _require_preserved_history(dispatch, receipt, payload)
    previous = receipt["payload"]
    original = publication_files(previous)
    if publication_files(payload)[: len(original)] != original or receipt["input_path"] != (original[-1].path if original else None):
        msg = "publication correction requires this node's original input and read history"
        raise ValueError(msg)
    history: dict[str, str] = {str(receipt_path): digest}
    for row in original:
        path = row.path
        if file_identity(path) != receipt["payload_digest"]:
            msg = "rejected publication input bytes changed"
            raise ValueError(msg)
        history[path] = receipt["payload_digest"]
    if receipt.get("requires_dispatch_restore") and not receipt["invalid_locations"]:
        # Compilation has the parsed payload. The loop above already verified each original file's bytes.
        unchanged = canonical_json(payload) == canonical_json(previous) if submitted_digest is None else submitted_digest == receipt["payload_digest"]
        if unchanged:
            return PublicationBindings((), history)
    if submitted_digest == receipt["payload_digest"]:
        raise ValueError(receipt["error"])
    direct_prefix = 0 if original else len(_recorded_text(previous.get("commands_executed")))
    return PublicationBindings(original, history, direct_prefix)


def bind_publication_inputs(dispatch: dict[str, Any], payload: dict[str, Any], content: bytes | None = None) -> PublicationBindings:
    """Bind structured publication records to exact stdin bytes and immutable history."""
    digest = digest_bytes(content) if content is not None else None
    rows = publication_files(payload)
    original = _original_submission(dispatch, payload, digest)
    bindings = original.inputs.copy()
    current = rows[len(original.files) :]
    for row in current:
        path = row.path
        if digest is not None:
            if Path(path).is_relative_to(dispatch["repository_root"]) or file_identity(path) != digest:
                msg = "protocol payload input differs from the submitted worker payload bytes or is not external"
                raise ValueError(msg)
            bindings[path] = digest
        else:
            bindings.update(_payload_input(path, dispatch, payload))
    if (
        original.inputs
        and rows
        and (
            not 1 <= len(current) <= 2
            or current[-1].operation not in {PublicationOperation.PUBLISH, PublicationOperation.PERSIST}
            or any(row.operation is not PublicationOperation.REVIEW or row.path != current[-1].path for row in current[:-1])
        )
    ):
        msg = "publication correction requires optional review and one terminal publication of the same corrected file"
        raise ValueError(msg)
    return PublicationBindings(rows, bindings, original.direct_prefix)


class ProtocolQuery(StrEnum):
    """The bounded JSON operations allowed on a worker's own sidecars."""

    KEYS = "keys"
    DISPATCH_KEYS = ".dispatch | keys"
    FIELDS = "field-list"


@dataclass(frozen=True, slots=True)
class JsonRead:
    """A literal, single-input jq invocation. Its owner still has to bind the input."""

    query: str
    path: str

    @classmethod
    def parse(cls, command: str) -> JsonRead | None:
        """Reject options, multiple inputs and shell expressions before decoding a query."""
        if command.lstrip().startswith("jq"):
            try:
                words = literal_command_words(command)
            except ValueError:
                return None
            match words:
                case ["jq", query, path] if not query.startswith("-") and Path(path).is_absolute():
                    return cls(query, path)
                case _:
                    return None
        return None

    @property
    def protocol_query(self) -> ProtocolQuery | None:
        """Allow literal identifiers only, bounding the list, path depth and total size."""
        if self.query in (ProtocolQuery.KEYS, ProtocolQuery.DISPATCH_KEYS):
            return ProtocolQuery(self.query)
        if len(self.query) > 1024:
            return None
        paths = self.query.split(",")
        if len(paths) <= 16 and all(re.fullmatch(r"(?:\.[A-Za-z_][A-Za-z_0-9]*){1,8}", path.strip(" \t")) for path in paths):
            return ProtocolQuery.FIELDS
        return None


def bound_jq_inputs(line: str, paths: Collection[str]) -> tuple[str, ...]:
    """Keep jq on a runtime input under the protocol grammar, even with unsupported options."""
    if not paths or "jq" not in line:
        return ()
    match shell_words(line):
        case ["jq", _, *args]:
            return tuple(path for path in args if path in paths)
        case _:
            return ()


def _json_read(command: str, dispatch: dict[str, Any]) -> dict[str, str] | None:
    """Match literal queries on this node's sidecars or a verified inspection packet."""
    if (read := JsonRead.parse(command)) is None:
        return None
    query, path = read.query, read.path
    if path in dispatch.get("protocol_input_paths", ()):
        return {path: file_identity(path)} if read.protocol_query is not None else None
    packet = dispatch.get("shared_inspection_evidence") or {}
    if path != packet.get("source_packet_path") or file_identity(path) != packet["source_packet_digest"]:
        return None
    if query not in {"keys", ".budget, (.excerpts | length), (.excerpts[0]|keys)", PACKET_COMPLETENESS_QUERY, PACKET_EXCERPTS_QUERY}:
        selected = next((name for name in dispatch.get("owned_paths", ()) if query == excerpt_query(name)), None)
        if selected is None or not any(item["path"] == selected for item in read_json_object(Path(path))["excerpts"]):
            return None
    return {path: packet["source_packet_digest"]}


def _operation_inputs(
    command: str, dispatch: dict[str, Any], scanner_payload: dict[str, Any] | None, allowed: dict[str, str]
) -> tuple[dict[str, str], SourceDiscovery | ArtifactRead | None] | None:
    """Bind a recognized inspection to its inputs and optional discovery query."""
    if (inputs := _instruction_read(command, dispatch) or _json_read(command, dispatch)) is not None:
        return inputs, None
    if (artifact := bind_artifact_read(command, dispatch)) is not None:
        proof, inputs = artifact
        return inputs, proof
    if (output := _capture_output(command, dispatch)) is not None:
        inputs = {output: file_identity(output)}
        observation = next((item for item in dispatch.get("audit_observations", {}).values() if command == item["capture_command"]), None)
        if observation is not None:
            receipt = observation["receipt_path"]
            if not isinstance(receipt, str):
                msg = "protocol capture receipt_path must be a string"
                raise TypeError(msg)
            inputs[receipt] = file_identity(receipt)
            if read_json_object(Path(receipt)).get("capture_digest") != inputs[output]:
                msg = "protocol capture receipt differs from its captured bytes"
                raise ValueError(msg)
        return inputs, None
    if scanner_payload is not None and (scanner := _scanner_inputs(command, dispatch, scanner_payload, allowed)) is not None:
        return scanner, None
    if (discovered := bind_discovery(command, dispatch)) is not None:
        query, binding = discovered
        return dict([binding]), query
    return None


def _protocol_input_bindings(dispatch: dict[str, Any]) -> dict[str, str]:
    """Check generated sidecars against the publication contract's bound canonical input."""
    paths = dispatch.get("protocol_input_paths", [])
    bindings: dict[str, str] = {path: file_identity(path) for path in paths}
    contract_path = dispatch.get("worker_payload_persistence", {}).get("input_path")
    if contract_path not in bindings:
        return bindings
    contract = read_json_object(Path(contract_path))
    if not (reference := contract.get("compiler_preflight")):
        return bindings  # Historical contracts retain their original narrower policy.
    input_path = reference["worker_input_path"]
    if input_path not in bindings or bindings[input_path] != reference["digest"]:
        msg = "protocol input differs from its bound publication contract"
        raise ValueError(msg)
    content = Path(input_path).read_bytes()
    entry = parse_json_object(content)
    canonical_dispatch = entry["dispatch"]
    # The compiler separately verifies metadata transitions and reconciles
    # inherited coverage. Neither rewrites the original publication contract.
    if changed := [
        key for key, value in canonical_dispatch.items() if key not in {"external_metadata_transitions", "coverage_reuse"} and dispatch.get(key) != value
    ]:
        msg = "protocol canonical input differs from the dispatched contract: " + ", ".join(changed)
        raise ValueError(msg)
    expected = {
        **({"coverage_reuse": canonical_dispatch["coverage_reuse"]} if "coverage_reuse" in canonical_dispatch else {}),
        **{key: canonical_dispatch[key] for key in ("mode", "node_id", "owned_paths", "worker_payload_path")},
        "result_contract": entry["result_contract"],
        "schema_version": 1,
        "compiler_preflight": reference,
    }
    if contract != expected:
        msg = "protocol publication contract differs from its canonical input"
        raise ValueError(msg)
    if (execution_path := entry.get("worker_execution_path")) in bindings:
        from review_graph_views import execution_view_bytes  # noqa: PLC0415 - generated sidecar verification without initialization cycles.

        if bindings[execution_path] != digest_bytes(execution_view_bytes(entry, content)):
            msg = "protocol execution view differs from its canonical input"
            raise ValueError(msg)
    return bindings


# An installed scanner can be changed *before* freezing. Review its read boundary
# again before updating the digest. Unknown versions still run without reuse.
_SCANNERS = {
    "python-style-hygiene": (
        "python-production-review/scripts/embedded_python.py",
        "sha256:a5a6918785858da7d492917eae72c73dbd1740393f08ab091e56baea1e5658fd",
        (".py", ".pyi"),
    ),
    "rust-style-hygiene": (
        "rust-production-review/scripts/embedded_rust.py",
        "sha256:35a49cb451e396398235f1700db5c0465105631e025c294acf2db1e27912d0b1",
        (".rs", ".py"),
    ),
}


def _scanner_capture(dispatch: dict[str, Any], paths: set[str]) -> dict[str, str] | None:
    """Check the live files actually opened by a scanner against the pre-audit capture."""
    discovery = dispatch["source_discovery"]
    capture = discovery["capture_path"]
    state = reader_state(dispatch, discovery["command"][-1])
    snapshot, digest = load_reader_snapshot(Path(capture), state)
    if snapshot.capture_mode == "staged" or snapshot.repository_root != dispatch["repository_root"] or not paths.issubset(snapshot.captured_scope_paths):
        return None
    identities = dict(snapshot.repository_path_fingerprints)
    root = Path(snapshot.repository_root)
    for path in paths:
        identity = identities.get(path, "")
        if not identity.startswith("git:") or path in snapshot.repository_symlink_paths:
            return None
        entry = GitPathIdentity.parse(identity)
        if entry.mode not in {"100644", "100755"} or git_object_id("blob", read_control_file(root / path), entry.algorithm) != entry.object_id:
            return None
    return {capture: digest}


def _scanner_inputs(command: str, dispatch: dict[str, Any], payload: dict[str, Any], allowed: dict[str, str]) -> dict[str, str] | None:
    """Accept only a complete, isolated scan by the assigned frozen style reviewer."""
    scanner = _SCANNERS.get(dispatch.get("skill_id", ""))
    reference = dispatch.get("runtime_snapshot")
    discovery = dispatch.get("source_discovery")
    if not scanner or not reference or not discovery or dispatch.get("mode") != "audit" or (argv := scanner_argv(command)) is None:
        return None
    relative, digest, suffixes = scanner
    script = str(Path(reference["path"]).parent / "skills" / relative)
    if script not in dispatch["reference_paths"] or allowed.get(script) != digest or dict(dispatch["runtime_input_digests"]).get(script) != digest:
        return None
    interpreter = interpreter_identity()
    issued = discovery["command"][0]
    if (
        argv[:4] != [issued, "-I", script, "--"]
        or not Path(issued).is_absolute()
        or str(Path(issued).resolve()) != interpreter["path"]
        or Path(interpreter["path"]).is_relative_to(dispatch["repository_root"])
    ):
        return None
    from review_graph_coverage import reused_paths  # noqa: PLC0415 - coverage also consumes normalized read provenance.

    pending = set(dispatch["owned_paths"]).difference(reused_paths(dispatch.get("coverage_reuse")))
    paths = {path for path in pending if path.endswith(suffixes)}
    if len(paths) != len(argv[4:]) or paths != set(argv[4:]) or not paths.issubset(payload.get("files_inspected", ())):
        return None
    try:
        capture = _scanner_capture(dispatch, paths)
    except OSError, ValueError:
        capture = None
    if capture is None:
        return None
    return {script: digest, reference["path"]: reference["digest"], interpreter["path"]: interpreter["digest"], **capture}


def _runtime_input_digests(dispatch: dict[str, Any]) -> dict[str, str]:
    """Collect available dispatch inputs independently of which ones the worker read."""
    allowed: dict[str, str] = dict(dispatch.get("runtime_input_digests", []))
    # Compilation verifies the full proof and its projection before binding reads.
    # Reading the proof does not imply inheriting any of its source judgments.
    if proof := (dispatch.get("coverage_reuse") or {}).get("proof_reference"):
        allowed[proof["path"]] = proof["digest"]
    if reference := dispatch.get("runtime_snapshot"):
        from review_graph_session import verify_snapshot  # noqa: PLC0415 - optional frozen resource verification.

        manifest = verify_snapshot(reference)
        allowed[reference["path"]] = reference["digest"]
        allowed.update((str(Path(reference["path"]).parent / path), digest) for path, digest in manifest.files)
    return allowed


def bind_runtime_reads(dispatch: dict[str, Any], payload: dict[str, Any]) -> BoundRuntimeReads:  # noqa: C901 - classify every line in its original ledger.
    """Only dispatch-owned resources and verified capture outputs can be bound."""
    require_instruction_reads(dispatch, payload)
    root = Path(dispatch.get("repository_root", "."))
    allowed = _runtime_input_digests(dispatch)
    reads: set[str] = set(payload.get("nearby_contract_owners", []))
    protocol: list[str] = []
    discoveries: list[SourceDiscovery] = []
    artifacts: list[ArtifactRead] = []
    publication = bind_publication_inputs(dispatch, payload)
    allowed.update(publication.inputs)
    reads.update(publication.inputs)
    published = bool(publication.inputs)
    protocol_used = False
    publications = _publication_commands(dispatch, publication.files)
    for index, command in enumerate(payload.get("commands_executed", [])):
        lines = ledger_commands(command)
        classified, has_protocol = bool(lines), False
        for line in lines:
            if (operation := _operation_inputs(line, dispatch, payload if line == command else None, allowed)) is not None:
                inputs, query = operation
                allowed.update(inputs)
                reads.update(inputs)
                has_protocol = True
                protocol_used = True
                if isinstance(query, ArtifactRead):
                    artifacts.append(query)
                elif query is not None:
                    discoveries.append(query)
            else:
                unsupported = bound_jq_inputs(line, dispatch.get("protocol_input_paths", ()))
                operands = None if unsupported else source_read_operands(line)
                reads.update(operands or unsupported)
                classified &= operands is not None
        operations = _publication_commands(dispatch, ()) if index < publication.direct_prefix else publications
        if any(_matches_publication(command, dispatch, op) for op in operations):
            published = True
        elif not (classified and has_protocol):
            continue
        protocol.append(command)  # Preserve the whole original execution, including newlines.
    if published or protocol_used or reads.intersection(dispatch.get("protocol_input_paths", [])):
        sidecars = _protocol_input_bindings(dispatch)
        allowed.update(sidecars)
        if published:
            # Direct stdin and file-backed publication consume the same contract.
            reads.update(sidecars)
    own_payload = dispatch.get("worker_payload_path")
    if own_payload in reads:
        allowed.update(_payload_input(own_payload, dispatch, payload))
    bindings = tuple(sorted((path, allowed[path]) for path in reads if path in allowed and not Path(path).is_relative_to(root)))
    verify_runtime_inputs(bindings, str(root))
    return BoundRuntimeReads(bindings, tuple(protocol), tuple(discoveries), tuple(artifacts))


def normalized_read_provenance(inputs: Any) -> dict[str, Any]:
    """Expose only compiler-bound identities, never a worker's classification."""
    if inputs is None or not (inputs.runtime_inputs or inputs.protocol_commands):
        return {}
    return {
        "runtime_inputs": [list(item) for item in inputs.runtime_inputs],
        "protocol_commands": list(inputs.protocol_commands),
        **({"artifact_reads": [asdict(proof) for proof in inputs.artifact_reads]} if inputs.artifact_reads else {}),
    }
