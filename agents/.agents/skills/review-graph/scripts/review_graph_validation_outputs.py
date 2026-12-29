"""Separate external log destinations from an audit's validation obligation."""

import re
import shlex
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

from review_graph_handoffs import literal_command_words


def private_output_blockers(grants: dict[str, str]) -> list[str]:
    """Apply the launcher's read-only filesystem policy to the exact planned grants."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "review-validator" / "scripts"))
    try:
        from confine_writes import OutputKind, require_private_output  # noqa: PLC0415
    finally:
        sys.path.pop(0)
    blockers = []
    for path, kind in grants.items():
        try:
            require_private_output(Path(path), OutputKind(kind))
        except OSError as error:
            location = error.filename or path
            guidance = "Plan a fresh private output path before dispatch."
            if kind == OutputKind.DIRECTORY:
                guidance = (
                    "For a new gate, plan a fresh private directory. For a verification follow-up, preserve the prior evidence. "
                    "Keep the original directory at the same approved path. Only for a verified private, idle, disposable run-owned directory, "
                    "move its contents (including hidden entries) without following links to a fresh private archive on the same filesystem "
                    "outside the grants and managed store. Never move or clear user or shared caches. Rerun preflight."
                )
            blockers.append(f"Cannot use validator output {path}: {error.strerror} at {location}. {guidance}")
    return blockers


def output_path(root: Path, path: str, *, effect: bool, requires_isolation: bool, isolation_root: str | None) -> Path:
    """Resolve a declaration against its own workspace without following the final link."""
    target = (Path(isolation_root) if effect and requires_isolation and isolation_root is not None else root) / path
    if not target.is_absolute() or ".." in target.parts or "\0" in path:
        msg = f"validator write path must be absolute without parent traversal: {target}"
        raise ValueError(msg)
    return target


def declared_outputs(
    root: Path, artifacts: Iterable[tuple[str, str]], effects: Iterable[str], *, requires_isolation: bool, isolation_root: str | None
) -> dict[Path, str]:
    """Anchor artifacts at the checkout and effects at the validator's workspace."""
    effects = tuple(effects)
    artifacts = tuple(artifacts)
    logs = {root / path for path, kind in artifacts if kind == "log"}
    grants = {output_path(root, path, effect=True, requires_isolation=requires_isolation, isolation_root=isolation_root): "existing" for path in effects}
    for path, kind in artifacts:
        target = output_path(root, path, effect=False, requires_isolation=requires_isolation, isolation_root=isolation_root)
        if path in effects and target not in grants:
            msg = f"ambiguous isolated artifact and effect: {path}"
            raise ValueError(msg)
        if kind == "log":
            # A linked log grants its captured target, never a new destination.
            resolved = target.resolve()
            if isolation_root is not None and resolved.is_relative_to(Path(isolation_root).resolve()):
                if target.is_symlink() and resolved not in logs:
                    msg = f"validator write paths lack a bound log target for {target}"
                    raise ValueError(msg)
                target = resolved
            shape = "log"
        else:
            shape = "directory" if kind in {"cache", "build", "coverage"} else "file" if kind in {"report", "test-result", "coverage-product"} else "existing"
        if grants.get(target, "existing") not in {"existing", shape}:
            msg = f"conflicting output kinds for {target}"
            raise ValueError(msg)
        grants[target] = shape
    # An untyped effect designates the exact output file unless an existing
    # directory or an explicit directory artifact authorizes a tree.
    return {path: ("directory" if path.is_dir() else "file") if kind == "existing" else kind for path, kind in grants.items()}


def dispatch_write_paths(dispatch: dict[str, Any]) -> dict[str, str]:
    """Compute the exact output grants for a dispatch before launch."""
    unit = dispatch["validation_unit"]
    grants = declared_outputs(
        Path(dispatch.get("repository_root", ".")),
        ((item["path"], item["kind"]) for item in unit.get("allowed_artifacts", ())),
        unit.get("expected_workspace_effects", ()),
        requires_isolation=unit.get("requires_isolation", False),
        isolation_root=unit.get("isolation_root"),
    )
    return {str(path): kind for path, kind in grants.items()}


def command_write_paths(dispatch: dict[str, Any], *, fresh: bool) -> dict[str, str]:
    """Check live roots before launch. Replay the sealed grants after outputs change."""
    reserved: dict[str, str] = dict(dispatch["timing_prerequisite"].get("write_paths", {}))
    if not fresh:
        return reserved
    resolved = dispatch_write_paths(dispatch)
    if resolved != reserved:
        msg = "validator write paths differ from the reserved dispatch outputs"
        raise ValueError(msg)
    return resolved


def obligation_identity(identity: dict[str, Any], repository: str) -> dict[str, Any]:
    """Ignore scheduling for all obligations and normalize only declared terminal log redirects."""
    comparable = {**identity, "execution_strategy": "<scheduling>", "independence_basis": "<scheduling>", "dependency_policy": "<scheduling>"}
    if identity.get("doi_plan") is not None:
        return comparable
    commands = list(identity["commands"])
    artifacts = list(identity["allowed_artifacts"])
    prefixes = commands.copy()
    redirects = []
    for index, artifact in enumerate(identity["allowed_artifacts"]):
        path = artifact["path"]
        external = Path(path).is_absolute() and Path(path).resolve() == Path(path) and not Path(path).is_relative_to(Path(repository))
        suffix = re.compile(r" (?P<redirect>1?>) " + re.escape(shlex.quote(path)) + r"(?P<stderr> 2>&1)?\Z")
        matches = [(position, match) for position, command in enumerate(commands) if (match := suffix.search(command))]
        if artifact["kind"] == "log" and artifact["repository_status"] == "outside-repository" and external and len(matches) == 1:
            position, match = matches[0]
            prefixes[position] = commands[position][: match.start()]
            redirects.append((index, position, match))
    try:
        arguments = [word for prefix in prefixes for word in literal_command_words(prefix)]
    except ValueError:
        arguments = []
    # A compound command or an inline script can compute/read a destination
    # without spelling its absolute path. Keep its exact execution identity.
    if arguments and all(re.fullmatch(r"[\w./:@%+=,\\-]+", word) for word in arguments):
        for index, position, match in redirects:
            basename = Path(artifacts[index]["path"]).name.casefold()
            if any(basename in word.casefold() for word in arguments):
                continue
            placeholder = f"<external-log-{index}>"
            commands[position] = f"{prefixes[position]} {match['redirect']} {placeholder}{match['stderr'] or ''}"
            artifacts[index] = {**artifacts[index], "path": placeholder}
    return {**comparable, "commands": commands, "allowed_artifacts": artifacts}
