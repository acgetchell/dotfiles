"""Freeze executable review resources and recover a run without editing evidence."""

import argparse
import errno
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from review_graph_environment import ORIGIN_FILE, capture_python_origin, check_retained_origin, verify_helper_environment
from review_graph_execution import CONTEXT_FILE, capture_execution_context, command_prefix, interpreter_identity, verify_execution_context
from review_graph_files import require_coordinator_host
from review_graph_results import parse_json_object, read_json_object

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

_MANIFEST = "runtime-manifest.json"
BINDING_FILE = "user-instruction.json"
_REFERENCE = "runtime-reference.json"
_SCRIPT_ROOT = Path(__file__).resolve().parent
_VERIFIED: set[Path] = set()


def _object(raw: object, fields: set[str], label: str) -> dict[str, object]:
    """Require exactly the named fields and return a shallow copy of the session object."""
    if not isinstance(raw, dict) or set(raw) != fields:
        msg = f"{label} requires exactly {sorted(fields)}"
        raise ValueError(msg)
    return {key: value for key, value in raw.items() if isinstance(key, str)}


def _text(raw: object, label: str) -> str:
    """Require a nonempty session field and preserve its text exactly."""
    if not isinstance(raw, str) or not raw:
        msg = f"{label} must be a nonempty string"
        raise ValueError(msg)
    return raw


def _digest_value(raw: object) -> str:
    """Require an algorithm-prefixed SHA-256 digest with 64 lowercase hexadecimal digits."""
    value = _text(raw, "runtime digest")
    if re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None:
        msg = "runtime digest must be a SHA-256 identity"
        raise ValueError(msg)
    return value


def _require_inventory(raw: object) -> None:
    """Require an immutable tuple of resource path and digest string pairs."""
    if not isinstance(raw, tuple) or any(not isinstance(pair, tuple) or len(pair) != 2 or any(not isinstance(value, str) for value in pair) for pair in raw):
        msg = "runtime resource inventory must be immutable path/digest pairs"
        raise TypeError(msg)


@dataclass(frozen=True, slots=True)
class RuntimeReference:
    """A parsed absolute manifest path and immutable byte identity."""

    path: Path
    digest: str

    def __post_init__(self) -> None:
        """Reject unsafe paths before reading any referenced resource."""
        if not self.path.is_absolute() or self.path.resolve() != self.path:
            msg = "runtime manifest must be absolute and must not traverse symlinks"
            raise ValueError(msg)
        _digest_value(self.digest)

    @classmethod
    def parse(cls, raw: object) -> RuntimeReference:
        """Parse the saved reference without coercing transport values."""
        data = _object(raw, {"path", "digest"}, "runtime reference")
        return cls(Path(_text(data["path"], "runtime path")), _digest_value(data["digest"]))

    def as_raw(self) -> dict[str, str]:
        """Serialize only an already valid reference."""
        return {"path": str(self.path), "digest": self.digest}


@dataclass(frozen=True, slots=True)
class InterpreterIdentity:
    """The pinned executable and interpreter version."""

    path: str
    digest: str
    version: str

    def __post_init__(self) -> None:
        """Reject incomplete interpreter identities."""
        _text(self.path, "interpreter path")
        _digest_value(self.digest)
        _text(self.version, "interpreter version")

    @classmethod
    def parse(cls, raw: object) -> InterpreterIdentity:
        """Parse the finite persisted interpreter shape."""
        data = _object(raw, {"path", "digest", "version"}, "runtime interpreter")
        return cls(_text(data["path"], "interpreter path"), _digest_value(data["digest"]), _text(data["version"], "interpreter version"))


@dataclass(frozen=True, slots=True)
class RuntimeManifest:
    """Validated immutable inventory of the frozen run's resources."""

    interpreter: InterpreterIdentity
    files: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        """Reject invalid identities and traversal before resource reads/writes."""
        if not isinstance(self.interpreter, InterpreterIdentity):
            msg = "runtime manifest requires a parsed interpreter identity"
            raise TypeError(msg)
        _require_inventory(self.files)
        if not self.files or len({path for path, _digest in self.files}) != len(self.files):
            msg = "runtime manifest requires a nonempty unique inventory"
            raise ValueError(msg)
        for relative, digest in self.files:
            path = Path(relative)
            if (
                "\0" in relative
                or path.is_absolute()
                or path.as_posix() != relative
                or not path.parts
                or ".." in path.parts
                or relative in {_MANIFEST, _REFERENCE}
            ):
                msg = f"runtime manifest resource must be a canonical relative path: {relative}"
                raise ValueError(msg)
            _digest_value(digest)

    @classmethod
    def parse(cls, raw: object) -> RuntimeManifest:
        """Parse all manifest fields before using any resource name."""
        data = _object(raw, {"format", "interpreter", "files"}, "runtime manifest")
        if data["format"] != "review-graph-runtime-v1":
            msg = "unsupported frozen runtime manifest format"
            raise ValueError(msg)
        files = data["files"]
        if not isinstance(files, dict):
            msg = "runtime manifest files must be an object"
            raise TypeError(msg)
        return cls(
            InterpreterIdentity.parse(data["interpreter"]),
            tuple(sorted((_text(path, "resource path"), _digest_value(digest)) for path, digest in files.items())),
        )

    def as_raw(self) -> dict[str, object]:
        """Serialize only an already parsed inventory."""
        return {"format": "review-graph-runtime-v1", "interpreter": asdict(self.interpreter), "files": dict(self.files)}


def _digest(content: bytes) -> str:
    """Compute the algorithm-prefixed SHA-256 identity of the supplied bytes."""
    return "sha256:" + hashlib.sha256(content).hexdigest()


def _resource_paths(root: Path) -> Iterator[Path]:
    """Enumerate the exact resource inventory without reading file contents."""
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if any(part in {"__pycache__", ".pytest_cache", ".git"} for part in relative.parts) or path.name.startswith("test_") or path.suffix == ".pyc":
            continue
        if path.is_symlink():
            msg = f"runtime resources must not traverse symlinks: {path}"
            raise ValueError(msg)
        if path.is_file():
            yield path


def _files(root: Path) -> dict[str, bytes]:
    """Read the runtime resources into a map keyed by POSIX paths relative to the snapshot root."""
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in _resource_paths(root)}


def _read_reference(path: Path) -> RuntimeReference:
    """Read the saved JSON reference and parse it before using the snapshot path."""
    return RuntimeReference.parse(read_json_object(path))


def verify_snapshot(reference: object) -> RuntimeManifest:
    """Verify the retained manifest, every resource, and the pinned interpreter."""
    parsed = reference if isinstance(reference, RuntimeReference) else RuntimeReference.parse(reference)
    path = parsed.path
    content = path.read_bytes()
    if _digest(content) != parsed.digest:
        msg = "frozen runtime manifest digest changed"
        raise ValueError(msg)
    manifest = RuntimeManifest.parse(parse_json_object(content))
    if manifest.interpreter != InterpreterIdentity.parse(interpreter_identity()):
        msg = "frozen runtime requires its original Python interpreter and version"
        raise ValueError(msg)
    root = path.parent
    for relative, identity in manifest.files:
        target = root / relative
        if not target.is_relative_to(root) or ".." in Path(relative).parts or target.resolve() != target or _digest(target.read_bytes()) != identity:
            msg = f"frozen runtime resource changed: {relative}"
            raise ValueError(msg)
    actual = {path.relative_to(root).as_posix() for path in _resource_paths(root)} - {_MANIFEST, _REFERENCE}
    if actual != {relative for relative, _identity in manifest.files}:
        msg = "frozen runtime resource inventory changed"
        raise ValueError(msg)
    if (root / CONTEXT_FILE).is_file():
        verify_execution_context(read_json_object(root / CONTEXT_FILE))
    if (root / ORIGIN_FILE).is_file():
        verify_helper_environment(read_json_object(root / ORIGIN_FILE))
    return manifest


def _check_retained_context(destination: Path, execution_context: dict[str, object] | None) -> None:
    """Reject a retry whose supplied execution context differs from the retained runner configuration."""
    retained = destination / CONTEXT_FILE
    if execution_context is not None and (not retained.is_file() or read_json_object(retained) != execution_context):
        msg = "frozen runtime Python runner cannot change on retry"
        raise ValueError(msg)


def freeze_runtime(  # noqa: PLR0913 - optional operator bindings are independent bootstrap inputs.
    skill_root: Path,
    destination: Path,
    *,
    repository: Path,
    execution_context: dict[str, object] | None = None,
    helper_version: str | None = None,
    user_instruction: Path | None = None,
) -> dict[str, str]:
    """Atomically retain skills, routing, schemas, scripts and Python support code."""
    root, destination, repository = skill_root.resolve(), destination.absolute(), repository.resolve()
    if destination.resolve() != destination or destination.is_relative_to(repository) or repository.is_relative_to(destination):
        msg = "frozen runtime must be outside the reviewed repository without symlink traversal"
        raise ValueError(msg)
    reference_path = destination / _REFERENCE
    if reference_path.exists():
        reference = _read_reference(reference_path)
        verify_snapshot(reference)
        _check_retained_context(destination, execution_context)
        _check_retained_instruction(destination, user_instruction)
        check_retained_origin(destination, helper_version)
        return reference.as_raw()
    if helper_version is not None and execution_context is not None:
        msg = "isolated helper mode retains its interpreter directly; omit --python-runner"
        raise ValueError(msg)
    origin = capture_python_origin(repository, helper_version)
    dependency = Path(origin["package"]).parent
    skills, support = _files(root), _files(dependency)
    content = {"skills/" + path: data for path, data in skills.items()}
    content.update({"skills/review-graph/scripts/research_repo_tools/" + path: data for path, data in support.items()})
    content[ORIGIN_FILE] = (json.dumps(origin, sort_keys=True, indent=2) + "\n").encode()
    if user_instruction is not None:
        from review_graph_user_instruction import capture_user_instruction  # noqa: PLC0415 - keep recovery usable with historical helper environments.

        content[BINDING_FILE] = json.dumps(capture_user_instruction(user_instruction), sort_keys=True).encode()
    if execution_context is not None:
        content[CONTEXT_FILE] = (json.dumps(execution_context, sort_keys=True, indent=2) + "\n").encode()
    # A concurrent edit during acquisition must not produce a mixed snapshot.
    if skills != _files(root) or support != _files(dependency) or origin != capture_python_origin(repository, helper_version):
        msg = "runtime resources changed during capture; retry startup"
        raise ValueError(msg)
    manifest = RuntimeManifest(InterpreterIdentity.parse(interpreter_identity()), tuple(sorted((path, _digest(data)) for path, data in content.items())))
    manifest_bytes = (json.dumps(manifest.as_raw(), sort_keys=True, indent=2) + "\n").encode()
    reference = RuntimeReference(destination / _MANIFEST, _digest(manifest_bytes))
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".review-runtime-", dir=destination.parent) as staging:
        staged = Path(staging) / "snapshot"
        for relative, data in {**content, _MANIFEST: manifest_bytes, _REFERENCE: (json.dumps(reference.as_raw(), sort_keys=True) + "\n").encode()}.items():
            path = staged / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o444)
        try:
            staged.rename(destination)
        except OSError as error:
            if not isinstance(error, FileExistsError) and error.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                raise
            saved = _read_reference(reference_path)
            verify_snapshot(saved)
            _check_retained_context(destination, execution_context)
            _check_retained_instruction(destination, user_instruction)
            check_retained_origin(destination, helper_version)
            return saved.as_raw()
    verify_snapshot(reference)
    return reference.as_raw()


def verify_current_snapshot() -> dict[str, str] | None:
    """Check frozen CLI resources before parsing schemas or signed plans."""
    root = _SCRIPT_ROOT.parents[2]
    path = root / _REFERENCE
    if not path.is_file():
        if any((root / name).exists(follow_symlinks=False) for name in (_MANIFEST, ORIGIN_FILE, _REFERENCE, CONTEXT_FILE)):
            msg = "incomplete frozen runtime: missing or invalid runtime-reference.json"
            raise ValueError(msg)
        return None
    reference = _read_reference(path)
    if root not in _VERIFIED:
        verify_snapshot(reference)
        _VERIFIED.add(root)
    context_path = root / CONTEXT_FILE
    if context_path.is_file() and Path.cwd().resolve() != Path(read_json_object(context_path)["working_directory"]):
        msg = "run frozen helpers from the retained Python runner working_directory"
        raise ValueError(msg)
    sys.dont_write_bytecode = True
    return reference.as_raw()


def current_execution_context() -> dict[str, Any] | None:
    """Read the invocation policy from this runtime's verified resource inventory."""
    path = _SCRIPT_ROOT.parents[2] / CONTEXT_FILE
    if not path.is_file():
        return None
    reference = _read_reference(path.parent / _REFERENCE)
    verify_current_snapshot()
    manifest_bytes = reference.path.read_bytes()
    if _digest(manifest_bytes) != reference.digest:
        msg = "frozen runtime manifest digest changed"
        raise ValueError(msg)
    manifest = RuntimeManifest.parse(parse_json_object(manifest_bytes))
    content = path.read_bytes()
    if _digest(content) != dict(manifest.files)[CONTEXT_FILE]:
        msg = "frozen Python runner context changed during acquisition"
        raise ValueError(msg)
    context = parse_json_object(content)
    verify_execution_context(context)
    return context


def runtime_command(script: Path, *arguments: str) -> list[str]:
    """Use the retained repository runner for exact graph helper arguments."""
    prefix = command_prefix(current_execution_context())
    origin_path = _SCRIPT_ROOT.parents[2] / ORIGIN_FILE
    if origin_path.is_file() and read_json_object(origin_path)["helper_version"] is not None:
        prefix.extend(("-E", "-s"))
    reference_path = _SCRIPT_ROOT.parents[2] / _REFERENCE
    if script.name == "run_timed.py" and reference_path.is_file():
        return [*prefix, str(Path(__file__).resolve()), "--reference", str(reference_path), "--script", "run_timed.py", "--", *arguments]
    return [*prefix, str(script.resolve()), *arguments]


def _check_resumed_runner(reference: RuntimeReference, runner_path: Path | None) -> None:
    """Compare an explicitly proposed runner with the context retained by the frozen runtime."""
    if runner_path is None:
        return
    retained = read_json_object(reference.path.parent / CONTEXT_FILE)
    proposed = capture_execution_context(read_json_object(runner_path), Path(retained["working_directory"]))
    if proposed != retained:
        msg = "frozen runtime Python runner cannot change on resume"
        raise ValueError(msg)


def _bootstrap_runtime(args: argparse.Namespace, skill_root: Path) -> RuntimeReference:
    """Check new-runtime API requirements while retaining an existing retry snapshot."""
    from review_graph_environment import check_helper_compatibility  # noqa: PLC0415 - check APIs before freezing/fanout, not during origin-only inspection.

    destination = args.output.resolve().with_suffix(".runtime")
    if not (destination / _REFERENCE).exists():
        check_helper_compatibility()
    capture = read_json_object(args.capture)
    repository = Path(_text(capture.get("repository_root"), "captured repository root"))
    context = capture_execution_context(read_json_object(args.python_runner), repository) if args.python_runner else None
    return RuntimeReference.parse(
        freeze_runtime(
            skill_root,
            destination,
            repository=repository,
            execution_context=context,
            helper_version=args.helper_version,
            user_instruction=args.user_instruction,
        )
    )


def _check_retained_instruction(destination: Path, proposed: Path | None) -> None:
    """Allow recovery of the original binding, rejecting changed bytes, links or selection."""
    path = destination / BINDING_FILE
    if path.is_file():
        from review_graph_user_instruction import capture_user_instruction, parse_user_instruction  # noqa: PLC0415 - optional binding uses the graph's content helpers.

        saved = parse_user_instruction(path.read_bytes())
        if capture_user_instruction(proposed or Path(saved["path"]), expected=saved) == saved:
            return
    elif proposed is None:
        return
    msg = "frozen user instruction binding cannot change on retry"
    raise ValueError(msg)


def _frozen_command(script: Path, arguments: Sequence[str]) -> list[str]:
    """Preserve the helper environment's isolation flags and keep the snapshot read-only."""
    flags = [flag for enabled, flag in ((sys.flags.ignore_environment, "-E"), (sys.flags.no_user_site, "-s")) if enabled]
    return [sys.executable, *flags, "-B", str(script), *arguments]


def bootstrap_frozen(args: argparse.Namespace, argv: Sequence[str]) -> None:
    """Re-execute startup under the retained version; identical retries recover it."""
    require_coordinator_host()
    if verify_current_snapshot() is not None:
        check_retained_origin(_SCRIPT_ROOT.parents[2], args.helper_version)
        _check_retained_instruction(_SCRIPT_ROOT.parents[2], args.user_instruction)
        return
    roots = args.skill_root or [_SCRIPT_ROOT.parents[1]]
    if len(roots) != 1:
        msg = "frozen bootstrap requires one skill root containing its routing catalog"
        raise ValueError(msg)
    _check_portable_references(args.starter_config or args.input, roots[0])
    saved = read_json_object(args.resume_from) if args.resume_from is not None else {}
    if saved.get("runtime_snapshot") is not None:
        reference = RuntimeReference.parse(saved["runtime_snapshot"])
        verify_snapshot(reference)
        check_retained_origin(reference.path.parent, args.helper_version)
        _check_resumed_runner(reference, args.python_runner)
        _check_retained_instruction(reference.path.parent, args.user_instruction)
    else:
        reference = _bootstrap_runtime(args, roots[0])
    frozen = reference.path.parent / "skills"
    catalog = args.catalog.resolve().relative_to(roots[0].resolve())
    remapped = []
    arguments = iter(argv)
    for argument in arguments:
        if argument in {"--skill-root", "--catalog"}:
            if next(arguments, None) is None:
                msg = f"missing value for {argument}"
                raise ValueError(msg)
        elif not argument.startswith(("--skill-root=", "--catalog=")):
            remapped.append(argument)
    catalog_path = saved["materialization_input"]["routing_catalog_path"] if saved.get("runtime_snapshot") is not None else str(frozen / catalog)
    remapped.extend(("--skill-root", str(frozen), "--catalog", catalog_path))
    script = frozen / "review-graph/scripts/review_graph_bootstrap.py"
    os.execv(sys.executable, _frozen_command(script, remapped))  # noqa: S606 - pinned interpreter and verified snapshot script.


def _check_absolute_reference(raw: str, skill_root: Path) -> None:
    """Reject static paths that cannot be relocated when the skill tree is frozen."""
    root = skill_root.resolve()
    path = Path(raw)
    resolved = path.resolve()
    if not resolved.is_relative_to(root) or not resolved.is_file():
        msg = f"static reference is missing or outside the approved skill root: {raw}"
        raise ValueError(msg)
    # Resolve the configured root alias, but reject links within it.
    relative = path.relative_to(skill_root.absolute()) if path.is_relative_to(skill_root.absolute()) else path.relative_to(root)
    if root / relative != resolved:
        msg = f"static reference traverses a symlink: {raw}"
        raise ValueError(msg)
    msg = f"absolute static reference cannot survive runtime freezing: {raw}; use $SKILLS_ROOT/{relative.as_posix()} or {relative.as_posix()}"
    raise ValueError(msg)


def _check_portable_references(input_path: Path, skill_root: Path) -> None:
    """Reject unsupported absolute static references before creating a freeze."""

    def inspect(value: object) -> None:
        """Find absolute static-reference paths in nested planning objects and check their portability."""
        if isinstance(value, list):
            for item in value:
                inspect(item)
        elif isinstance(value, dict):
            for key, item in value.items():
                if key in {"static_references", "required_static_references"} and isinstance(item, list):
                    for raw in item:
                        if isinstance(raw, str) and Path(raw).is_absolute():
                            _check_absolute_reference(raw, skill_root)
                inspect(item)

    inspect(read_json_object(input_path))


def _launch(argv: Sequence[str] | None, *, replace_process: bool) -> int:
    """Verify a retained target and enter it with a fresh Python module cache."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True, help="retained runtime-reference.json")
    parser.add_argument(
        "--script", choices=("review_graph_bootstrap.py", "review_graph_runtime.py", "review_graph_plan.py", "capture_scope.py", "run_timed.py"), required=True
    )
    parser.add_argument("args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    try:
        reference = _read_reference(args.reference)
        verify_snapshot(reference)
        context_path = reference.path.parent / CONTEXT_FILE
        if context_path.is_file() and Path.cwd().resolve() != Path(read_json_object(context_path)["working_directory"]):
            msg = "run frozen helpers from the retained Python runner working_directory"
            raise ValueError(msg)
        scripts = reference.path.parent / "skills/review-graph/scripts"
        arguments = args.args[1:] if args.args[:1] == ["--"] else args.args
        script = scripts.parents[1] / "review-validator/scripts/run_timed.py" if args.script == "run_timed.py" else scripts / args.script
        command = _frozen_command(script, arguments)
        if replace_process:
            os.execv(sys.executable, command)  # noqa: S606 - keep the verified CLI target in the same process for signal delivery.
        return subprocess.run(command, check=False).returncode  # noqa: S603 - verified snapshot and pinned interpreter.
    except (OSError, ValueError, TypeError) as error:
        print(json.dumps({"status": "blocked", "error": str(error)}), file=sys.stderr)
        return 2


def main(argv: Sequence[str] | None = None) -> int:
    """Run the verified script in a child interpreter and return its exit status."""
    return _launch(argv, replace_process=False)


if __name__ == "__main__":
    raise SystemExit(_launch(None, replace_process=os.name == "posix"))
