"""Recoverable failures after partial aggregate execution retain exact attempt history."""

import json
import shlex
import sys
from argparse import Namespace
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from capture_scope import _scope_data
from review_graph_bootstrap import bootstrap_document
from review_graph_executor import executor_permissions
from review_graph_integrity import digest_bytes, digest_json
from review_graph_plan import plan_from_document
from review_graph_runtime import (
    JournalEventRequest,
    _finalize_document_from_files,
    _graph_plan,
    _planned_validation_digest,
    _snapshot_workspace_from_files,
    _validation_reconciliation,
    _verify_probe_timeout,
    _write_json_operation_result,
    append_journal_event,
    main,
    materialize_dispatches,
    next_ready_nodes,
    preflight_validation,
    read_execution_journal,
    recover_validation_execution,
    recover_validation_launch,
    report_delivery,
)
from test_support_review_graph import ROUTING_CATALOG, SKILL_ROOT, _json_plan, _prepare_all_fixture_timing, _sparse_plan_document
from test_support_review_graph_lifecycle import _baseline_planning_inputs, _compile_repair_fixture_entry
from test_support_review_graph_recovery import DENIAL, _compile_aggregate, _recovery_fixture

TAPLO_PANIC = "thread 'main' panicked at /build/registry/system-configuration-0.5.1/src/dynamic_store.rs:154:9:\nAttempted to create a NULL object."
TAPLO_ENVIRONMENT = {"platform": "aarch64-apple-darwin", "toolchain": "Rust 1.99.1, Taplo 0.10.0", "environment": "native macOS workspace-write"}
PROBE_TIMEOUT = "command timed out after 30 seconds: /tmp/fixture tools/bin/semgrep --disable-version-check --version"
PROBE_PYTEST_FAILURE = (
    '>       assert main(["semgrep", "check-fixtures", "--rust-docs"]) == 0\n'
    "\x1b[31mE       AssertionError: assert 1 == 0\x1b[0m\n"
    "---------------- Captured stderr call ----------------\n"
    f"research-repo-tools: Semgrep scanner verification failed: {PROBE_TIMEOUT}; "
    "request research-repo-tools[semgrep], adopt its shared override, and sync the locked dev environment\n"
    "FAILED tests/tooling/test_semgrep_rustdoc.py::test_mixed_native_fixture_assertions - assert 1 == 0\n"
    "================ 1 failed, 2 passed =================\n"
    "error: recipe `test-python` failed on line 50 with exit code 1"
)


def _ready(lifecycle: dict[str, Any], args: Namespace) -> dict[str, Any]:
    """Load the saved dispatches and journal to compute which recovery workers can run."""
    dispatch_set = json.loads(args.dispatches.read_bytes())
    _prepare_all_fixture_timing(dispatch_set)
    events, _state, _head = read_execution_journal(args.journal, plan=_graph_plan(lifecycle["plan"]), source_state=tuple(lifecycle["source_state"]))
    return next_ready_nodes({**lifecycle, "current_source_state": lifecycle["source_state"]}, journal_events=events, dispatch_set=dispatch_set)


def _fixture(
    tmp_path: Path, *, extra_command: bool = False, non_utf8_output: bool = False, diagnostic: str = DENIAL, unit_overrides: dict[str, Any] | None = None
) -> tuple[dict[str, Any], Namespace, dict[str, Any], dict[str, Any]]:
    """Run an aggregate failure and prepare a permission recovery request by default."""
    workspace = tmp_path / "aggregate"
    workspace.mkdir(exist_ok=True)
    script = workspace / "aggregate.py"
    message = PROBE_PYTEST_FAILURE if diagnostic == PROBE_TIMEOUT else diagnostic
    script.write_bytes(Path(__file__).with_name("aggregate_fixture.py").read_bytes())
    script.with_suffix(".json").write_text(json.dumps({"binary": non_utf8_output, "message": None if diagnostic == DENIAL else message}))
    _, repository, template, capture = _baseline_planning_inputs(tmp_path)
    planning = bootstrap_document(capture, template)
    original = planning["validation_requirements"][0]
    planning["validation_requirements"].append(
        {
            **original,
            "requirement_id": "aggregate",
            "commands": [*(["true"] if extra_command else []), shlex.join([sys.executable, script.name if extra_command else str(script)])],
            "canonical_recipe": "just ci",
            "isolation_root": str(workspace),
            "working_directories": [str(workspace)] * (2 if extra_command else 1),
            "allowed_artifacts": [{"path": str(workspace / "ci.log"), "kind": "log", "repository_status": "outside-repository"}],
            **(unit_overrides or {}),
        }
    )
    planning["pre_review_validation_requirement_ids"] = [original["requirement_id"], "aggregate"]
    plan = plan_from_document(planning, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repository)
    lifecycle = {"plan": _json_plan(plan), "source_state": original["source_state"]}
    dispatches = materialize_dispatches(
        {
            **lifecycle,
            "artifact_store": str(tmp_path / "initial"),
            "authorization": "review-only",
            "repository_root": str(repository),
            "state_verification_command": "capture_scope.py --mode baseline",
        }
    )
    args = Namespace(journal=tmp_path / "journal.jsonl", dispatches=tmp_path / "dispatches.json", current_capture=tmp_path / "capture.json")
    args.dispatches.write_text(json.dumps(dispatches))
    args.current_capture.write_text(json.dumps(capture))
    successful = _ready(lifecycle, args)["ready_dispatches"][0]
    _compile_repair_fixture_entry(successful, lifecycle, args.journal)
    failed = _ready(lifecycle, args)["ready_dispatches"][0]
    failure = _compile_aggregate(
        lifecycle, args, failed, tmp_path / "first-execution", permitted=False, diagnostic=diagnostic, restored_index=diagnostic == PROBE_TIMEOUT
    )
    request = {
        **lifecycle,
        "artifact_store": str(tmp_path / "recovery"),
        "node_id": failed["node_id"],
        "failure_kind": "executor-permission",
        "checks_started": True,
        "reason": "Socket permission denial after passing checks belongs to the executor; the build stage was never reached.",
        "remedy": "Apply the permitted executor's socket capability.",
        "environment": "permitted native executor",
        "permission_change": "restricted sandbox to permitted executor",
        "executor_permissions": "require_escalated",
        "failure_evidence": failure,
    }
    return request, args, failed, successful


def _probe_fixture(tmp_path: Path, diagnostic: str = PROBE_TIMEOUT) -> tuple[dict[str, Any], Namespace, dict[str, Any], dict[str, Any]]:
    """A real failed aggregate with two completed checks and a deterministic probe diagnostic."""
    isolation = tmp_path / "validator"
    isolation.mkdir()
    artifacts = [{"path": str(isolation / name), "kind": "log", "repository_status": "outside-repository"} for name in ("ci.log", "probe.log")]
    request, args, failed, successful = _fixture(
        tmp_path,
        diagnostic=diagnostic,
        unit_overrides={"allowed_artifacts": artifacts, "isolation_root": str(isolation), "working_directories": [str(isolation)]},
    )
    request.update(
        failure_kind="tool-probe-timeout",
        retry_authorized=True,
        reason="Semgrep version verification expired before the scanner started.",
        remedy="reduce-host-contention",
        environment="same locked host after competing builds finished",
        permission_change="none",
        executor_permissions="use_default",
    )
    return request, args, failed, successful


def _continuation(result: dict[str, Any]) -> tuple[dict[str, Any], Namespace]:
    """Extract the lifecycle and saved file paths needed for the next operation."""
    return result["lifecycle_input"], Namespace(
        journal=Path(result["journal_path"]), dispatches=Path(result["dispatches_path"]), current_capture=Path(result["current_capture_path"])
    )


def _finalize(lifecycle: dict[str, Any], args: Namespace, directory: Path) -> dict[str, Any]:
    """Run finalization through its CLI and check the exit status against the reported outcome."""
    directory.mkdir(exist_ok=True)
    input_path, output_path = directory / "final-input.json", directory / "final.json"
    input_path.write_text(json.dumps(lifecycle))
    code = main(
        [
            "finalize-proof",
            "--input",
            str(input_path),
            "--dispatches",
            str(args.dispatches),
            "--journal",
            str(args.journal),
            "--current-capture",
            str(args.current_capture),
            "--output",
            str(output_path),
        ]
    )
    result = json.loads(output_path.read_bytes())
    assert code == (0 if result["status"] == "complete" else 2)
    return result


@pytest.mark.parametrize("non_utf8_output", [False, True])
def test_executed_permission_recovery_releases_early_gate_only_after_success(tmp_path: Path, non_utf8_output: bool) -> None:
    request, args, failed, successful = _fixture(tmp_path, non_utf8_output=non_utf8_output)
    assert not _ready(request, args)["ready_node_ids"]
    original = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    assert (b"\xff" in original[Path(request["failure_evidence"]["log_path"])]) == non_utf8_output
    recovered = recover_validation_execution(request, args)
    lifecycle, retry_args = _continuation(recovered)
    assert lifecycle["source_state"] == request["source_state"]
    assert recovered["retained_node_ids"] == [successful["node_id"]]
    ready = _ready(lifecycle, retry_args)
    assert ready["ready_node_ids"] == [failed["node_id"]]
    retry = ready["ready_dispatches"][0]
    assert retry["dispatch"]["evidence_id"] != failed["dispatch"]["evidence_id"]
    assert retry["dispatch"]["artifact_id"] != failed["dispatch"]["artifact_id"]
    assert retry["dispatch"]["executor_requirements"] == {"sandbox_permissions": "require_escalated"}
    before_proof = _finalize(lifecycle, retry_args, tmp_path / "partial-proof")
    assert before_proof["graph_proof_status"] != "complete"
    assert before_proof["repository_validation_status"] != "passed"
    assert before_proof["validation_recoveries"][0]["previous_evidence_id"] == failed["dispatch"]["evidence_id"]
    assert all(path.read_bytes() == content for path, content in original.items())
    recovery = lifecycle["plan"]["validation_recoveries"][0]
    saved_log = next(Path(item["path"]) for item in recovery["preserved_files"] if Path(item["path"]).name == "failure.log")
    assert saved_log.read_bytes() == original[Path(request["failure_evidence"]["log_path"])]
    _compile_aggregate(lifecycle, retry_args, retry, tmp_path / "retry-execution", permitted=True)
    assert _ready(lifecycle, retry_args)["ready_node_ids"]
    assert all(entry["result_contract"] != "compact-validation" for entry in _ready(lifecycle, retry_args)["ready_dispatches"])
    for _ in range(len(lifecycle["plan"]["actual_worker_nodes"])):
        ready = _ready(lifecycle, retry_args)
        if ready["complete"]:
            break
        for entry in ready["ready_dispatches"]:
            _compile_repair_fixture_entry(entry, lifecycle, retry_args.journal)
    final = _finalize(lifecycle, retry_args, tmp_path)
    assert final["graph_proof_status"] == "complete"
    assert final["repository_validation_status"] == "passed"
    assert saved_log.read_bytes() == original[Path(request["failure_evidence"]["log_path"])]
    for entry in (failed, successful):
        for key in ("artifact_path", "metadata_path"):
            path = Path(entry[key])
            assert path.read_bytes() == original[path]
    # Find by node ID, independent of coalescing order.
    prior_unit = next(unit for unit in _graph_plan(request["plan"]).coalesced_validation_units if unit.node_id == failed["node_id"])
    reconciliation = _validation_reconciliation(
        _graph_plan(lifecycle["plan"]),
        [
            {
                "status": "no-findings",
                "evidence_id": "audit:prior",
                "validation_requirements": [
                    {
                        "requirement_id": "aggregate",
                        "planned_validation_digest": _planned_validation_digest(prior_unit),
                        "owner": "review-validator",
                        "reason": "Original aggregate obligation",
                        "expected_evidence": "Aggregate passes",
                    }
                ],
            }
        ],
    )
    assert not reconciliation["blockers"]


def _assert_probe_admission(tmp_path: Path, lifecycle: dict[str, Any], args: Namespace, retry: dict[str, Any]) -> None:
    """A rotation between scheduling and launch cannot consume the retry or become its starting observation."""
    output = tmp_path / "validator/probe.log"
    output.write_text("rotated after scheduling")
    journal = args.journal.read_bytes()
    with pytest.raises(ValueError, match="post-execution workspace"):
        append_journal_event(args.journal, lifecycle, JournalEventRequest(retry["node_id"], "in-flight"))
    assert args.journal.read_bytes() == journal
    before = retry["dispatch"]["validation_observations"]["before"]
    with pytest.raises(ValueError, match="post-execution workspace"):
        _snapshot_workspace_from_files(lifecycle, Namespace(**vars(args), node_id=retry["node_id"], output=Path(before["workspace_path"])))
    output.unlink()


@pytest.mark.parametrize("passed", [True, False])
def test_authorized_probe_retry_keeps_both_outcomes_and_requires_the_whole_aggregate(tmp_path: Path, passed: bool) -> None:
    request, args, failed, successful = _probe_fixture(tmp_path)
    assert not _ready(request, args)["ready_node_ids"]
    original = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    result = recover_validation_execution(request, args)
    assert result["retained_node_ids"] == [successful["node_id"]]
    lifecycle, retry_args = _continuation(result)
    if passed:
        source = Path(json.loads(retry_args.current_capture.read_bytes())["repository_root"]) / "tool.py"
        saved = source.read_bytes()
        source.write_bytes(b"value = 42\n")
        with pytest.raises(ValueError, match="source changed"):
            _ready(lifecycle, retry_args)
        source.write_bytes(saved)
        output = tmp_path / "validator/probe.log"
        output.write_text("rotated")
        with pytest.raises(ValueError, match="post-execution workspace"):
            _ready(lifecycle, retry_args)
        output.unlink()
    ready = _ready(lifecycle, retry_args)
    assert ready["ready_node_ids"] == [failed["node_id"]]
    (retry,) = ready["ready_dispatches"]
    prior, replacement = failed["dispatch"], retry["dispatch"]
    if passed:
        _assert_probe_admission(tmp_path, lifecycle, retry_args, retry)
    assert replacement["evidence_id"] != prior["evidence_id"]
    assert replacement["artifact_id"] != prior["artifact_id"]
    assert replacement["validation_unit"] == {**prior["validation_unit"], "environment": request["environment"]}
    assert replacement["executor_requirements"] == prior["executor_requirements"]
    (history,) = lifecycle["plan"]["validation_recoveries"]
    assert history["retry_authorized"] is True
    archived = {Path(item["path"]).name: Path(item["path"]) for item in history["preserved_files"]}
    assert archived["execution.jsonl"].read_bytes() == original[args.journal]
    assert all(path.read_bytes() == content for path, content in original.items())
    failure = _compile_aggregate(lifecycle, retry_args, retry, tmp_path / "retry", permitted=passed, diagnostic=PROBE_TIMEOUT)
    assert bool(_ready(lifecycle, retry_args)["ready_node_ids"]) is passed
    delivery = report_delivery(_finalize_document_from_files(lifecycle, retry_args, for_delivery=True))
    row = next(item for item in delivery["local_validation"] if item["node_id"] == failed["node_id"])
    attempt = row["execution_recovery"]
    assert attempt["previous_status"] == "failed"
    assert attempt["previous_evidence_id"] == prior["evidence_id"]
    assert attempt["replacement_status"] == row["status"] == ("passed" if passed else "failed")
    assert attempt["replacement_evidence_id"] == replacement["evidence_id"]
    assert archived["failure.log"].read_bytes() == original[Path(request["failure_evidence"]["log_path"])]
    if not passed:
        assert delivery["repository_readiness"] == "blocked"
        with pytest.raises(ValueError, match="budget exhausted") as exhausted:
            recover_validation_execution({**request, **lifecycle, "failure_evidence": failure}, retry_args)
        assert result["continuation_path"] in str(exhausted.value)


def _assert_retained_continuation(result: dict[str, Any], conflict: Path, request: dict[str, Any], args: Namespace) -> None:
    """A conflicting CLI output must leave the retry accessible and the other file intact."""
    conflict.write_bytes(b"reserved")
    with pytest.raises(ValueError, match="published continuation") as rejected:
        _write_json_operation_result(Namespace(operation="recover-validation-execution"), conflict, result)
    assert result["continuation_path"] in str(rejected.value)
    assert conflict.read_bytes() == b"reserved"
    lifecycle, child = _continuation(result)
    append_journal_event(child.journal, lifecycle, JournalEventRequest(request["node_id"], "in-flight"))
    advanced = child.journal.read_bytes()
    assert recover_validation_execution(request, args) == result
    assert child.journal.read_bytes() == advanced


def _assert_live_probe_source(request: dict[str, Any], args: Namespace, control: Path, marker: Path | None = None) -> None:
    """A tracked edit must neither reserve a new retry nor hide an existing one."""
    expected = [] if marker is None else [marker]
    assert list(control.glob("probe-*.json")) == expected
    source = Path(json.loads(args.current_capture.read_bytes())["repository_root"]) / "tool.py"
    original = source.read_bytes()
    source.write_bytes(b"value = 42\n")
    with pytest.raises(ValueError, match="source changed") as stale:
        recover_validation_execution(request, args)
    assert list(control.glob("probe-*.json")) == expected
    if marker is not None:
        assert str(marker) in str(stale.value)
        changed = args.current_capture.with_name("recaptured.json")
        changed.write_text(json.dumps(_scope_data("git", source.parent, "baseline", None, ())))
        with pytest.raises(ValueError, match="unchanged source") as recaptured:
            recover_validation_execution(request, Namespace(**{**vars(args), "current_capture": changed}))
        assert str(marker) in str(recaptured.value)
    source.write_bytes(original)


def _assert_probe_publication_faults(request: dict[str, Any], args: Namespace, extra_log: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Interrupt the history and change a late log, then return the unreserved control directory."""
    hardlink = Path.hardlink_to

    def interrupt_history(path: Path, target: Path) -> None:
        """Fail after the history directory and earlier snapshots already exist."""
        if path.name == "execution.jsonl" and path.parent.name.startswith("execution-history-"):
            msg = "interrupted history publication"
            raise OSError(msg)
        hardlink(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "hardlink_to", interrupt_history)
        with pytest.raises(OSError, match="interrupted history publication"):
            recover_validation_execution(request, args)
    control = Path(request["plan"]["review_lifecycle"]["run_control"]["identity"]["path"]).parent

    def rotate_before_reservation(path: Path, target: Path) -> None:
        """Change an ignored log after the last child input has been published."""
        hardlink(path, target)
        if path.name == "capture.json" and path.parent.name.startswith("validation-recovered-"):
            extra_log.write_bytes(b"late output")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "hardlink_to", rotate_before_reservation)
        with pytest.raises(ValueError, match="post-execution workspace"):
            recover_validation_execution(request, args)
    assert not list(control.glob("probe-*.json"))
    assert (
        next(Path(request["artifact_store"]).glob("execution-history-*/failure.log")).read_bytes() == Path(request["failure_evidence"]["log_path"]).read_bytes()
    )
    extra_log.unlink()
    return control


def test_probe_retry_requires_authorization_and_cannot_fork_or_substitute_work(
    tmp_path: Path, subtests: pytest.Subtests, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, args, failed, _successful = _probe_fixture(tmp_path)
    for changes, message in (
        ({"retry_authorized": False}, "retry_authorized"),
        ({"remedy": "try again"}, "remedy"),
        ({"remedy": "extend-probe-deadline"}, "remedy"),
        ({"executor_permissions": "require_escalated"}, "executor permissions"),
        ({"environment": failed["dispatch"]["validation_unit"]["environment"]}, "changed environment"),
        ({"commands": ["pytest -k semgrep"]}, "commands"),
        ({"failure_evidence": {**request["failure_evidence"], "diagnostic": PROBE_TIMEOUT.replace("30", "60")}}, "log differs"),
    ):
        with subtests.test(change=message), pytest.raises(ValueError, match=message):
            recover_validation_execution({**request, **changes}, args)
    with pytest.raises(ValueError, match="retry_authorized"):
        recover_validation_execution({key: value for key, value in request.items() if key != "retry_authorized"}, args)
    changed = tmp_path / "changed.json"
    changed.write_text(json.dumps({**json.loads(args.current_capture.read_bytes()), "captured_worktree_fingerprint": "different"}))
    with pytest.raises(ValueError, match="unchanged source"):
        recover_validation_execution(request, Namespace(**{**vars(args), "current_capture": changed}))
    extra_log = tmp_path / "validator/probe.log"
    extra_log.write_bytes(b"new workspace state")
    with pytest.raises(ValueError, match="post-execution workspace"):
        recover_validation_execution(request, args)
    extra_log.unlink()
    assert not Path(request["artifact_store"]).exists()
    with pytest.raises(NotADirectoryError):
        recover_validation_execution({**request, "artifact_store": str(args.current_capture)}, args)
    control = _assert_probe_publication_faults(request, args, extra_log, monkeypatch)
    _assert_live_probe_source(request, args, control)
    recovered = recover_validation_execution(request, args)
    marker = Path(recovered["continuation_path"])
    _assert_live_probe_source(request, args, control, marker)
    assert recover_validation_execution(request, args) == recovered
    _assert_retained_continuation(recovered, tmp_path / "result.json", request, args)
    lifecycle, _retry_args = _continuation(recovered)
    copied = tmp_path / "copied.jsonl"
    copied.write_bytes(args.journal.read_bytes())
    with pytest.raises(ValueError, match="immutable artifact"):
        recover_validation_execution({**request, "artifact_store": str(tmp_path / "other")}, Namespace(**{**vars(args), "journal": copied}))
    Path(request["failure_evidence"]["log_path"]).write_bytes(b"rotated")
    with pytest.raises(ValueError, match="log differs") as stale:
        recover_validation_execution(request, args)
    assert str(marker) in str(stale.value)
    assert json.loads(marker.read_bytes()) == recovered["continuation"]
    for key, value in (("commands", ["pytest -k semgrep"]), ("requested_scope", "worktree"), ("working_directories", [str(tmp_path.parent)])):
        altered = deepcopy(lifecycle)
        unit = next(item for item in altered["plan"]["coalesced_validation_units"] if item["node_id"] == failed["node_id"])
        unit[key] = value
        with subtests.test(field=key), pytest.raises(ValueError, match="original command, target"):
            materialize_dispatches({**altered, "artifact_store": str(tmp_path / "substituted")})


def test_probe_diagnostic_requires_an_attributed_version_deadline_and_no_independent_failure(subtests: pytest.Subtests) -> None:
    planning = _sparse_plan_document()
    planning["validation_requirements"][0]["toolchain"] = "Ruff 0.15.0"
    plan = plan_from_document(planning, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=SKILL_ROOT.parents[2])
    (unit,) = plan.coalesced_validation_units
    direct = "command timed out after 2.5 seconds: /tools/ruff --version"
    _verify_probe_timeout(direct, direct.encode(), unit)
    spaced = PROBE_TIMEOUT.replace("fixture tools", "build - retry")
    _verify_probe_timeout(spaced, spaced.encode(), unit)
    _verify_probe_timeout(direct, f"2 checks passed\n{direct}\nerror: recipe `ci` failed on line 10 with exit code 1\n".encode(), unit)
    for failure in (
        "failed to compile an independent target",
        "AssertionError: independent violation",
        "E   ValueError: unrelated",
        "1 failed, 1 error",
        "error: recipe `lint` failed on line 20 with exit code 1",
    ):
        with subtests.test(failure=failure), pytest.raises(ValueError, match="original log"):
            _verify_probe_timeout(PROBE_TIMEOUT, f"{failure}\n{PROBE_PYTEST_FAILURE}".encode(), unit)
    for diagnostic, message in (
        ("AssertionError: wrong answer", "timed-out version command"),
        ("test deadline exceeded after 30 seconds", "timed-out version command"),
        (PROBE_TIMEOUT.replace("30 seconds", "0 seconds"), "positive deadline"),
        (PROBE_TIMEOUT.replace("--version", "scan"), "timed-out version command"),
        (direct.replace("ruff", "unknown"), "identified executable"),
        (direct.replace("ruff", "ruff check"), "identified executable"),
        (direct.replace("/tools", "/tools --extra"), "identified executable"),
    ):
        with subtests.test(diagnostic=diagnostic), pytest.raises(ValueError, match=message):
            _verify_probe_timeout(diagnostic, diagnostic.encode(), unit)
    for log in (
        direct + " --extra",
        "AssertionError: " + direct,
        direct + "\nE   assert answer == expected",
        direct + "\n2 failed, 12 passed",
        direct + "\n1 failed, 1 error",
        direct + "\n1 failed, 2 errors",
        "src/main.rs:4: error: type mismatch\n" + direct,
        direct + "\nfailed to compile an independent target",
    ):
        with subtests.test(log=log), pytest.raises(ValueError, match="original log"):
            _verify_probe_timeout(direct, log.encode(), unit)


@pytest.mark.parametrize("platform", ["macOS", "aarch64-apple-darwin"])
def test_taplo_panic_recovery_preserves_failed_evidence_until_retry_passes(tmp_path: Path, platform: str) -> None:
    request, args, failed, successful = _fixture(tmp_path, diagnostic=TAPLO_PANIC, unit_overrides={**TAPLO_ENVIRONMENT, "platform": platform})
    request.update(reason="The retained Taplo panic identifies the macOS sandbox failure.", remedy="Approve the same command outside workspace-write.")
    originals = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    assert b"PermissionError" not in originals[Path(request["failure_evidence"]["log_path"])]
    recovered = recover_validation_execution(request, args)
    assert recovered["retained_node_ids"] == [successful["node_id"]]
    assert all(path.read_bytes() == content for path, content in originals.items())
    lifecycle, retry_args = _continuation(recovered)
    recovery = lifecycle["plan"]["validation_recoveries"][0]
    archived_log = next(Path(item["path"]) for item in recovery["preserved_files"] if item["path"].endswith("failure.log"))
    original_log = originals[Path(request["failure_evidence"]["log_path"])]
    assert archived_log.read_bytes() == original_log
    retry = _ready(lifecycle, retry_args)["ready_dispatches"][0]
    assert retry["node_id"] == failed["node_id"]
    assert retry["dispatch"]["evidence_id"] != failed["dispatch"]["evidence_id"]
    assert retry["dispatch"]["validation_unit"]["commands"] == failed["dispatch"]["validation_unit"]["commands"]
    assert retry["dispatch"]["executor_requirements"] == {"sandbox_permissions": "require_escalated"}
    _compile_aggregate(lifecycle, retry_args, retry, tmp_path / "taplo-retry", permitted=True, diagnostic=TAPLO_PANIC)
    assert _ready(lifecycle, retry_args)["ready_node_ids"]
    assert archived_log.read_bytes() == original_log


@pytest.mark.parametrize("defect", ["platform", "toolchain", "sandbox", "already-escalated", "generic-panic", "log-tamper", "unrecorded-diagnostic"])
def test_taplo_recovery_requires_bound_signature_and_executor_context(tmp_path: Path, defect: str) -> None:
    context: dict[str, Any] = dict(TAPLO_ENVIRONMENT)
    diagnostic = TAPLO_PANIC
    if defect in {"platform", "toolchain"}:
        context[defect] = "linux" if defect == "platform" else "unrelated tool"
    elif defect == "sandbox":
        context["environment"] = "native macOS unrestricted"
    elif defect == "already-escalated":
        context["features"] = ["executor-permissions=require_escalated"]
    elif defect == "generic-panic":
        diagnostic = TAPLO_PANIC.replace("system-configuration", "unrelated-crate")
    request, args, _failed, _successful = _fixture(tmp_path, diagnostic=diagnostic, unit_overrides=context)
    match = "permission-denial diagnostic"
    if defect == "log-tamper":
        Path(request["failure_evidence"]["log_path"]).write_text(TAPLO_PANIC)
        match = "log differs"
    elif defect == "unrecorded-diagnostic":
        request["failure_evidence"]["diagnostic"] = " ".join(TAPLO_PANIC.replace(":154:", ":155:").split())
        match = "log differs"
    originals = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    with pytest.raises(ValueError, match=match):
        recover_validation_execution(request, args)
    assert not Path(request["artifact_store"]).exists()
    assert all(path.read_bytes() == content for path, content in originals.items())


@pytest.mark.parametrize(
    ("defect", "diagnostic"),
    [
        ("ordinary-failure", "permission-denial diagnostic"),
        ("log-tamper", "log differs"),
        ("missing-log", "log_path"),
        ("unbound-log", "exact recorded log artifact"),
        ("snapshot-tamper", "artifact identities"),
        ("before-tamper", "original workspace audit"),
        ("source-change", "unchanged source"),
        ("no-remedy", "explicit permission remedy"),
        ("successful-node", "one failed command"),
        ("unchanged-executor", "changed executor identity"),
        ("environment-only", "different executor_permissions"),
        ("unrecorded-diagnostic", "log differs"),
    ],
)
def test_execution_recovery_rejects_unproven_or_ineligible_attempt_without_writes(tmp_path: Path, defect: str, diagnostic: str) -> None:
    request, args, _failed, successful = _fixture(tmp_path)
    if defect == "ordinary-failure":
        request["failure_evidence"]["diagnostic"] = "AssertionError: wrong value"
    elif defect == "missing-log":
        del request["failure_evidence"]["log_path"]
    elif defect == "unbound-log":
        copy = tmp_path / "diagnostic.log"
        copy.write_bytes(Path(request["failure_evidence"]["log_path"]).read_bytes())
        request["failure_evidence"]["log_path"] = str(copy)
    elif defect == "log-tamper":
        Path(request["failure_evidence"]["log_path"]).write_text(DENIAL)
    elif defect in {"snapshot-tamper", "before-tamper"}:
        path = Path(request["failure_evidence"]["workspace_before" if defect == "before-tamper" else "workspace_after"])
        snapshot = json.loads(path.read_bytes())
        # A different initial log still yields the same changed paths and final modes.
        snapshot["records"][0].update(digest="sha256:" + "0" * 64, exists=True, snapshot_mode="content-sha256-v1")
        path.write_text(json.dumps(snapshot))
        # A self-consistent replacement seal must still fail the original compiler binding.
        seal = path.with_name(path.name + ".sha256")
        seal.unlink()
        seal.write_text(digest_bytes(path.read_bytes()) + "\n", encoding="utf-8")
    elif defect == "source-change":
        capture = json.loads(args.current_capture.read_bytes())
        capture["captured_worktree_fingerprint"] = "changed"
        args.current_capture.write_text(json.dumps(capture))
    elif defect == "no-remedy":
        request["permission_change"] = "none"
    elif defect in {"unchanged-executor", "environment-only"}:
        request.update(environment="current host" if defect == "unchanged-executor" else "private UV_CACHE_DIR", executor_permissions="use_default")
    elif defect == "unrecorded-diagnostic":
        request["failure_evidence"]["diagnostic"] = "EACCES"
    else:
        request["node_id"] = successful["node_id"]
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    with pytest.raises(ValueError, match=diagnostic):
        recover_validation_execution(request, args)
    assert not Path(request["artifact_store"]).exists()
    assert all(path.read_bytes() == content for path, content in before.items())


def test_failed_retry_stays_partial_and_cannot_consume_another_recovery(tmp_path: Path) -> None:
    request, args, _failed, _successful = _fixture(tmp_path)
    result = recover_validation_execution(request, args)
    lifecycle, retry_args = _continuation(result)
    retry = _ready(lifecycle, retry_args)["ready_dispatches"][0]
    failure = _compile_aggregate(lifecycle, retry_args, retry, tmp_path / "retry-execution", permitted=False)
    assert not _ready(lifecycle, retry_args)["ready_node_ids"]
    assert _finalize(lifecycle, retry_args, tmp_path)["repository_validation_status"] == "failed"
    with pytest.raises(ValueError, match="budget exhausted"):
        recover_validation_execution({**request, **lifecycle, "failure_evidence": failure}, retry_args)
    launch = {key: value for key, value in request.items() if key not in {"executor_permissions", "failure_evidence"}}
    launch["checks_started"] = False
    with pytest.raises(ValueError, match="not a planning or check failure"):
        recover_validation_launch(launch, args)


def test_recovered_history_tampering_blocks_scheduling(tmp_path: Path) -> None:
    request, args, _failed, _successful = _fixture(tmp_path)
    lifecycle, retry_args = _continuation(recover_validation_execution(request, args))
    saved = next(item for item in lifecycle["plan"]["validation_recoveries"][0]["preserved_files"] if item["path"].endswith("failure.log"))
    path = Path(saved["path"])
    path.chmod(0o644)
    path.write_text("altered")
    with pytest.raises(ValueError, match="preserved validation recovery evidence changed"):
        _ready(lifecycle, retry_args)


def test_recovery_rejects_unit_with_a_separately_passed_command(tmp_path: Path) -> None:
    first = tmp_path / "aggregate" / "first-command"
    first.mkdir(parents=True)
    request, args, _failed, _successful = _fixture(tmp_path, extra_command=True, unit_overrides={"working_directories": [str(first), str(first.parent)]})
    with pytest.raises(ValueError, match="never replay separately passed commands"):
        recover_validation_execution(request, args)
    assert not Path(request["artifact_store"]).exists()


def test_execution_recovery_cli_is_idempotent(tmp_path: Path) -> None:
    request, args, _failed, _successful = _fixture(tmp_path)
    input_path, output = tmp_path / "request.json", tmp_path / "result.json"
    input_path.write_text(json.dumps(request))
    argv = [
        "recover-validation-execution",
        "--input",
        str(input_path),
        "--dispatches",
        str(args.dispatches),
        "--journal",
        str(args.journal),
        "--current-capture",
        str(args.current_capture),
        "--output",
        str(output),
    ]
    assert main(argv) == 0
    saved = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    assert main(argv) == 0
    assert all(path.read_bytes() == content for path, content in saved.items())


def test_interrupted_command_cannot_use_launch_recovery(tmp_path: Path) -> None:
    request, args, _failed = _recovery_fixture(tmp_path, interrupted=True)
    with pytest.raises(ValueError, match="verified evidence that no command started"):
        recover_validation_launch(request, args)
    assert not Path(request["artifact_store"]).exists()


def test_ordinary_launch_recovery_requires_the_original_denial_without_a_receipt(tmp_path: Path) -> None:
    request, args, entry = _recovery_fixture(tmp_path, receipt=False)
    with pytest.raises(ValueError, match="verified evidence that no command started"):
        recover_validation_launch(request, args)
    first = json.loads(Path(entry["dispatch"]["timing_prerequisite"]["manifest_path"]).read_bytes())["launches"][0]
    denial = {
        "node_id": entry["node_id"],
        "command_started": False,
        "receipt_path": first["receipt_path"],
        "launch_digest": first["launch"]["digest"],
        "diagnostic": "uv cache permission denied before checks started",
    }
    for field, error in (("diagnostic", "exact diagnostic"), ("launch_digest", "exact launch")):
        with pytest.raises(ValueError, match=error):
            recover_validation_launch({**request, "prelaunch_denial": {**denial, field: "different"}}, args)
    assert not Path(request["artifact_store"]).exists()
    result = recover_validation_launch({**request, "prelaunch_denial": denial}, args)
    assert result["lifecycle_input"]["plan"]["validation_recoveries"][0]["prelaunch_denial"] == denial
    assert entry["node_id"] in _ready(*_continuation(result))["ready_node_ids"]


def test_prelaunch_denial_can_change_environment_without_changing_permissions(tmp_path: Path) -> None:
    request, args, _failed = _recovery_fixture(tmp_path)
    request["failure_kind"] = "executor-permission"
    assert request["permission_change"] == "none"
    lifecycle, retry_args = _continuation(recover_validation_launch(request, args))
    retry = next(entry for entry in _ready(lifecycle, retry_args)["ready_dispatches"] if entry["node_id"] == request["node_id"])
    assert retry["dispatch"]["validation_unit"]["environment"] == request["environment"]
    assert retry["dispatch"]["executor_requirements"] == {"sandbox_permissions": "use_default"}
    preflight = _recovery_preflight(lifecycle)
    unit = next(item for item in preflight_validation(preflight)["units"] if item["node_id"] == request["node_id"])
    assert unit["executor_requirements"] == {"sandbox_permissions": "use_default"}
    replacement = next(item for item in lifecycle["plan"]["coalesced_validation_units"] if item["node_id"] == request["node_id"])
    replacement["features"] = ["executor-permissions=require_escalated"]
    with pytest.raises(ValueError, match="recorded executor permissions"):
        preflight_validation(preflight)


def test_launch_permission_remedy_binds_the_replacement_executor(tmp_path: Path) -> None:
    request, args, _failed = _recovery_fixture(tmp_path)
    request.update(environment="current host", permission_change="Permit native socket access")
    with pytest.raises(ValueError, match="requires explicit executor_permissions"):
        recover_validation_launch(request, args)
    with pytest.raises(ValueError, match="different executor_permissions"):
        recover_validation_launch({**request, "executor_permissions": "use_default"}, args)
    assert not Path(request["artifact_store"]).exists()
    request["executor_permissions"] = "require_escalated"
    recovered = recover_validation_launch(request, args)
    lifecycle, retry_args = _continuation(recovered)
    ready = _ready(lifecycle, retry_args)
    retry = next(entry for entry in ready["ready_dispatches"] if entry["node_id"] == request["node_id"])
    assert retry["dispatch"]["executor_requirements"] == {"sandbox_permissions": "require_escalated"}
    assert not recovered["validation_reconciliation"]["blockers"]
    plan = lifecycle["plan"]
    replacement = next(unit for unit in plan["coalesced_validation_units"] if unit["node_id"] == request["node_id"])
    replacement["features"] = plan["validation_recoveries"][0]["previous_features"]
    with pytest.raises(ValueError, match="recorded executor permissions"):
        _graph_plan(plan)


def _recovery_preflight(lifecycle: dict[str, Any]) -> dict[str, Any]:
    return {
        "plan": lifecycle["plan"],
        "repository_root": str(SKILL_ROOT.parents[2]),
        "cache_paths": [],
        "command_policy": [
            {"command": command, "disposition": "allowed", "reason": "fixture commands"}
            for unit in lifecycle["plan"]["coalesced_validation_units"]
            for command in unit["commands"]
        ],
        "execution_prerequisites": [
            {"node_id": unit["node_id"], "executables": [sys.executable], "native_available": True, "reason": "native fixture"}
            for unit in lifecycle["plan"]["coalesced_validation_units"]
        ],
    }


def test_permissions_are_explicit_and_preflight_cannot_drop_them(tmp_path: Path) -> None:
    request, args, _failed, _successful = _fixture(tmp_path)
    lifecycle, _retry_args = _continuation(recover_validation_execution(request, args))
    preflight = _recovery_preflight(lifecycle)
    report = preflight_validation(preflight)
    unit = next(item for item in report["units"] if item["node_id"] == request["node_id"])
    assert any("permission requirement not selected" in blocker for blocker in unit["blockers"])
    prerequisite = next(item for item in preflight["execution_prerequisites"] if item["node_id"] == request["node_id"])
    prerequisite["sandbox_permissions"] = "require_escalated"
    unit = next(item for item in preflight_validation(preflight)["units"] if item["node_id"] == request["node_id"])
    assert not unit["blockers"]
    replacement = next(item for item in preflight["plan"]["coalesced_validation_units"] if item["node_id"] == request["node_id"])
    replacement["features"] = preflight["plan"]["validation_recoveries"][0]["previous_features"]
    prerequisite["sandbox_permissions"] = "use_default"
    with pytest.raises(ValueError, match="recorded executor permissions"):
        preflight_validation(preflight)

    # A self-consistent request ID cannot override the actual failed executor.
    saved = preflight["plan"]["validation_recoveries"][0]
    saved.update(previous_features=["executor-permissions=require_escalated"], executor_permissions="use_default")
    identity = digest_json({key: value for key, value in saved.items() if key not in {"attempt_id", "preserved_files"}})
    saved["attempt_id"] = f"validation-recovery:{identity[7:23]}"
    with pytest.raises(ValueError, match="failed executor"):
        preflight_validation(preflight)


@pytest.mark.parametrize("features", [["executor-permissions=unknown"], ["executor-permissions=use_default", "executor-permissions=require_escalated"]])
def test_invalid_permission_declarations_are_rejected(features: list[str]) -> None:
    with pytest.raises(ValueError, match="executor-permissions"):
        executor_permissions(features)


def test_restored_recovery_requires_a_bound_attempt_of_the_recorded_kind(tmp_path: Path) -> None:
    request, args, _failed, _successful = _fixture(tmp_path)
    lifecycle, _retry_args = _continuation(recover_validation_execution(request, args))
    saved = lifecycle["plan"]["validation_recoveries"][0]
    for changed, expected in (
        ({"checks_started": "false"}, "checks_started"),
        ({"failure_kind": "unsupported"}, "failure_kind"),
        ({"failure_evidence": {}}, "failure_evidence"),
        ({"executor_permissions": "use_default"}, "different executor_permissions"),
        ({"attempt_id": "validation-recovery:other"}, "attempt_id"),
        ({"preserved_files": []}, "retained lifecycle"),
    ):
        with pytest.raises((ValueError, TypeError), match=expected):
            _graph_plan({**lifecycle["plan"], "validation_recoveries": [{**saved, **changed}]})
