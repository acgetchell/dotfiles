"""Build capture and workspace commands for audit, fix, and validation nodes."""

import re
import shlex
from pathlib import Path
from typing import TYPE_CHECKING, Any

from review_graph_selection import CaptureSelection
from review_graph_session import runtime_command

if TYPE_CHECKING:
    from collections.abc import Mapping


SCOPE_MODES = {"baseline": "baseline", "branch": "branch", "staged": "staged-only", "worktree": "changed-file-only"}


def capture_request(capture: Mapping[str, Any], selection: CaptureSelection | None = None) -> dict[str, Any]:
    """Transport just the selection inputs. The receiving runtime owns its executable and destination."""
    mode = capture.get("capture_mode")
    if mode is None:
        scope = capture.get("scope_mode")
        mode = "baseline" if scope == "release-readiness" else next((key for key, value in SCOPE_MODES.items() if scope == value), None)
    request: dict[str, Any] = {"capture_mode": mode, "base_ref": capture.get("base_ref")}
    if "repository_state_format" in capture:
        request["repository_state_format"] = capture["repository_state_format"]
    if selection is None:
        request["requested_paths"] = capture.get("requested_paths", [])
    else:
        request["selection"] = {"capture": str(selection.capture), "digest": selection.digest}
    return request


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


def literal_command_tokens(command: str) -> list[tuple[str, int, int]]:
    """Keep each decoded literal and its exact span in the original shell command."""
    if re.fullmatch(_WORDS, command) is None:
        msg = "capture must be a literal command without shell operators or expansions"
        raise ValueError(msg)
    return [
        ("".join(_literal_piece(part.group()) for part in re.finditer(_PIECE, word.group())), word.start(), word.end())
        for word in re.finditer(rf"{_PIECE}+", command)
    ]


def literal_command_words(command: str) -> list[str]:
    """Accept and decode literal shell pieces without evaluating the command."""
    return [word for word, _, _ in literal_command_tokens(command)]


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


def capture_arguments(request: dict[str, Any], repository: str | None) -> list[str]:
    """Build the native argument vector solely from structured capture inputs."""
    command = runtime_command(Path(__file__).resolve().with_name("capture_scope.py"), "--mode", request["capture_mode"])
    if repository is not None:
        command.extend(("--repo", repository))
    if base := request.get("base_ref"):
        command.extend(("--base", base))
    if selection := request.get("selection"):
        command.extend(CaptureSelection(Path(selection["capture"]), selection["digest"]).arguments())
    else:
        for path in request.get("requested_paths", ()):
            command.extend(("--path", f"./{path}" if path.startswith("-") else path))
    return command


def source_observations(dispatch: dict[str, Any], contract: Path) -> dict[str, Any]:
    """Issue a native capture with exclusive, receipt-bound output for each phase."""
    request = dispatch.get("capture_request")
    if not isinstance(request, dict) or request.get("capture_mode") not in SCOPE_MODES:
        msg = "capture_request is required instead of a literal command"
        raise ValueError(msg)
    args = capture_arguments(request, dispatch["repository_root"])
    observations = {}
    for phase in ("before", "after"):
        path = contract.parent / f"{dispatch['node_id']}.{phase}.capture.json"
        observations[phase] = {
            "capture_path": str(path),
            "receipt_path": str(path.with_suffix(".receipt.json")),
            "capture_command": [*args, "--output", str(path)],
        }
    return observations


def validation_observations(dispatch: dict[str, Any], contract: Path) -> dict[str, Any]:
    """Allocate fresh captures and workspace snapshots in this dispatch generation."""
    result = source_observations(dispatch, contract)
    for phase, observation in result.items():
        if phase == "after":
            observation["capture_command"].append("--retry-index-race")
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
