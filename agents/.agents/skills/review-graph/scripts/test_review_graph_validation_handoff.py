"""Standard typed validation handoffs preserve executions without metadata reruns."""

import json
import sys
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from typing import Any

import pytest
import review_graph_runtime as runtime
from capture_scope import _scope_data
from review_graph_plan import ValidationRequirementBinding
from review_graph_reuse import WORKTREE_SELECTION_ALGORITHM, AuthorizedGitContextTransition, source_snapshot
from review_graph_schema import SchemaValidationError, require_schema
from review_graph_validation import (
    VALIDATION_PAYLOAD_SCHEMA,
    BlockedExecution,
    FailedExecution,
    NotRunExecution,
    PassedExecution,
    ValidationExecution,
    ValidationPayload,
    ValidationRecord,
    ValidationStatus,
    VerifiedValidationRecord,
)
from test_support_review_graph import _materialize, _run_test_git
from test_support_review_graph_evidence import _execution_payload
from test_support_review_graph_handoffs import _handoff
from test_support_review_graph_lifecycle import _baseline_mutation_fixture, _baseline_repository


@pytest.mark.parametrize(("before_mode", "after_mode"), [("staged", "staged"), ("staged", "baseline"), ("baseline", "staged")])
def test_authorized_git_context_rejects_either_staged_capture(tmp_path: Path, before_mode: str, after_mode: str) -> None:
    git, repository = _baseline_repository(tmp_path)
    before = source_snapshot(_scope_data(git, repository, before_mode, None, ()))
    _run_test_git(git, "-C", str(repository), "commit", "--allow-empty", "-m", "Authorized context change")
    after = source_snapshot(_scope_data(git, repository, after_mode, None, ()))
    assert before.git_tree_id == after.git_tree_id
    with pytest.raises(ValueError, match="staged capture scopes; replan from the new capture"):
        AuthorizedGitContextTransition(before, after, "Observe the authorized commit.").verify()


@pytest.mark.parametrize(
    ("result", "code", "elapsed", "expected"),
    [
        ("passed", 0, "2ms", PassedExecution("2ms")),
        ("failed", -9, 0.25, FailedExecution(-9, 0.25)),
        ("blocked", None, None, BlockedExecution(None, None)),
        ("blocked", 7, "1s", BlockedExecution(7, "1s")),
        ("not-run", None, None, NotRunExecution()),
    ],
)
def test_execution_fields_parse_to_case_specific_outcomes(result: str, code: object, elapsed: object, expected: object) -> None:
    row = _source_only_payload("just check")["executions"][0]
    row.update(result=result, exit_code=code, elapsed=elapsed)
    assert ValidationExecution.from_raw(row).outcome == expected


@pytest.mark.parametrize(
    ("result", "code", "elapsed", "field"),
    [("passed", 1, "1s", "exit_code"), ("failed", 1, None, "elapsed"), ("blocked", 0, None, "exit_code"), ("not-run", None, 0, "elapsed")],
)
def test_impossible_execution_payloads_are_rejected(result: str, code: object, elapsed: object, field: str) -> None:
    row = _source_only_payload("just check")["executions"][0]
    row.update(result=result, exit_code=code, elapsed=elapsed)
    with pytest.raises(ValueError, match=field):
        ValidationExecution.from_raw(row)


def _source_only_payload(command: str) -> dict[str, Any]:
    """Build a passing command result whose declared dependencies exclude Git metadata."""
    return {
        "schema_version": 4,
        "status": "passed",
        "executions": [
            {
                "executor": "validator",
                "command": command,
                "working_directory": ".",
                "result": "passed",
                "exit_code": 0,
                "elapsed": "1s",
                "evidence": "Observed command completion.",
                "artifact_paths": [],
            }
        ],
        "limitations": [],
        "git_dependencies": [],
    }


def test_blocked_execution_rejects_path_that_renders_as_absent_duration() -> None:
    original = BlockedExecution(None, None)
    with pytest.raises(TypeError, match="elapsed"):
        BlockedExecution(None, Path("none"))  # ty: ignore[invalid-argument-type] - direct runtime construction.
    with pytest.raises(TypeError, match="elapsed"):
        replace(original, elapsed=Path("none"))
    assert original.elapsed is None


def test_elapsed_units_obey_the_same_finite_range_in_schema_and_execution() -> None:
    payload = _source_only_payload("just check")
    row = payload["executions"][0]
    rounded_max = int(sys.float_info.max) + 1
    for value in ("1e3h", "1e308s", "1 \t", "1 \tms \t", rounded_max, f"{rounded_max}s"):
        row["elapsed"] = value
        require_schema(payload, VALIDATION_PAYLOAD_SCHEMA)
        assert ValidationPayload.from_raw(payload).executions[0].outcome == PassedExecution(value)
    for value in ("1e308h", 10**400, f"{10**400}s"):
        row["elapsed"] = value
        with pytest.raises(SchemaValidationError) as error:
            require_schema(payload, VALIDATION_PAYLOAD_SCHEMA)
        assert [(item.path, item.code) for item in error.value.diagnostics] == [("$.executions[0].elapsed", "format")]
        with pytest.raises(ValueError, match="elapsed"):
            ValidationExecution.from_raw(row)


@pytest.mark.parametrize("damage", ["missing-exit", "missing-elapsed", "extra-field", "native-ci-shape"])
def test_validation_payload_checks_nested_wire_fields_before_returning_evidence(damage: str) -> None:
    payload = _source_only_payload("just check")
    payload.update(status="blocked", limitations=["Waiting for a worker."])
    execution = payload["executions"][0]
    execution.update(result="not-run", elapsed=None, exit_code=None)
    original = ValidationPayload.from_raw(payload)
    if damage == "native-ci-shape":
        payload["native_ci"] = 42
    elif damage == "extra-field":
        execution["unknown"] = False
    else:
        del execution["exit_code" if damage == "missing-exit" else "elapsed"]
    with pytest.raises(ValueError, match=r"native_ci|executions"):
        ValidationPayload.from_raw(payload)
    assert original.executions[0].outcome == NotRunExecution()


@pytest.mark.parametrize(
    "command",
    [
        "python -m pytest # $(example",
        "python -m pytest;# git status",
        "sh -c 'just check # $(example'",
        "just git-config-check",
        "just git-config",
        "python scripts/git.py",
        "python /tmp/git/check.py",
        "python scripts/HEAD.py",
        "python scripts/GIT_CONFIG.py",
        "sh -c 'just git-config-check'",
        "sh -c 2>/dev/null 'just check'",
        "sh -c \\\n 'just check'",
        """sh -c 'echo "git status"'""",
        """printf '%s' '$(git status)'""",
        'test -n "$(printf data)"',
        r"""sh -c 'test -n "\$(git status)"'""",
        "bash -eo pipefail check.sh -c 'git status'",
        "bash +o pipefail -- -c 'git status'",
        "bash -o pipefail -c 'just check' -c 'git status'",
        "bash --rcfile ';' -c 'just check'",
        "bash check.sh; printf '%s' 'git status'",
        "bash --rcfile /dev/null -c 'just check' && printf '%s' 'git status'",
    ],
)
def test_source_only_validation_accepts_recipe_and_path_words(command: str) -> None:
    payload = ValidationPayload.from_raw(_source_only_payload(command))
    assert payload.git_dependencies == ()
    assert payload.executions[0].command == command


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "/usr/bin/git status",
        "'/path with spaces/git' status",
        "git.exe status",
        "true&&git status",
        "true # harmless\ngit status",
        'echo "# $(git status)"',
        "echo path#$(git status)",
        r"echo path\ #$(git status)",
        "echo $(printf ok)#$(git status)",
        "sh -c 'git diff --cached --quiet'",
        "sh -c 2>/dev/null 'git diff --cached --quiet'",
        "sh -c \\\n 'git diff --cached --quiet'",
        "sh -c 2>&1 >/dev/null 'git status'",
        "sh -c 2>/dev/null$(printf '') 'git status'",
        "sh -c 2>/dev/null`printf ''` 'git status'",
        "sh 2>/dev/null -c 'git status'",
        "sh -c 'gi\\\nt status'",
        "bash -o pipefail -c 'git status'",
        "bash +o pipefail -c 'git status'",
        "bash -eoc pipefail 'git status'",
        "bash -c -o pipefail -- 'git status'",
        "bash --rcfile startup.sh +O extglob -c 'git status'",
        "bash --rcfile /dev/null -c 'git diff --cached --quiet'",
        *[f"bash --rcfile '{operand}' -c 'git diff --cached --quiet'" for operand in (";", "&&", "||", "|", "&", ")", ">")],
        r"bash --rcfile \; -c 'git diff --cached --quiet'",
        'bash --rcfile ";" -c "git diff --cached --quiet"',
        "zsh -opipefail -c 'git status'",
        "ksh -co pipefail 'git status'",
        "true && /bin/bash -l -ec \"sh -c 'git status'\"",
        'test -z "$(git diff --cached --name-only)"',
        'test -z "`git diff --cached --name-only`"',
        r'sh -c "test -z \"\$(git diff --cached --name-only)\""',
        r'sh -c "test -z \"\`git status\`\""',
        """sh -c 'test -z "$(git diff --cached --name-only)"'""",
        'test -z "$(printf "%s" "$(/usr/bin/git status)")"',
        "just check HEAD",
        "GIT_CONFIG_COUNT=0 just check",
        "env GIT_INDEX_FILE=/tmp/index just check",
        "echo 'unclosed",
    ],
)
def test_source_only_validation_rejects_git_tokens_and_unparseable_commands(command: str) -> None:
    with pytest.raises(ValueError, match="unclassified Git command"):
        ValidationPayload.from_raw(_source_only_payload(command))


@pytest.mark.parametrize("changed", ["index", "head"])
def test_cargo_head_and_unit_wide_index_publish_once_and_both_prevent_reuse(tmp_path: Path, changed: str) -> None:
    command = "cargo publish --locked --dry-run --allow-dirty"
    dependencies = [
        {"kind": "head", "command": command, "reason": "Package VCS metadata uses HEAD."},
        {"kind": "index", "reason": "Package selection uses index."},
    ]
    _lifecycle, entry, _capture, git, repository, _metadata = _handoff(tmp_path, dependencies=dependencies, command=command)
    record = _verified(entry)
    assert len(record.record.payload.executions) == 1
    if changed == "head":
        _run_test_git(git, "-C", str(repository), "commit", "--allow-empty", "-m", "New VCS metadata")
    else:
        (repository / "tool.py").write_text("staged contents\n")
        _run_test_git(git, "-C", str(repository), "add", "tool.py")
        (repository / "tool.py").write_text("value = 1\n")
    reasons = _applicability(record, _scope_data(git, repository, "baseline", None, ()))
    assert {item["reason"] for item in reasons} == {f"Declared {changed} input changed."}


def test_redirected_index_check_cannot_survive_staging(tmp_path: Path) -> None:
    command = "sh -c 2>/dev/null 'git diff --cached --quiet'"
    dependencies = [{"kind": "index", "command": command, "reason": "Examines staged changes"}]
    _, entry, _, git, repository, _ = _handoff(tmp_path, dependencies=dependencies, command=command)
    record = _verified(entry)
    assert record.record.payload.executions[0].command == command
    (repository / "tool.py").write_text("staged contents\n")
    _run_test_git(git, "-C", str(repository), "add", "tool.py")
    (repository / "tool.py").write_text("value = 1\n")
    reasons = _applicability(record, _scope_data(git, repository, "baseline", None, ()))
    assert any(item["reason"] == "Declared index input changed." for item in reasons)


@pytest.mark.parametrize("defect", ["unknown", "duplicate"])
def test_git_dependency_diagnostics_explain_metadata_only_correction(defect: str) -> None:
    payload = _source_only_payload("cargo publish --locked --dry-run --allow-dirty")
    command = payload["executions"][0]["command"]
    payload["git_dependencies"] = [{"kind": "head", "command": command, "reason": "Package VCS metadata"}]
    payload["git_dependencies"].append({"kind": "index", "command": "unknown" if defect == "unknown" else command, "reason": "Package selection"})
    with pytest.raises(ValueError, match="unknown executed command" if defect == "unknown" else "duplicate command binding"):
        ValidationPayload.from_raw(payload)
    payload["git_dependencies"][1].pop("command")
    assert len(ValidationPayload.from_raw(payload).executions) == 1


def _selection_handoff(
    tmp_path: Path, *, contract: bool = True, worktree: bool = False, result: str = "passed"
) -> tuple[dict[str, Any], dict[str, Any], str, Path, dict[str, Any]]:
    command = "just check-fast"
    dependency = {"kind": "input-selection", "command": command, "selection_algorithm": WORKTREE_SELECTION_ALGORITHM, "reason": "Worktree enumeration"}
    _, entry, capture, git, repository, metadata = _handoff(
        tmp_path,
        dependencies=[dependency],
        command=command,
        contract=contract,
        worktree=worktree,
        result=result,
        failure_kind="source" if result == "failed" else None,
    )
    return entry, capture, git, repository, metadata


@pytest.mark.parametrize("result", ["passed", "failed"])
def test_direct_selection_compilation_requests_the_existing_observations(tmp_path: Path, capsys: pytest.CaptureFixture[str], result: str) -> None:
    entry, capture, *_ = _selection_handoff(tmp_path, result=result)
    record = _verified(entry)
    assert record.record.payload.status.value == result
    assert not _applicability(record, capture)
    dispatch = entry["dispatch"]
    payload = Path(entry["worker_payload_path"]).read_bytes()
    direct = tmp_path / "direct.json"
    observed = {**dispatch, "before_state": dispatch["source_state"], "after_state": dispatch["source_state"]}
    if result == "failed":
        # Matching endpoints alone cannot prove which paths the failing command saw.
        observed["source_capture"] = capture
        for phase in ("before", "after"):
            path = Path(dispatch["validation_observations"][phase]["workspace_path"])
            observed[f"workspace_{phase}"] = json.loads(path.read_bytes())["records"]
    direct.write_text(json.dumps({"dispatch": observed, "payload": json.loads(payload)}))
    artifact, metadata = tmp_path / "direct.md", tmp_path / "direct-metadata.json"
    assert runtime.main(["compile-validation", "--input", str(direct), "--artifact", str(artifact), "--metadata", str(metadata)]) == 2
    diagnostic = capsys.readouterr().err
    assert "compile-node" in diagnostic
    assert "--workspace-before" in diagnostic
    assert "--workspace-after" in diagnostic
    assert not artifact.exists()
    assert not metadata.exists()
    assert Path(entry["worker_payload_path"]).read_bytes() == payload


def test_reserved_selection_retry_requires_a_new_log_with_the_same_inventory(tmp_path: Path) -> None:
    entry, capture, _, _, metadata = _selection_handoff(tmp_path)
    dispatch = entry["dispatch"]
    before = runtime.capture_workspace_snapshot(dispatch)
    dispatch["execution_recovery"] = {"reserved_workspace_digest": runtime.digest_json(before["records"])}
    dispatch["workspace_before"] = before["records"]
    dispatch["source_capture"] = capture
    payload = metadata["normalized_record"]
    log = Path(payload["executions"][0]["artifact_paths"][0])
    after_path = Path(dispatch["validation_observations"]["after"]["workspace_path"])

    def observe() -> dict[str, Any]:
        after = runtime.capture_workspace_snapshot(dispatch)
        after["validation_log_archives"] = runtime._snapshot_validation_logs(dispatch, after, after_path)
        return after

    log.touch()
    with pytest.raises(ValueError, match="input selection"):
        runtime._verify_ordinary_selection(dispatch, payload, observe())
    replacement = log.with_suffix(".new")
    replacement.write_bytes(log.read_bytes())
    replacement.replace(log)
    runtime._verify_ordinary_selection(dispatch, payload, observe())


@pytest.mark.parametrize("contract", [False, True])
def test_input_selection_binds_membership_and_keeps_staged_blobs_conservative(tmp_path: Path, contract: bool) -> None:
    entry, capture, git, repository, metadata = _selection_handoff(tmp_path, contract=contract)
    record = _verified(entry)
    assert metadata["normalized_record"]["input_selection_bindings"] == [
        {"command": "just check-fast", "algorithm": WORKTREE_SELECTION_ALGORITHM, "paths": capture["repository_selection_paths"]}
    ]
    (repository / "tool.py").write_text("different staged blob\n")
    _run_test_git(git, "-C", str(repository), "add", "tool.py")
    (repository / "tool.py").write_text("value = 1\n")
    current = _scope_data(git, repository, "baseline", None, ())
    assert record.historical_source_gate(source_snapshot(current)) is not contract
    assert bool(_applicability(record, current)) is not contract
    (repository / "added.py").write_text("additional input\n")
    changed = _scope_data(git, repository, "baseline", None, ())
    assert not record.historical_source_gate(source_snapshot(changed))
    assert _applicability(record, changed)


@pytest.mark.parametrize(
    "command",
    [
        "git show :tool.py",
        "git ls-files --stage",
        "git ls-files -z",
        "git log",
        "git diff HEAD",
        "git ls-files --cached --others --exclude-standard -z; git show :tool.py",
    ],
)
def test_input_selection_cannot_waive_other_git_commands(command: str) -> None:
    payload = _source_only_payload(command)
    payload["git_dependencies"] = [
        {"kind": "input-selection", "command": command, "selection_algorithm": WORKTREE_SELECTION_ALGORITHM, "reason": "Unsafe declaration"}
    ]
    with pytest.raises(ValueError, match="staged blobs, HEAD and history stay conservative"):
        ValidationPayload.from_raw(payload)


@pytest.mark.parametrize("contract", [False, True])
def test_input_selection_rejects_membership_only_changes_with_identical_source(tmp_path: Path, contract: bool) -> None:
    entry, capture, git, repository, _metadata = _selection_handoff(tmp_path, contract=contract, worktree=True)
    record = _verified(entry)
    origin = source_snapshot(capture)
    assert record.historical_source_gate(origin) is not contract
    if contract:
        assert _applicability(record, capture) == []
    _run_test_git(git, "-C", str(repository), "rm", "--cached", "tool.py")
    (repository / ".git/info/exclude").write_text("tool.py\n")
    changed = _scope_data(git, repository, "worktree", None, ())
    target = source_snapshot(changed)
    assert origin.repository_path_fingerprints == target.repository_path_fingerprints
    assert origin.captured_scope_paths == target.captured_scope_paths
    assert origin.captured_worktree_fingerprint == target.captured_worktree_fingerprint
    assert origin.repository_selection_paths != target.repository_selection_paths
    assert not record.historical_source_gate(target)
    if contract:
        assert [item["reason_code"] for item in _applicability(record, changed)] == ["validation-selection-changed"]


@pytest.mark.parametrize("change", ["stage", "branch", "commit"])
def test_standard_source_only_record_survives_metadata_handoff_without_rerunning(tmp_path: Path, change: str) -> None:
    lifecycle, entry, capture, git, repository, metadata = _handoff(tmp_path, dependencies=[])
    record = ValidationRecord.from_raw(metadata["normalized_record"])
    assert record.payload.status == ValidationStatus.PASSED
    assert record.source_inputs is not None
    assert record.source_inputs.git_tree_id == capture["repository_git_tree_id"]
    saved = {key: Path(entry[key]).read_bytes() for key in ("artifact_path", "metadata_path", "worker_payload_path")}
    if change == "branch":
        _run_test_git(git, "-C", str(repository), "checkout", "-b", "fix/handoff")
    elif change == "commit":
        _run_test_git(git, "-C", str(repository), "commit", "--allow-empty", "-m", "Authorized context change")
    else:
        (repository / "tool.py").write_text("value = 2\n")
        _run_test_git(git, "-C", str(repository), "add", "tool.py")
        (repository / "tool.py").write_text("value = 1\n")
    current = _scope_data(git, repository, "baseline", None, ())
    result = runtime.resume_after_external_metadata(
        {
            **lifecycle,
            "previous_capture": capture,
            "new_capture": current,
            "artifact_store": str(tmp_path / "continued"),
            "git_context_authorization": "Observe the authorized commit or rebase.",
        }
    )
    assert entry["node_id"] in result["preserved_node_ids"]
    assert current["repository_git_tree_id"] == capture["repository_git_tree_id"]
    assert {key: Path(entry[key]).read_bytes() for key in saved} == saved
    verified = runtime._load_evidence_source({key: entry[key] for key in ("artifact_path", "metadata_path")}, require_normalized=True)
    assert isinstance(verified, VerifiedValidationRecord)
    assert not runtime._metadata_evidence_blockers(result["lifecycle_input"], [verified])
    ready = runtime.next_ready_nodes(
        {**result["lifecycle_input"], "current_source_state": result["current_source_state"]},
        journal_events=runtime.read_execution_journal(
            Path(result["journal_path"]), plan=runtime._graph_plan(result["lifecycle_input"]["plan"]), source_state=tuple(lifecycle["source_state"])
        )[0],
        dispatch_set=json.loads(Path(result["dispatches_path"]).read_bytes()),
    )
    assert entry["node_id"] not in {item["node_id"] for item in ready["ready_dispatches"]}
    if change == "stage":
        journal = Path(result["journal_path"])
        before = journal.read_bytes()
        _run_test_git(git, "-C", str(repository), "add", "tool.py")
        with pytest.raises(ValueError, match="index changed"):
            runtime.append_journal_event(journal, result["lifecycle_input"], runtime.JournalEventRequest(ready["ready_node_ids"][0], "in-flight"))
        assert journal.read_bytes() == before


def test_return_to_original_index_rechecks_preserved_early_pass(tmp_path: Path) -> None:
    log = tmp_path / "logs" / "ci.log"
    log.parent.mkdir()
    log.write_bytes(b"passed")
    lifecycle, entry, capture, git, repository, _metadata = _handoff(tmp_path, dependencies=[], contract=False, early_log=log)
    node = entry["node_id"]
    tool = repository / "tool.py"
    tool.write_text("value = 2\n")
    _run_test_git(git, "-C", str(repository), "add", "tool.py")
    tool.write_text("value = 1\n")
    staged = _scope_data(git, repository, "baseline", None, ())
    request = {**lifecycle, "previous_capture": capture, "new_capture": staged, "artifact_store": str(tmp_path / "first")}
    first = runtime.resume_after_external_metadata(request)
    (action,) = first["validation_recovery"]
    assert (action["node_id"], action["kind"], action["scheduling_gate"]) == (entry["node_id"], "continue-review", "historical-source-pass")
    rerun = runtime.resume_after_external_metadata({**request, "require_current_validation": True, "artifact_store": str(tmp_path / "fresh")})
    (recheck,) = rerun["validation_recovery"]
    (archive,) = rerun["validation_log_archives"]
    assert (recheck["node_id"], recheck["kind"], recheck["automatic_retry"]) == (entry["node_id"], "revalidate", False)
    assert archive["node_id"] == recheck["node_id"]
    assert Path(archive["path"]).read_bytes() == log.read_bytes()

    _run_test_git(git, "-C", str(repository), "add", "tool.py")
    restored = runtime.resume_after_external_metadata(
        {
            **first["lifecycle_input"],
            "previous_capture": staged,
            "new_capture": _scope_data(git, repository, "baseline", None, ()),
            "journal_path": first["journal_path"],
            "dispatches_path": first["dispatches_path"],
            "artifact_store": str(tmp_path / "restored"),
        }
    )
    assert restored["current_source_state"] == lifecycle["source_state"]
    journal = Path(restored["journal_path"])
    document = {**restored["lifecycle_input"], "current_source_state": restored["current_source_state"]}
    plan = runtime._graph_plan(document["plan"])
    events = runtime.read_execution_journal(journal, plan=plan, source_state=tuple(document["source_state"]))[0]
    ready = runtime.next_ready_nodes(document, journal_events=events, dispatch_set=restored["dispatch_set"])
    assert ready["ready_node_ids"]
    assert any("validation-contract-unavailable" in blocker for blocker in ready["blockers"])
    original = journal.read_bytes()
    log.write_bytes(b"rotated")
    held = runtime.next_ready_nodes(document, journal_events=events, dispatch_set=restored["dispatch_set"])
    assert not held["ready_node_ids"]
    audit = next(item["node_id"] for item in held["waiting"] if node in item.get("pre_review_validation_blockers", []))
    with pytest.raises(ValueError, match="pre-review validation has not passed"):
        runtime.append_journal_event(journal, document, runtime.JournalEventRequest(audit, "in-flight"))
    assert journal.read_bytes() == original


def test_declared_git_input_is_compared_with_the_current_context(tmp_path: Path) -> None:
    lifecycle, entry, capture, git, repository, _metadata = _handoff(tmp_path, dependencies=[{"kind": "head", "reason": "The recipe checks HEAD."}])
    _run_test_git(git, "-C", str(repository), "commit", "--allow-empty", "-m", "New HEAD")
    current = _scope_data(git, repository, "baseline", None, ())
    result = runtime.resume_after_external_metadata(
        {
            **lifecycle,
            "previous_capture": capture,
            "new_capture": current,
            "artifact_store": str(tmp_path / "continued"),
            "git_context_authorization": "Observe the authorized commit or rebase.",
        }
    )
    assert entry["node_id"] not in result["preserved_node_ids"]


@pytest.fixture(scope="module")
def compiled_metadata(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, bytes]:
    """Compile one real handoff and let each parser case decode its own copy."""
    _lifecycle, entry, _capture, _git, _repository, _metadata = _handoff(tmp_path_factory.mktemp("handoff"), dependencies=[])
    path = Path(entry["metadata_path"])
    return path, path.read_bytes()


@pytest.mark.parametrize(
    ("field", "value", "diagnostic"),
    [
        ("status", "unknown", "status: unknown value"),
        ("command_identity_digest", "wrong", "command_digest must be a SHA-256 digest"),
        ("observed_source_state", [], "source_state requires three fingerprints"),
        ("git_dependencies", [{}], r"git_dependencies\[0\]\.kind: missing required field"),
        ("executions", [{}], r"executions\[0\].*missing required field"),
    ],
)
def test_reader_rejects_malformed_standard_record_before_using_it(compiled_metadata: tuple[Path, bytes], field: str, value: object, diagnostic: str) -> None:
    path, before = compiled_metadata
    record = json.loads(before)["normalized_record"]
    with pytest.raises(ValueError, match=diagnostic):
        ValidationRecord.from_raw({**record, field: value})
    assert path.read_bytes() == before


def test_parsed_record_is_immutable_and_replacements_preserve_invariants(compiled_metadata: tuple[Path, bytes]) -> None:
    _path, before = compiled_metadata
    record = ValidationRecord.from_raw(json.loads(before)["normalized_record"])
    field = "status"
    with pytest.raises(FrozenInstanceError):
        setattr(record.payload, field, ValidationStatus.FAILED)
    with pytest.raises(ValueError, match="failed execution"):
        replace(record.payload, status=ValidationStatus.FAILED)
    with pytest.raises(TypeError, match="immutable tuple"):
        replace(record.payload, executions=list(record.payload.executions))
    with pytest.raises(TypeError, match="boolean"):
        replace(record, doi_lookup_complete="false")
    artifact = runtime.ArtifactIdentity("run.log", record.artifact_digest, "content-sha256-v1", "log", "ignored")
    with pytest.raises(ValueError, match="artifact ID"):
        replace(artifact, artifact_id=42)


@pytest.mark.parametrize(
    ("invalid", "diagnostic"),
    [
        ("git-command", "source-only validation cannot execute an unclassified Git command"),
        ("unknown-dependency", r"git_dependencies\[0\]\.kind: unknown value"),
        ("contradictory-result", "failed validation requires a failed execution"),
        ("null-dependencies", "git_dependencies: observed null"),
        ("command", "exact dispatched commands and working directories"),
        ("working_directory", "exact dispatched commands and working directories"),
        ("executor", "requires a concrete executor"),
        ("evidence", "requires concrete evidence"),
        ("multiline-executor", "single line"),
        ("multiline-evidence", "single line"),
        ("reported-root", "reported artifacts must match permitted roots"),
        ("reused", "status: unknown value 'reused'"),
    ],
)
def test_invalid_validation_is_rejected_before_payload_publication(tmp_path: Path, invalid: str, diagnostic: str) -> None:
    _git, _repository, _template, capture, plan = _baseline_mutation_fixture(tmp_path)
    _lifecycle, entries, _dispatches = _materialize(tmp_path, capture, plan)
    entry = next(item for item in entries["dispatches"] if item["result_contract"] == "compact-validation")
    payload = _execution_payload(entry, "passed", 0, "1s")
    if invalid == "git-command":
        payload["git_dependencies"] = []
        payload["executions"][0]["command"] = "git diff --cached --exit-code"
    elif invalid == "unknown-dependency":
        payload["git_dependencies"] = [{"kind": "unknown", "reason": "unsupported"}]
    elif invalid == "contradictory-result":
        payload.update(status="failed", git_dependencies=[])
    elif invalid == "null-dependencies":
        payload["git_dependencies"] = None
    elif invalid.startswith("multiline-"):
        payload["executions"][0][invalid.removeprefix("multiline-")] = "first\n  - Evidence: second"
    elif invalid == "reused":
        payload.update(status="reused", executions=[])
    elif invalid == "reported-root":
        payload["artifacts"] = [
            {
                "path": "unknown-root",
                "kind": "log",
                "repository_status": "outside-repository",
                "artifact_digest": "sha256:" + "0" * 64,
                "artifact_digest_mode": "content-sha256-v1",
            }
        ]
    else:
        payload["executions"][0][invalid] = "none" if invalid in {"executor", "evidence"} else "incorrect"
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())

    def payload_files() -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in Path(entry["worker_payload_path"]).parent.iterdir() if path.is_file()}

    before = payload_files()
    with pytest.raises(ValueError, match=diagnostic):
        runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    assert payload_files() == before
    for key in ("worker_payload_path", "metadata_path", "artifact_path"):
        assert not Path(entry[key]).exists()


def test_another_reviewers_requirement_binds_to_the_existing_exact_execution(tmp_path: Path) -> None:
    lifecycle, entry, _capture, _git, _repository, metadata = _handoff(tmp_path, dependencies=[])
    plan = runtime._graph_plan(lifecycle["plan"])
    unit = next(item for item in plan.coalesced_validation_units if item.node_id == entry["node_id"])
    requirement = {
        "requirement_id": "second-reviewer-same-check",
        "planned_validation_digest": runtime._planned_validation_digest(unit),
        "owner": "review-validator",
        "reason": "Verify the same dispatched execution contract.",
        "expected_evidence": "Existing standard validation evidence passes.",
    }
    audit = {"status": "no-findings", "evidence_id": "review:second", "validation_requirements": [requirement]}
    report = runtime._validation_reconciliation(plan, [audit, metadata["normalized_record"]])
    assert report["blockers"] == []
    assert report["requirements"][0]["validation_unit_id"] == unit.node_id
    assert report["requirements"][0]["resolution"] == "planned"
    requirement["planned_validation_digest"] = runtime._planned_validation_digest(replace(unit, environment="another toolchain"))
    assert runtime._validation_reconciliation(plan, [audit])["requirements"][0]["resolution"] == "requires-expansion"


@pytest.mark.parametrize("reference", ["new-obligation", "digest"])
def test_origin_binding_preserves_exact_validation_identity_and_immutable_requirement(tmp_path: Path, reference: str) -> None:
    lifecycle, entry, _capture, _git, _repository, _metadata = _handoff(tmp_path, dependencies=[])
    plan = runtime._graph_plan(lifecycle["plan"])
    unit = next(item for item in plan.coalesced_validation_units if item.node_id == entry["node_id"])
    requirement: dict[str, Any] = {
        "requirement_id": "reviewer-local-name",
        "owner": "review-validator",
        "reason": "This origin requests the exact existing execution.",
        "expected_evidence": "Source-bound successful validation.",
    }
    if reference == "new-obligation":
        requirement.update(
            commands=list(unit.commands), working_directory=unit.working_directories[0], environment=unit.environment, dependency_policy=unit.dependency_policy
        )
    else:
        requirement["planned_validation_digest"] = runtime._planned_validation_digest(unit)
    original = json.dumps(requirement, sort_keys=True)
    binding = ValidationRequirementBinding(
        "review:second", requirement["requirement_id"], runtime.digest_bytes(runtime.canonical_json(requirement).encode()), unit.requirement_ids[0]
    )
    bound_plan = replace(plan, validation_requirement_bindings=(binding,))
    audit = {"status": "no-findings", "evidence_id": "review:second", "validation_requirements": [requirement]}
    report = runtime._validation_reconciliation(bound_plan, [audit])
    assert report["blockers"] == []
    row = report["requirements"][0]
    assert row["originating_evidence_id"] == binding.originating_evidence_id
    assert row["requirement_id"] == requirement["requirement_id"]
    assert row["requirement_digest"] == binding.requirement_digest
    assert row["planned_requirement_id"] == unit.requirement_ids[0]
    assert row["validation_unit_id"] == unit.node_id
    assert row["requirement"] == requirement
    assert json.dumps(requirement, sort_keys=True) == original
    changed_unit = replace(unit, environment="A different environment")
    changed_plan = replace(bound_plan, coalesced_validation_units=(changed_unit,))
    assert runtime._validation_reconciliation(changed_plan, [audit])["requirements"][0]["resolution"] == "identity-conflict"
    if reference == "new-obligation":
        altered = {**requirement, "reason": "Changed authoritative obligation"}
        altered_audit = {**audit, "validation_requirements": [altered]}
        assert runtime._validation_reconciliation(bound_plan, [altered_audit])["requirements"][0]["resolution"] == "requires-expansion"
        assert (
            runtime._validation_reconciliation(bound_plan, [{**audit, "evidence_id": "review:another-origin"}])["requirements"][0]["resolution"]
            == "requires-expansion"
        )


def _verified(entry: dict[str, Any]) -> VerifiedValidationRecord:
    """Load the worker's artifact and sidecar through the validation evidence verifier."""
    return runtime.load_validation_record(metadata_path=Path(entry["metadata_path"]), artifact_path=Path(entry["artifact_path"]))


def _applicability(record: VerifiedValidationRecord, capture: dict[str, Any], **unit_changes: Any) -> list[dict[str, str]]:
    """Compute reuse objections after applying the supplied changes to the validation unit."""
    return record.applicability_reasons(
        source_snapshot(capture),
        current_unit=replace(record.expectation.validation_unit, **unit_changes),
        observe_artifact=lambda artifact: (artifact.digest, artifact.digest_mode),
    )


@pytest.mark.parametrize("prefixes", [None, ["tool.py", "fixtures"]])
def test_default_tree_and_explicit_input_selection_handle_irrelevant_edits_and_new_files(tmp_path: Path, prefixes: list[str] | None) -> None:
    _lifecycle, entry, _capture, git, repository, _metadata = _handoff(tmp_path, prefixes=prefixes)
    record = _verified(entry)
    (repository / "LICENSE").write_text("unrelated document edit")
    target = _scope_data(git, repository, "baseline", None, ())
    assert bool(_applicability(record, target)) == (prefixes is None)
    (repository / "unrelated-link").symlink_to("LICENSE")
    assert bool(_applicability(record, _scope_data(git, repository, "baseline", None, ()))) == (prefixes is None)
    (repository / "fixtures").mkdir()
    (repository / "fixtures" / "new.txt").write_text("new selected input")
    assert _applicability(record, _scope_data(git, repository, "baseline", None, ()))[0]["reason_code"] == "validation-inputs-changed"
    (repository / "fixtures" / "new.txt").unlink()
    (repository / "tool.py").unlink()
    assert _applicability(record, _scope_data(git, repository, "baseline", None, ()))


@pytest.mark.parametrize("kind", ["source", "infrastructure", "timeout", "inconclusive"])
def test_failed_results_retain_negative_status_and_only_source_failures_survive_handoff(tmp_path: Path, kind: str) -> None:
    lifecycle, entry, capture, git, repository, _metadata = _handoff(tmp_path, result="failed", failure_kind=kind)
    record = _verified(entry)
    original = Path(entry["metadata_path"]).read_bytes()
    _run_test_git(git, "-C", str(repository), "switch", "-c", "fix/failed-evidence")
    current = _scope_data(git, repository, "baseline", None, ())
    continued = runtime.resume_after_external_metadata(
        {**lifecycle, "previous_capture": capture, "new_capture": current, "artifact_store": str(tmp_path / "continued")}
    )
    assert (entry["node_id"] in continued["preserved_node_ids"]) == (kind == "source")
    assert Path(entry["metadata_path"]).read_bytes() == original
    assert record.record.payload.status == ValidationStatus.FAILED
    if kind == "source":
        report = runtime.report_delivery(
            {
                **continued["lifecycle_input"],
                "current_source_state": continued["current_source_state"],
                "sources": [{key: entry[key] for key in ("artifact_path", "metadata_path")}],
            }
        )
        assert report["repository_readiness"] == "blocked"
        assert report["validation"][0]["status"] == "failed"


@pytest.mark.parametrize("change", ["contract", "recipe", "environment", "command"])
def test_contract_recipe_or_execution_changes_invalidate_a_narrow_binding(tmp_path: Path, change: str) -> None:
    _lifecycle, entry, _capture, git, repository, _metadata = _handoff(tmp_path, prefixes=["fixtures"])
    record = _verified(entry)
    changes = {}
    if change == "contract":
        path = repository / "review-validation-contracts.json"
        data = json.loads(path.read_text())
        data["contracts"][0]["rationale"] = "A changed contract"
        path.write_text(json.dumps(data))
    elif change == "recipe":
        (repository / "tool.py").write_text("new implementation")
    elif change == "environment":
        changes["environment"] = "a different toolchain"
    else:
        changes["commands"] = ("another command",)
    assert _applicability(record, _scope_data(git, repository, "baseline", None, ()), **changes)
    # A new incoming agent can still verify immutable historical evidence.
    assert _verified(entry).record == record.record


def test_worker_empty_dependencies_do_not_authorize_reuse_of_an_unknown_command(tmp_path: Path) -> None:
    _lifecycle, entry, capture, _git, _repository, _metadata = _handoff(tmp_path, dependencies=[], contract=False)
    assert _applicability(_verified(entry), capture)[0]["reason_code"] == "validation-contract-unavailable"


@pytest.mark.parametrize("change", ["source", "instructions", "git-dependency", "failure", "undeclared-dependencies"])
def test_historical_gate_never_waives_changed_or_unproven_validation_inputs(tmp_path: Path, change: str) -> None:
    dependencies = [{"kind": "index", "reason": "The check examines staging."}] if change == "git-dependency" else []
    _lifecycle, entry, capture, git, repository, _metadata = _handoff(
        tmp_path,
        dependencies=None if change == "undeclared-dependencies" else dependencies,
        contract=False,
        result="failed" if change == "failure" else "passed",
        instructions=change == "instructions",
    )
    if change in {"source", "instructions"}:
        path = "tool.py" if change == "source" else "AGENTS.md"
        assert path in capture["captured_scope_paths"]
        (repository / path).write_text("Changed review input\n")
    verified = _verified(entry)
    assert not verified.historical_source_gate(source_snapshot(_scope_data(git, repository, "baseline", None, ())))
    if change == "git-dependency":
        report = verified.to_document()
        report["git_dependencies"] = []
        with pytest.raises(ValueError, match="canonical worker payload"):
            replace(verified, report_json=json.dumps(report))


def test_accepted_journal_collection_loads_each_incoming_record_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lifecycle, entry, _capture, _git, _repository, _metadata = _handoff(tmp_path)
    plan = runtime._graph_plan(lifecycle["plan"])
    state = tuple(lifecycle["source_state"])
    dispatches = runtime._dispatches_by_node(json.loads(Path(lifecycle["dispatches_path"]).read_bytes()), plan=plan, source_state=state)
    events = runtime.read_execution_journal(Path(lifecycle["journal_path"]), plan=plan, source_state=state)[0]
    original = runtime._load_evidence_source
    reads = []

    def counted(*args: Any, **kwargs: Any) -> Any:
        """Record each evidence load before delegating to the actual reader."""
        reads.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(runtime, "_load_evidence_source", counted)
    journal = runtime._accepted_journal_sources(plan, state, events, dispatches)
    assert set(journal.sources) == {entry["node_id"]}
    assert len(reads) == 1
    assert isinstance(journal.records[0], VerifiedValidationRecord)


def test_loader_binds_semantics_to_sealed_worker_bytes_even_if_their_digest_is_relabelled(tmp_path: Path) -> None:
    _lifecycle, entry, _capture, _git, _repository, metadata = _handoff(tmp_path)
    native = Path(entry["artifact_path"]).read_bytes()
    sealed = Path(metadata["worker_payload_path"])
    payload = json.loads(sealed.read_bytes())
    payload["executions"][0]["evidence"] = "changed worker observations"
    content = json.dumps(payload).encode()
    sealed.chmod(0o600)
    sealed.write_bytes(content)
    metadata["worker_payload_digest"] = runtime.digest_bytes(content)
    metadata["worker_payload_byte_count"] = len(content)
    Path(entry["metadata_path"]).chmod(0o600)
    Path(entry["metadata_path"]).write_text(json.dumps(metadata))
    with pytest.raises(ValueError, match="differs from sealed worker bytes"):
        _verified(entry)
    assert Path(entry["artifact_path"]).read_bytes() == native


def test_loader_rejects_a_valid_registry_contract_for_a_different_execution(tmp_path: Path) -> None:
    _lifecycle, entry, _capture, _git, _repository, metadata = _handoff(tmp_path)
    binding = metadata["normalized_record"]["contract_binding"]
    registry = json.loads(binding["registry_content"])
    binding["contract"] = registry["contracts"][1]
    path = Path(entry["metadata_path"])
    path.chmod(0o600)
    path.write_text(json.dumps(metadata))
    with pytest.raises(ValueError, match="does not match its dispatched execution"):
        _verified(entry)


def test_structured_execution_has_no_git_command_to_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    operation = "sha256:" + "a" * 64

    def reject_parse(_command: str) -> bool:
        pytest.fail("structured execution entered the shell classifier")

    monkeypatch.setattr("review_graph_validation._command_requires_git_declaration", reject_parse)
    payload = _source_only_payload(operation)
    assert ValidationPayload.from_raw(payload).executions[0].command == operation
    payload["git_dependencies"] = [{"kind": "head", "command": operation, "reason": "Cannot attribute a Git command to a DOI plan"}]
    with pytest.raises(ValueError, match="unknown executed command"):
        ValidationPayload.from_raw(payload)
