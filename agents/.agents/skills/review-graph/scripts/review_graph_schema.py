"""Small deterministic validator for review-graph's published JSON schemas."""

import json
import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypedDict
from urllib.parse import quote, unquote, urlsplit

if TYPE_CHECKING:
    from collections.abc import Hashable
    from pathlib import Path


class DiagnosticPayload(TypedDict, closed=True):
    """Fields serialized for one schema diagnostic."""

    path: str
    code: str
    message: str
    accepted_shape: str
    accepted_values: list[object]


class SchemaErrorPayload(TypedDict, closed=True):
    """The complete schema-error wire envelope."""

    diagnostics: list[DiagnosticPayload]
    schema_id: str


@dataclass(frozen=True)
class SchemaDiagnostic:
    """One field-level schema failure with a stable JSON path."""

    path: str
    code: str
    message: str
    accepted_shape: str
    accepted_values: tuple[object, ...] = ()


class SchemaValidationError(ValueError):
    """Aggregate every structural diagnostic from one schema boundary."""

    def __init__(self, schema_id: str, diagnostics: tuple[SchemaDiagnostic, ...]) -> None:
        """Render all diagnostics without dropping field-level detail."""
        self.schema_id = schema_id
        self.diagnostics = diagnostics
        rendered = "; ".join(
            f"{item.path}: {item.message} (accepted shape: {item.accepted_shape}"
            + (f"; accepted values: {', '.join(repr(value) for value in item.accepted_values)}" if item.accepted_values else "")
            + ")"
            for item in diagnostics
        )
        super().__init__(f"schema {schema_id} rejected {len(diagnostics)} field(s): {rendered}")

    def as_dict(self) -> SchemaErrorPayload:
        """Return deterministic diagnostics suitable for a constrained retry."""
        return {
            "diagnostics": [
                {
                    "accepted_shape": item.accepted_shape,
                    "accepted_values": list(item.accepted_values),
                    "code": item.code,
                    "message": item.message,
                    "path": item.path,
                }
                for item in self.diagnostics
            ],
            "schema_id": self.schema_id,
        }


def resolve_schema_ref(root: dict[str, Any], reference: str) -> dict[str, Any]:
    """Resolve a local JSON pointer against the root schema and require an object at its destination."""
    if reference == "#":
        return root
    pointer = unquote(reference, errors="strict")
    if not reference.startswith("#") or not pointer.startswith("#/"):
        msg = f"only local schema references are supported: {reference}"
        raise ValueError(msg)
    if re.search(r"%(?![0-9A-Fa-f]{2})", reference) or re.search(r"~(?![01])", pointer):
        msg = f"invalid schema reference escape: {reference}"
        raise ValueError(msg)
    current: object = root
    for component in pointer[2:].split("/"):
        token = component.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict) and token in current:
            current = current[token]
        elif isinstance(current, list) and re.fullmatch(r"0|[1-9][0-9]*", token) and int(token) < len(current):
            current = current[int(token)]
        else:
            msg = f"schema reference does not resolve: {reference}"
            raise ValueError(msg)
    if not isinstance(current, dict):
        msg = f"schema reference is not an object: {reference}"
        raise TypeError(msg)
    return current


def _type_name(value: object) -> str:  # noqa: PLR0911
    """Classify a Python value using JSON Schema types, distinguishing booleans from integers."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "unknown"


def _accepted_types(schema: dict[str, Any]) -> tuple[str, ...]:
    """Return the declared schema types as a tuple, or an empty tuple for an absent or malformed declaration."""
    raw = schema.get("type")
    if isinstance(raw, str):
        return (raw,)
    if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        return tuple(item for item in raw if isinstance(item, str))
    return ()


def _matches_type(value: object, accepted: tuple[str, ...]) -> bool:
    """Match a JSON value against the allowed types, including integers in the number category."""
    observed = _type_name(value)
    return observed in accepted or (observed == "integer" and "number" in accepted)


def _shape(schema: dict[str, Any]) -> str:
    """Describe the expected type, constant, or enumeration for a schema diagnostic."""
    accepted = _accepted_types(schema)
    if accepted:
        return " | ".join(accepted)
    if "const" in schema:
        return f"constant {schema['const']!r}"
    if "enum" in schema:
        return "enumerated value"
    return "value described by schema"


def _json_value_key(value: object) -> Hashable:
    """Key JSON values by equality, distinguishing booleans from numbers and ignoring object order."""
    if isinstance(value, dict):
        return ("object", frozenset((name, _json_value_key(item)) for name, item in value.items()))
    if isinstance(value, list):
        return ("array", tuple(map(_json_value_key, value)))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return ("number", value)
    if value is None or isinstance(value, (bool, str)):
        return (_type_name(value), value)
    return ("unknown", id(value))


def _valid_uri(value: str) -> bool:
    """Check URI syntax used in retained evidence without resolving the source."""
    # urlsplit strips some leading controls and embedded newlines. Reject the raw input first.
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        return False
    if re.search(r"%(?![0-9A-Fa-f]{2})", value):
        return False
    try:
        parts = urlsplit(value)
        userinfo, _, hostport = parts.netloc.rpartition("@")
        # RFC 3986 permits different delimiters in each component. Percent escapes were checked above.
        components = ((userinfo, ":"), (hostport, ":[]"), (parts.path, ":@/"), (parts.query, ":@/?"), (parts.fragment, ":@/?"))
        # Accessing port checks both its syntax and its allowed range.
        return (
            bool(parts.scheme)
            and (parts.port is None or bool(parts.hostname))
            and all(quote(part, safe="!$&'()*+,;=%" + delimiters) == part for part, delimiters in components)
        )
    except ValueError:
        return False


def valid_elapsed_duration(value: object) -> bool:
    """Check that the execution's magnitude and its conversion to seconds are finite."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return value >= 0 and math.isfinite(value)
        except OverflowError:
            return False
    if not isinstance(value, str):
        return False
    duration = re.fullmatch(r"\+?([0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:([eE][+-]?[0-9]+))?[ \t]*(ms|s|m|h)?", value.strip(" \t"))
    if duration is None:
        return False
    magnitude = float(duration[1] + (duration[2] or ""))
    return math.isfinite(magnitude * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[duration[3] or "s"])


def _diagnose(  # noqa: C901, PLR0912, PLR0913, PLR0915 - references track recursion at the current instance path.
    value: object, schema: dict[str, Any], root: dict[str, Any], path: str, output: list[SchemaDiagnostic], *, references: frozenset[int] = frozenset()
) -> None:
    """Append path-specific diagnostics for the value and its nested schema constraints."""
    reference = schema.get("$ref")
    if isinstance(reference, str):
        target = resolve_schema_ref(root, reference)
        if id(target) in references:
            msg = f"cyclic schema reference {reference} at instance path {path}"
            raise ValueError(msg)
        _diagnose(value, target, root, path, output, references=references | {id(target)})
        return
    if isinstance(condition := schema.get("if"), dict) and isinstance(consequence := schema.get("then"), dict):
        condition_errors: list[SchemaDiagnostic] = []
        _diagnose(value, condition, root, path, condition_errors, references=references)
        if not condition_errors:
            _diagnose(value, consequence, root, path, output, references=references)
    one_of = schema.get("oneOf")
    if isinstance(one_of, list) and one_of and all(isinstance(branch, dict) for branch in one_of):
        branch_diagnostics: list[list[SchemaDiagnostic]] = []
        for branch in one_of:
            diagnostics: list[SchemaDiagnostic] = []
            _diagnose(value, branch, root, path, diagnostics, references=references)
            branch_diagnostics.append(diagnostics)
        matching = tuple(diagnostics for diagnostics in branch_diagnostics if not diagnostics)
        if not matching:
            best = min(branch_diagnostics, key=lambda diagnostics: (len(diagnostics), tuple((item.path, item.code) for item in diagnostics)))
            output.extend(best)
        elif len(matching) > 1:
            output.append(SchemaDiagnostic(path, "oneOf", "matches more than one allowed shape", "exactly one allowed shape"))
    accepted = _accepted_types(schema)
    if accepted and not _matches_type(value, accepted):
        output.append(SchemaDiagnostic(path, "type", f"observed {_type_name(value)}", _shape(schema), accepted))
        return
    if "const" in schema and (_type_name(value) != _type_name(schema["const"]) or value != schema["const"]):
        expected = schema["const"]
        output.append(SchemaDiagnostic(path, "const", f"must equal {expected!r}", _shape(schema), (expected,)))
    enum = schema.get("enum")
    if isinstance(enum, list) and value not in enum:
        output.append(SchemaDiagnostic(path, "enum", f"unknown value {value!r}", _shape(schema), tuple(enum)))
    pattern = schema.get("pattern")
    if isinstance(value, str) and isinstance(pattern, str) and re.fullmatch(pattern, value) is None:
        output.append(SchemaDiagnostic(path, "pattern", f"does not match {pattern}", schema.get("description") or f"string matching {pattern}"))
    elif isinstance(value, str) and schema.get("format") == "uri" and not _valid_uri(value):
        output.append(SchemaDiagnostic(path, "format", "invalid URI", schema.get("description") or "absolute URI"))
    elif value is not None and schema.get("format") == "finite-elapsed-duration" and not valid_elapsed_duration(value):
        output.append(SchemaDiagnostic(path, "format", "duration must convert to finite seconds", schema.get("description") or "finite nonnegative duration"))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum, maximum = schema.get("minimum"), schema.get("maximum")
        if isinstance(minimum, (int, float)) and value < minimum:
            output.append(SchemaDiagnostic(path, "minimum", f"must be at least {minimum}", f"number >= {minimum}"))
        if isinstance(maximum, (int, float)) and value > maximum:
            output.append(SchemaDiagnostic(path, "maximum", f"must be at most {maximum}", f"number <= {maximum}"))
    min_length = schema.get("minLength")
    if isinstance(value, str) and isinstance(min_length, int) and len(value) < min_length:
        output.append(SchemaDiagnostic(path, "minLength", f"must contain at least {min_length} character(s)", f"string length >= {min_length}"))
    if isinstance(value, dict):
        min_properties = schema.get("minProperties")
        if isinstance(min_properties, int) and len(value) < min_properties:
            output.append(SchemaDiagnostic(path, "minProperties", f"must contain at least {min_properties} field(s)", f"object size >= {min_properties}"))
        properties = schema.get("properties", {})
        if not isinstance(properties, dict):
            properties = {}
        required = schema.get("required", [])
        dependencies = schema.get("dependentRequired", {})
        if isinstance(required, list) and isinstance(dependencies, dict):
            required = list(required)
            for name, names in dependencies.items():
                if name in value and isinstance(names, list):
                    required.extend(dependency for dependency in names if dependency not in required)
        if isinstance(required, list):
            for name in required:
                if isinstance(name, str) and name not in value:
                    child_schema = properties.get(name, {})
                    child = child_schema if isinstance(child_schema, dict) else {}
                    output.append(SchemaDiagnostic(f"{path}.{name}", "required", "missing required field", _shape(child)))
        additional = schema.get("additionalProperties", True)
        if additional is False:
            output.extend(
                SchemaDiagnostic(f"{path}.{name}", "unknown", "unknown field", "field declared by this schema") for name in sorted(set(value) - set(properties))
            )
        for name, child_value in value.items():
            child_schema = properties.get(name)
            if isinstance(child_schema, dict):
                _diagnose(child_value, child_schema, root, f"{path}.{name}", output)
            elif isinstance(additional, dict):
                _diagnose(child_value, additional, root, f"{path}.{name}", output)
    if isinstance(value, list):
        min_items = schema.get("minItems")
        max_items = schema.get("maxItems")
        if isinstance(min_items, int) and len(value) < min_items:
            output.append(SchemaDiagnostic(path, "minItems", f"must contain at least {min_items} item(s)", f"array length >= {min_items}"))
        if isinstance(max_items, int) and len(value) > max_items:
            output.append(SchemaDiagnostic(path, "maxItems", f"must contain at most {max_items} item(s)", f"array length <= {max_items}"))
        if schema.get("uniqueItems") is True and len(set(map(_json_value_key, value))) != len(value):
            output.append(SchemaDiagnostic(path, "uniqueItems", "contains duplicate items", "array of unique items"))
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                _diagnose(item, item_schema, root, f"{path}[{index}]", output)


def load_schema(path: Path) -> dict[str, Any]:
    """Load one checked-in schema object."""
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        msg = f"schema root must be an object: {path}"
        raise TypeError(msg)
    return value


def schema_diagnostics(value: object, schema: dict[str, Any]) -> tuple[SchemaDiagnostic, ...]:
    """Return every supported structural failure in stable path order."""
    return _schema_diagnostics(value, schema, schema)


def _schema_diagnostics(value: object, schema: dict[str, Any], root: dict[str, Any]) -> tuple[SchemaDiagnostic, ...]:
    """Check a subschema against its original document root and sort diagnostics by path, code, and message."""
    output: list[SchemaDiagnostic] = []
    _diagnose(value, schema, root, "$", output)
    return tuple(sorted(output, key=lambda item: (item.path, item.code, item.message)))


def require_schema(value: object, schema_path: Path) -> None:
    """Require the same current schema for new and retained payloads."""
    schema = load_schema(schema_path)
    diagnostics = schema_diagnostics(value, schema)
    if diagnostics:
        raise SchemaValidationError(str(schema.get("$id", schema_path)), diagnostics)


def require_schema_definition(value: object, schema_path: Path, definition_name: str, *, omit_context: frozenset[str] = frozenset()) -> None:
    """Validate a named wire shape, optionally omitting transient request context on restore."""
    root = load_schema(schema_path)
    definitions = root.get("$defs")
    if not isinstance(definitions, dict) or not isinstance(definitions.get(definition_name), dict):
        msg = f"schema definition does not exist: {schema_path}#/$defs/{definition_name}"
        raise TypeError(msg)
    if omit_context:
        definition = definitions[definition_name]
        definitions = {
            **definitions,
            definition_name: {
                **definition,
                "properties": {key: spec for key, spec in definition["properties"].items() if key not in omit_context},
                "required": [key for key in definition["required"] if key not in omit_context],
            },
        }
    diagnostics = _schema_diagnostics(value, definitions[definition_name], {**root, "$defs": definitions})
    if diagnostics:
        token = quote(definition_name.replace("~", "~0").replace("/", "~1"), safe="")
        raise SchemaValidationError(f"{root.get('$id', schema_path)}#/$defs/{token}", diagnostics)
