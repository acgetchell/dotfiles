"""Bind explicit shell launches and fresh timing receipts before validator dispatch."""

__lazy_modules__ = ("review_graph_citations",)

import json
import os
from decimal import Decimal, DecimalException, Inexact, localcontext
from pathlib import Path
from typing import Any

from review_graph_citations import DoiPlan
from review_graph_files import open_regular_file
from review_graph_integrity import canonical_json, digest_bytes, digest_json, parse_sha256_digest
from review_graph_results import parse_json_object
from review_graph_schema import valid_elapsed_duration
from review_graph_session import runtime_command
from review_graph_validation_outputs import command_write_paths


def timing_prerequisite(contract_path: Path, node_id: str, *, doi: bool = False) -> dict[str, Any]:
    """Describe the operator's remaining shell-policy choice without choosing one."""
    manifest = contract_path.parent / f"{node_id}.timing.json"
    prepare = runtime_command(Path(__file__).with_name("review_graph_runtime.py"), "prepare-validation-timing", "--input", str(contract_path))
    if doi:
        return {
            "manifest_path": str(manifest),
            "prepare_command": prepare,
            "instruction": "Use the bound Python DOI plan. The receipt key is its operation ID. No shell policy is needed.",
        }
    return {
        "manifest_path": str(manifest),
        "prepare_command": [*prepare, "--shell-policy", str(contract_path.parent / f"{node_id}.shell-policy.json")],
        "policy_shape": {"shell_argv": ["<absolute-execution-tool-shell>", "<exact-invocation-flags>"]},
        "instruction": (
            "Choose the execution tool's exact shell/argv policy, including login/profile flags. "
            "Preparation approves fresh timing artifact paths; execution permissions still apply."
        ),
    }


def _attempt_paths(manifest: Path, node: str, index: int) -> tuple[Path, Path]:
    """Allocate the launch and receipt together for one timed attempt."""
    return manifest.with_name(f"{node}.timing-{index}.launch.json"), manifest.with_name(f"{node}.timing-{index}.receipt.jsonl")


def timing_evidence_paths(manifest: Path, node: str, attempts: int) -> set[Path]:
    """Enumerate every file produced by timing preparation or execution."""
    paths = {manifest, manifest.with_suffix(".approval.json")}
    for index in range(attempts):
        paths.update(_attempt_paths(manifest, node, index))
    return paths


def timing_requires_verification(manifest: Path, node: str, attempts: int) -> bool:
    """The manifest commits preparation. Any receipt requires verification even without it."""
    receipts = (_attempt_paths(manifest, node, index)[1] for index in range(attempts))
    for path in (manifest, *receipts):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        return True
    return False


def timing_documents(dispatch: dict[str, Any], policy: object) -> tuple[dict[Path, bytes], dict[str, Any]]:
    """Construct immutable launches without executing or splitting any command."""
    path = dispatch.get("timing_prerequisite", {}).get("manifest_path")
    if path and Path(path).with_suffix(".superseded.json").exists(follow_symlinks=False):
        msg = "validation plan superseded; use the build directory continuation"
        raise ValueError(msg)
    return _timing_documents(dispatch, policy, fresh=True)


def timing_shell(policy: object, *, fresh: bool) -> list[str]:
    """Check the shell policy shape even when loading a historical execution."""
    if not isinstance(policy, dict) or set(policy) != {"shell_argv"}:
        msg = "timing policy requires only shell_argv, explicitly chosen by the operator"
        raise ValueError(msg)
    shell = policy["shell_argv"]
    if not isinstance(shell, list) or not shell or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in shell):
        msg = "shell_argv requires nonempty literal strings"
        raise ValueError(msg)
    executable = Path(shell[0])
    if not executable.is_absolute() or (fresh and (not executable.is_file() or not os.access(executable, os.X_OK))):
        msg = "shell_argv must start with the absolute path of an executable shell"
        raise ValueError(msg)
    # The operator selects a trusted shell. Restrict its invocation so the
    # appended command cannot become a script argument or syntax-only input.
    if tuple(shell[1:]) not in {
        ("-c",),
        ("-lc",),
        ("-l", "-c"),
        ("--login", "-c"),
        ("-ec",),
        ("-e", "-c"),
        ("-e", "-o", "pipefail", "-c"),
        ("-eo", "pipefail", "-c"),
        ("--noprofile", "--norc", "-c"),
        ("-fc",),
    }:
        msg = "shell_argv requires an approved command mode ending in -c, such as -c or -lc"
        raise ValueError(msg)
    return list(shell)


def timing_invocation(script: Path, launch: Path, digest: str, receipt: Path) -> list[str]:
    """Bind the timing helper to the coordinator's exact launch bytes."""
    return runtime_command(script, "--input", str(launch), "--launch-digest", digest, "--receipt", str(receipt))


def _timing_documents(dispatch: dict[str, Any], policy: object, *, fresh: bool) -> tuple[dict[Path, bytes], dict[str, Any]]:
    """Derive identical paths and bytes for initial preparation and completed attempt verification."""
    if dispatch.get("mode") != "validation":
        msg = "timing preparation requires a validator dispatch"
        raise ValueError(msg)
    manifest_path = Path(dispatch["timing_prerequisite"]["manifest_path"])
    unit = dispatch["validation_unit"]
    if (doi_plan := unit.get("doi_plan")) is not None:
        if policy is not None or unit["commands"] or unit.get("canonical_recipe") is not None:
            msg = "DOI execution cannot include commands or a shell policy"
            raise ValueError(msg)
        plan = DoiPlan.from_document(doi_plan)
        operations = [(plan.operation_id, {"doi_plan": plan.to_document()})]
    else:
        shell = timing_shell(policy, fresh=fresh)
        grants = command_write_paths(dispatch, fresh=fresh)
        operations = [(command, {"argv": [*shell, command], "write_paths": grants}) for command in unit["commands"]]
    writes: dict[Path, bytes] = {}
    launches = []
    for (command, spec), directory in zip(operations, unit["working_directories"], strict=True):
        if not Path(directory).is_absolute() or (fresh and not Path(directory).is_dir()):
            msg = "timing launch requires an existing absolute dispatched working directory"
            raise ValueError(msg)
        index = len(launches)
        launch_path, receipt_path = _attempt_paths(manifest_path, dispatch["node_id"], index)
        if fresh and receipt_path.exists(follow_symlinks=False):
            msg = "timing receipt already exists; recover its result without rerunning validation"
            raise ValueError(msg)
        launch = {"schema_version": 1, "working_directory": directory, **spec}
        content = (canonical_json(launch) + "\n").encode()
        writes[launch_path] = content
        launch_digest = digest_bytes(content)
        launches.append(
            {
                "command": command,
                "working_directory": directory,
                "launch": {"path": str(launch_path), "digest": launch_digest},
                "receipt_path": str(receipt_path),
                "execute_command": timing_invocation(Path(dispatch["skill_path"]).parent / "scripts/run_timed.py", launch_path, launch_digest, receipt_path),
            }
        )
    approval = {
        "schema_version": 1,
        "node_id": dispatch["node_id"],
        "source_state": dispatch["source_state"],
        "validation_identity": digest_json(unit),
        "policy": policy,
    }
    # Preparation publishes the operator's choice separately before the
    # manifest. Neither the worker launch nor its receipt can redefine it.
    writes[manifest_path.with_suffix(".approval.json")] = (canonical_json(approval) + "\n").encode()
    manifest = {**approval, "launches": launches}
    writes[manifest_path] = (canonical_json(manifest) + "\n").encode()
    return writes, manifest


def _timing_bytes(path: Path) -> bytes:
    """Read only the regular timing file at its bound location."""
    if path.resolve() != path:
        msg = f"timing evidence must not traverse symlinks: {path}"
        raise ValueError(msg)
    with open_regular_file(path, requirement="timing evidence must be a regular file") as stream:
        return stream.read()


def _seconds(value: object) -> Decimal:
    """Compare the payload's duration with the exact seconds in the receipt."""
    if not valid_elapsed_duration(value):
        msg = "invalid elapsed duration in timed validation"
        raise ValueError(msg)
    text = str(value).strip()
    try:
        with localcontext() as context:
            # Preserve every submitted digit, including the carry from multiplication by 3600.
            context.prec = len(text) + 4
            context.traps[Inexact] = True
            for suffix, factor in (("ms", "0.001"), ("s", "1"), ("m", "60"), ("h", "3600")):
                if text.endswith(suffix):
                    return Decimal(text.removesuffix(suffix).strip()) * Decimal(factor)
            return +Decimal(text)
    except DecimalException as error:
        msg = "unsupported elapsed duration in timed validation"
        raise ValueError(msg) from error


def _doi_report_digest(finished: object) -> str | None:
    """Only a completed lookup or discrepancy can carry a published report."""
    match finished:
        case {"status": "completed", "exit_code": 0 | 1} if "failure" not in finished:
            return parse_sha256_digest(finished.get("report_digest"), "DOI timing receipt report_digest")
        case {"status": "completed", "exit_code": 2, "failure": {"diagnostic": str(message), "errno": errno}} if (
            message and (errno is None or type(errno) is int) and "report_digest" not in finished
        ):
            return None
        case {"status": "interrupted" | "launch-failed"} if "report_digest" not in finished and "failure" not in finished:
            return None
        case _:
            msg = "invalid DOI timing receipt outcome"
            raise ValueError(msg)


def _verify_attempt(raw: bytes, spec: dict[str, Any], execution: dict[str, Any] | None, *, blocked: bool) -> str | None:
    """Check the complete two-event receipt, including attempts where the shell never started."""
    lines = raw.splitlines()
    if len(lines) != 2:
        msg = "incomplete or repeated timing receipt. Preserve the attempt and replan with a fresh artifact store."
        raise ValueError(msg)
    start_line, finish_line = lines
    started, finished = parse_json_object(start_line), parse_json_object(finish_line)
    # Compare the entire admitted launch. Python equality aliases true, 1 and 1.0.
    started.pop("platform", None)
    if (
        not raw.endswith(b"\n")
        or canonical_json(started) != canonical_json({"event": "attempt-started", "schema_version": 1, **spec})
        or finished.get("event") != "finished"
        or type(finished.get("elapsed_seconds")) not in {int, float}
    ):
        msg = "validation timing receipt differs from its launch"
        raise ValueError(msg)
    # The strict decoder above checks duplicates, numeric type and finiteness.
    # Read the original decimal token for comparison before float rounding.
    elapsed = _seconds(json.loads(finish_line, parse_float=str)["elapsed_seconds"])
    if execution is None:
        if (
            finished.get("status") != "launch-failed"
            or finished.get("command_started") is not False
            or "exit_code" not in finished
            or finished["exit_code"] is not None
            or not isinstance(finished.get("error_type"), str)
            or not finished["error_type"]
            or "errno" not in finished
            or (finished["errno"] is not None and type(finished["errno"]) is not int)
        ):
            msg = "a blocked launch cannot discard a recorded validation attempt"
            raise ValueError(msg)
    elif (
        (finished.get("status") != "completed" and not (blocked and execution["result"] == "blocked" and finished.get("status") == "interrupted"))
        or finished.get("command_started") is not True
        or type(finished.get("exit_code")) is not int
        or finished["exit_code"] != execution["exit_code"]
        or elapsed != _seconds(execution["elapsed"])
    ):
        msg = "validation timing receipt differs from its execution"
        raise ValueError(msg)
    return _doi_report_digest(finished) if "doi_plan" in spec else None


def verify_doi_receipt(plan: DoiPlan, execution: dict[str, Any], receipt: object) -> str | None:
    """Require the sealed in-process attempt on first acceptance and every subsequent load."""
    if not isinstance(receipt, str) or execution.get("command") != plan.operation_id:
        msg = "DOI validation requires a timing receipt for the planned operation"
        raise ValueError(msg)
    spec = {"doi_plan": plan.to_document(), "working_directory": execution["working_directory"]}
    return _verify_attempt(receipt.encode(), spec, execution, blocked=False)


def _timing_result(manifest: dict[str, Any], receipts: list[dict[str, str]], denial: dict[str, Any] | None, *, blocked_before_start: bool) -> dict[str, Any]:
    """Only a failed spawn or a matching coordinator denial can establish that no command started."""
    result = {"manifest": manifest, "receipts": receipts}
    if blocked_before_start and not receipts:
        launch = manifest["launches"][0]
        if (
            denial is None
            or denial.get("node_id") != manifest["node_id"]
            or denial.get("command_started") is not False
            or denial.get("receipt_path") != launch["receipt_path"]
            or denial.get("launch_digest") != launch["launch"]["digest"]
        ):
            msg = "missing timing receipt requires a coordinator denial bound to this exact launch"
            raise ValueError(msg)
        result["prelaunch_denial"] = denial
    elif denial is not None:
        msg = "a prelaunch denial cannot replace an observed timing receipt"
        raise ValueError(msg)
    if blocked_before_start:
        result["launch_blocked"] = True
    return result


def completed_timing(
    dispatch: dict[str, Any], executions: list[dict[str, Any]], *, blocked: bool = False, prelaunch_denial: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Reconciliation requires separate proof before authorizing launch recovery."""
    expected, receipts, command_started = verify_timing_receipts(dispatch, executions, blocked=blocked)
    return _timing_result(expected, receipts, prelaunch_denial, blocked_before_start=blocked and not command_started)


def _check_timed_report(spec: dict[str, Any], digest: str | None) -> None:
    """Bind the report file available at completion to the bytes produced by this launch."""
    if digest is not None and digest != digest_bytes(_timing_bytes(Path(spec["doi_plan"]["request"]["report"]))):
        msg = "DOI report differs from the timed execution"
        raise ValueError(msg)


def verify_timing_receipts(dispatch: dict[str, Any], executions: list[dict[str, Any]], *, blocked: bool) -> tuple[dict[str, Any], list[dict[str, str]], bool]:
    """Bind reported attempts to the original shell, argv, directory, exit and elapsed time."""
    path = Path(dispatch["timing_prerequisite"]["manifest_path"])
    approval = parse_json_object(_timing_bytes(path.with_suffix(".approval.json")))
    files, expected = _timing_documents(dispatch, approval.get("policy"), fresh=False)
    if any(_timing_bytes(target) != content for target, content in files.items()):
        msg = "validation timing launch or manifest differs from its dispatch"
        raise ValueError(msg)
    launches = expected["launches"]
    if len(executions) > len(launches) or (not blocked and len(executions) != len(launches)):
        msg = "validation timing requires every execution unless blocked at an ordered prefix"
        raise ValueError(msg)
    receipts = []
    independent = dispatch["validation_unit"].get("dependency_policy") == "continue-independent"
    stopped = False
    command_started = False
    for index, launch in enumerate(launches):
        execution = executions[index] if index < len(executions) else None
        path = Path(launch["receipt_path"])
        if execution is not None and (execution["command"], execution["working_directory"]) != (launch["command"], launch["working_directory"]):
            msg = "validation timing requires the original command and directory in dispatch order"
            raise ValueError(msg)
        # An independent command can fail after a spawn failure. The
        # aggregate result does not determine whether this row started.
        failed_spawn = execution is not None and execution["result"] == "blocked" and execution["exit_code"] is None and execution["elapsed"] is None
        if execution is None or execution["result"] == "not-run" or failed_spawn:
            if not path.exists(follow_symlinks=False):
                if failed_spawn and not blocked:
                    msg = "missing timing receipt for a blocked command in a completed validation"
                    raise ValueError(msg)
                stopped = True
                continue
            if not blocked and not failed_spawn:
                msg = "an unattempted command cannot have a timing receipt"
                raise ValueError(msg)
            # A not-run row can describe a failed spawn, never a started process.
            execution = None
        if stopped:
            msg = "timing receipts cannot continue after a gap, an earlier launch failure or an unsuccessful command"
            raise ValueError(msg)
        raw = _timing_bytes(path)
        spec = parse_json_object(files[Path(launch["launch"]["path"])])
        _check_timed_report(spec, _verify_attempt(raw, spec, execution, blocked=blocked))
        receipts.append({"path": launch["receipt_path"], "digest": digest_bytes(raw), "jsonl": raw.decode("utf-8")})
        # Only independent work can follow a failed spawn or an unsuccessful command.
        stopped = not independent and (execution is None or execution["result"] != "passed")
        command_started |= execution is not None
    return expected, receipts, command_started


def verify_saved_execution(timing: object, unit: dict[str, Any], executions: list[dict[str, Any]]) -> None:
    """Verify sealed ordinary receipts without reading a later workspace or launch directory."""
    if not isinstance(timing, dict) or timing["manifest"]["validation_identity"] != digest_json(unit):
        msg = "validation evidence requires the original timing manifest and receipts"
        raise ValueError(msg)
    manifest = timing["manifest"]
    prefix = timing_shell(manifest["policy"], fresh=False)
    receipts = iter(timing["receipts"])
    for command, directory, launch, row in zip(unit["commands"], unit["working_directories"], manifest["launches"], executions, strict=True):
        if (row["command"], row["working_directory"]) != (command, directory) or (launch["command"], launch["working_directory"]) != (command, directory):
            msg = "retained timing differs from planned execution"
            raise ValueError(msg)
        if row["result"] == "not-run":
            continue
        receipt = next(receipts, None)
        if not receipt or receipt["path"] != launch["receipt_path"]:
            msg = "missing validation receipt for planned launch"
            raise ValueError(msg)
        raw = receipt["jsonl"].encode()
        start = parse_json_object(raw.splitlines()[0])
        spec = {"schema_version": 1, "working_directory": directory, "argv": [*prefix, command], "write_paths": start["write_paths"]}
        if receipt["digest"] != digest_bytes(raw) or digest_bytes((canonical_json(spec) + "\n").encode()) != launch["launch"]["digest"]:
            msg = "retained validation receipt or launch grants changed"
            raise ValueError(msg)
        _verify_attempt(raw, spec, None if row["exit_code"] is None else row, blocked=False)
    if next(receipts, None) is not None:
        msg = "unexpected extra validation receipt"
        raise ValueError(msg)


def timing_blocker(dispatch: dict[str, Any]) -> dict[str, Any] | None:
    """Hold an unstarted validator until its exact timing transport is available."""
    prerequisite = dispatch.get("timing_prerequisite")
    if prerequisite is None:
        return {"reason": "validator dispatch lacks its timing prerequisite; rematerialize the dispatch"}
    path = Path(prerequisite["manifest_path"])
    try:
        if path.resolve() != path:
            msg = "timing manifest must not traverse symlinks"
            raise ValueError(msg)
        approval = parse_json_object(_timing_bytes(path.with_suffix(".approval.json")))
        manifest = parse_json_object(_timing_bytes(path))
        writes, expected = timing_documents(dispatch, approval["policy"])
        if manifest != expected:
            msg = "timing manifest differs from its bound validator identity"
            raise ValueError(msg)
        for target, content in writes.items():
            if _timing_bytes(target) != content:
                msg = "timing launch bytes differ from the approved manifest"
                raise ValueError(msg)
    except (OSError, ValueError, TypeError, KeyError) as error:
        return {"reason": str(error), **prerequisite}
    return None
