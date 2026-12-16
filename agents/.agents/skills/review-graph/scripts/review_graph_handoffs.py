"""Build capture and workspace commands for audit, fix, and validation nodes."""

import re
import shlex
from pathlib import Path
from typing import Any

from review_graph_session import runtime_command


def _literal_piece(piece: str) -> str:
    """Remove shell quoting without evaluating expansions."""
    if piece.startswith("'"):
        return piece[1:-1]
    if piece.startswith('"'):
        return re.sub(r'\\(["\\$`])', r"\1", piece[1:-1])
    if piece.startswith("\\"):
        return piece[1:]
    return piece


# Single quotes preserve all bytes. Double quotes must not expand variables
# or commands. Escaped operators are literal, but line continuations are not.
# Embedded tildes (for example HEAD~1) are literal. Leading tildes and
# assignment-value boundaries remain excluded because shells expand them.
# An unquoted hash is literal only inside an existing word.
_PIECE = r"""(?:[^\s'"\\<>|;&()$`*?\[\]{}~#]|(?<=[^\s=:])~|(?<=[^\s<>])#|'[^']*'|"(?:[^"\\$`]|\\[^\r\n])*"|\\[^\r\n])"""
_WORDS = rf"[ \t]*{_PIECE}+(?:[ \t]+{_PIECE}+)*[ \t]*"


def literal_command_words(command: str) -> list[str]:
    """Accept and decode literal shell pieces without evaluating the command."""
    if re.fullmatch(_WORDS, command) is None:
        msg = "capture must be a literal command without shell operators or expansions"
        raise ValueError(msg)
    return ["".join(_literal_piece(part.group()) for part in re.finditer(_PIECE, word.group())) for word in re.finditer(rf"{_PIECE}+", command)]


def literal_stdout(command: str) -> tuple[list[str], str | None]:
    """Separate one terminal stdout redirect before removing shell quoting."""
    match = re.fullmatch(rf"({_WORDS})>[ \t]*({_PIECE}+)[ \t]*", command)
    if match is None:
        return literal_command_words(command), None
    prefix, operand = match.groups()
    # Only an unquoted numeric word adjacent to the operator is a descriptor.
    last = list(re.finditer(rf"{_PIECE}+", prefix))[-1]
    if last.end() == len(prefix) and re.fullmatch("[0-9]+", last.group()):
        if last.group() != "1":
            msg = "expected a stdout redirect"
            raise ValueError(msg)
        prefix = prefix[: last.start()]
    (path,) = literal_command_words(operand)
    if not path:
        msg = "expected a nonempty stdout redirect path"
        raise ValueError(msg)
    return literal_command_words(prefix), path


def _capture_words(dispatch: dict[str, Any]) -> list[str] | None:
    """Rebind only the frozen capture interface; reject ambiguous shell outputs."""
    prefix = runtime_command(Path(__file__).with_name("capture_scope.py"))
    words = literal_command_words(dispatch["state_verification_command"])
    if words[: len(prefix)] != prefix:
        if any(word == "--output" or word.startswith("--output=") for word in words):
            msg = (
                "custom capture command must emit full capture JSON on stdout without --output or shell operators; "
                "correct state_verification_command before materialization"
            )
            raise ValueError(msg)
        return None
    result = list(prefix)
    arguments = iter(words[len(prefix) :])
    for word in arguments:
        if word == "--output":
            if next(arguments, None) is None:
                msg = "capture --output requires a path; correct state_verification_command before materialization"
                raise ValueError(msg)
        elif not word.startswith("--output="):
            result.append(word)
    return result


def audit_observations(dispatch: dict[str, Any], contract: Path) -> dict[str, Any]:
    """Give framework captures immutable destinations without shell redirection."""
    words = _capture_words(dispatch)
    if words is None:
        return {}
    observations = {}
    for phase in ("before", "after"):
        path = contract.parent / f"{dispatch['node_id']}.{phase}.capture.json"
        observations[phase] = {
            "capture_path": str(path),
            "receipt_path": str(path.with_suffix(".receipt.json")),
            "capture_command": shlex.join([*words, "--output", str(path)]),
        }
    return observations


def source_observations(dispatch: dict[str, Any], contract: Path) -> dict[str, Any]:
    """Bind both observations to files, including captures emitted on standard output."""
    observations = audit_observations(dispatch, contract)
    if observations:
        return observations
    for phase in ("before", "after"):
        capture = contract.parent / f"{dispatch['node_id']}.{phase}.capture.json"
        observations[phase] = {"capture_path": str(capture), "capture_command": dispatch["state_verification_command"] + " > " + shlex.quote(str(capture))}
    return observations


def validation_observations(dispatch: dict[str, Any], contract: Path) -> dict[str, Any]:
    """Allocate fresh captures and workspace snapshots in this dispatch generation."""
    result = source_observations(dispatch, contract)
    for phase, observation in result.items():
        if phase == "after" and "receipt_path" in observation:
            observation["capture_command"] += " --retry-index-race"
        workspace = contract.parent / f"{dispatch['node_id']}.{phase}.workspace.json"
        observation.update(
            {
                "workspace_path": str(workspace),
                "workspace_command": runtime_command(
                    Path(__file__).with_name("review_graph_runtime.py"),
                    "snapshot-workspace",
                    "--input",
                    str(contract),
                    "--current-capture",
                    observation["capture_path"],
                    "--output",
                    str(workspace),
                ),
            }
        )
    return result
