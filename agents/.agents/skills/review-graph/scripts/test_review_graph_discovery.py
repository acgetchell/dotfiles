"""Real frozen operations retain their ledgers and prove bounded discovery reuse."""

import json
import shlex
import shutil
import subprocess
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from capture_scope import _scope_data
from review_graph_discovery import SourceDiscovery, bind_discovery, changed_discovery
from review_graph_eligibility import reuse_eligibility
from review_graph_read_provenance import bind_runtime_reads, verify_runtime_inputs
from review_graph_reads import bound_read_operands, source_read_operands
from review_graph_reuse import source_snapshot
from review_graph_runtime import compile_review
from test_support_review_graph_evidence import _compact_audit_payload
from test_support_review_graph_sessions import _cli, _frozen_run

type DiscoveryAudit = tuple[Path, dict[str, Any], dict[str, Any], str]


def _shell(command: str, repository: Path) -> bytes:
    """Return the bytes produced by running a discovery command in the fixture checkout."""
    shell = shutil.which("sh")
    assert shell is not None
    return subprocess.run([shell, "-c", command], cwd=repository, check=True, capture_output=True, timeout=60).stdout  # noqa: S603 - exact generated fixture commands.


def _instruction_commands(dispatch: dict[str, Any]) -> list[str]:
    """Construct one shell-quoted read command for every chunk in the instruction manifest."""
    context = dispatch["instruction_context"]
    assert [record["path"] for record in context["chunk_counts"]] == sorted(set(dispatch["instruction_paths"]))
    return [
        shlex.join([*context["read_command"], "--path", record["path"], "--chunk", str(index)])
        for record in context["chunk_counts"]
        for index in range(record["chunk_count"])
    ]


def _scanner_argv(dispatch: dict[str, Any]) -> list[str]:
    """Run the prescribed isolated scanner using only this worker's frozen resources."""
    language = dispatch["skill_id"].split("-")[0]
    script = next(path for path in dispatch["reference_paths"] if path.endswith(f"/scripts/embedded_{language}.py"))
    return [dispatch["source_discovery"]["command"][0], "-I", script, "--", *dispatch["owned_paths"]]


def _execute_audit_reads(audit: dict[str, Any], repository: Path, payload: dict[str, Any], *, scanning: bool) -> tuple[list[str], list[str], str]:
    """Run the actual instruction, discovery, optional scanner and capture commands."""
    dispatch = audit["dispatch"]
    execution = json.loads(Path(audit["worker_execution_path"]).read_bytes())["dispatch"]
    commands: list[str] = ["\n".join([*_instruction_commands(execution), dispatch["audit_observations"]["before"]["capture_command"]])]
    assert _shell(commands[0], repository).startswith((repository / "AGENTS.md").read_bytes())
    globs = ["line one\nline two", "*.py"]
    discovery = shlex.join([*dispatch["source_discovery"]["command"], "--path", ".", "--glob", globs[0], "--glob", globs[1]])
    observed = json.loads(_shell(discovery, repository))
    assert observed["selected_paths"] == ["tool.py"]
    commands.append(discovery)
    if scanning:
        scan = shlex.join(_scanner_argv(dispatch))
        assert _shell(scan, repository) == b""
        commands.append(scan)
    reads = shlex.join(["cat", "--", *([] if scanning else payload["files_inspected"]), *payload["nearby_contract_owners"]])
    commands.append(reads + "\n" + dispatch["audit_observations"]["after"]["capture_command"])
    _shell(commands[-1], repository)
    return commands, globs, discovery


@pytest.mark.parametrize(
    ("change", "skill"),
    [
        ("unrelated", "python-cli-review"),
        ("selected-path-added", "python-cli-review"),
        ("dependency", "python-cli-review"),
        ("unrelated", "python-style-hygiene"),
        ("dependency", "rust-style-hygiene"),
    ],
)
def test_frozen_discovery_publication_compilation_and_actual_reuse(tmp_path: Path, change: str, skill: str) -> None:
    scanning = skill.endswith("-style-hygiene")
    git, repository, bundle, dispatches, frozen, dispatch_path = _frozen_run(tmp_path, early=False, checkout="scanners" if scanning else "with-instructions")
    audit = next(entry for entry in dispatches["dispatches"] if entry["dispatch"].get("skill_id") == skill)
    dispatch = audit["dispatch"]
    payload = _compact_audit_payload(audit)
    commands, globs, discovery = _execute_audit_reads(audit, repository, payload, scanning=scanning)
    own = shlex.join(["cat", audit["worker_payload_path"]])
    publish = dispatch["worker_payload_persistence"]["publish_command"]
    payload["publication_inputs"] = [{"operation": "publish", "path": audit["worker_payload_path"]}]
    payload["commands_executed"] = [*commands, own]
    original_payload = json.dumps(payload).encode()
    Path(audit["worker_payload_path"]).write_bytes(original_payload)
    assert _shell(own, repository) == original_payload
    publication = json.loads(subprocess.run(publish, input=original_payload, check=True, capture_output=True, cwd=repository, timeout=60).stdout)  # noqa: S603 - fixture.
    assert publication["reuse_eligibility"]["status"] == "no-known-ledger-blockers"
    journal = tmp_path / "journal.jsonl"
    compiled = tmp_path / "compiled.json"
    _cli(
        frozen,
        "compile-node",
        "--input",
        str(tmp_path / "bootstrap.json"),
        "--dispatches",
        str(dispatch_path),
        "--journal",
        str(journal),
        "--node-id",
        audit["node_id"],
        "--before-capture",
        dispatch["audit_observations"]["before"]["capture_path"],
        "--after-capture",
        dispatch["audit_observations"]["after"]["capture_path"],
        "--output",
        str(compiled),
    )
    assert json.loads(compiled.read_bytes())["journal_event"]["status"] == "accepted"
    metadata = json.loads(Path(audit["metadata_path"]).read_bytes())
    assert metadata["normalized_record"]["commands_executed"] == payload["commands_executed"]
    assert metadata["expectation"]["audit_input_identity"]["source_discoveries"] == [{"paths": ["."], "globs": globs, "selected_paths": ["tool.py"]}]
    if scanning:
        identity = metadata["expectation"]["audit_input_identity"]
        assert set(dispatch["owned_paths"]) <= set(identity["command_read_paths"])
        assert _scanner_argv(dispatch)[2] in dict(identity["runtime_inputs"])
    protected = {Path(audit[key]): Path(audit[key]).read_bytes() for key in ("worker_payload_path", "artifact_path", "metadata_path")}
    changed = "new.py" if change == "selected-path-added" else "tool.py" if change == "dependency" else "state.rs"
    (repository / changed).write_text("value = 2\n" if changed.endswith(".py") else "pub fn state() { let value = 2; }\n")
    if change == "selected-path-added":
        # Give the added path its own existing owner so this tests discovery
        # invalidation, not an unrelated incomplete-routing failure.
        owner = next(item for item in bundle["planning_input"]["routing_overrides"] if item["catalog_id"] == "python.api-design")
        owner["review_surface"].append(changed)
    current = _scope_data(git, repository, "baseline", None, ())
    before, after = source_snapshot(bundle["capture"]), source_snapshot(current)
    assert changed_discovery(discovery, before, after) is (change == "selected-path-added")
    assert changed_discovery(discovery, after, before) is (change == "selected-path-added")
    request = {
        **bundle["lifecycle_input"],
        "previous_capture": bundle["capture"],
        "new_capture": current,
        "planning_template": bundle["planning_input"],
        "repair_epoch": 1,
        "changed_paths": [changed],
        "authorization_before": "review-and-fix",
        "authorization_after": "review-and-fix",
        "state_verification_command": bundle["materialization_input"]["state_verification_command"],
        "journal_path": str(journal),
        "dispatches_path": str(dispatch_path),
        "artifact_store": str(tmp_path / "repair"),
    }
    request_path, output = tmp_path / "request.json", tmp_path / "resumed.json"
    request_path.write_text(json.dumps(request))
    _cli(frozen, "advance-after-mutation", "--input", str(request_path), "--output", str(output))
    result = json.loads(output.read_bytes())
    assert (dispatch["evidence_id"] in result["reused_evidence_ids"]) is (change == "unrelated")
    assert all(path.read_bytes() == content for path, content in protected.items())


def test_frozen_style_scanners_report_generated_programs(tmp_path: Path) -> None:
    driver = r"""from processes import run_safe_command
def install(directory, name, source):
    program = directory / f"{name}.py"
    program.write_text(source)
    (directory / name).write_text(f'#!/bin/sh\nexec {sys.executable} {program} "$@"\n')
def exercise(root, value, enabled):
    install(root, "demo", "print(1)")
    unit = root / "sample.rs"
    unit.write_text(f'#[path = "{value}"] mod helper;')
    args = [str(unit), "--edition", "2024"]
    if enabled:
        args.extend(["--cfg", "extra"])
    run_safe_command("rustc", args, timeout=60)
"""
    _, repository, _, dispatches, _, _ = _frozen_run(tmp_path, early=False, checkout="scanners", driver=driver)
    for language, diagnostic in (
        ("python", "tool.py:7 -> tool.py:5 (generated launcher)"),
        ("rust", "tool.py:9 -> tool.py:13 (rustc): data can become Rust syntax"),
    ):
        entry = next(item for item in dispatches["dispatches"] if item["dispatch"].get("skill_id") == f"{language}-style-hygiene")
        dispatch = entry["dispatch"]
        _shell(dispatch["audit_observations"]["before"]["capture_command"], repository)
        argv = _scanner_argv(dispatch)
        result = subprocess.run(argv, cwd=repository, capture_output=True, text=True, check=False, timeout=60)  # noqa: S603 - frozen scanner only.
        assert result.returncode == 1, result.stderr
        assert diagnostic in result.stdout
        commands = (shlex.join(argv),)
        assert bind_runtime_reads(dispatch, _compact_audit_payload(entry, commands=commands)).commands == commands


def test_scanner_requires_exact_frozen_command_and_complete_captured_inputs(tmp_path: Path) -> None:
    _git, repository, _bundle, dispatches, _frozen, _path = _frozen_run(tmp_path, early=False, checkout="scanners")
    entry = next(item for item in dispatches["dispatches"] if item["dispatch"].get("skill_id") == "rust-style-hygiene")
    dispatch = entry["dispatch"]
    _shell(dispatch["audit_observations"]["before"]["capture_command"], repository)
    argv = _scanner_argv(dispatch)
    command = shlex.join(argv)
    assert set(argv[4:]) == {"state.rs", "tool.py"}
    assert source_read_operands(command) is None
    payload = _compact_audit_payload(entry, commands=(command,))
    bound = bind_runtime_reads(dispatch, payload)
    assert bound.commands == (command,)
    assert bound_read_operands(command, bound.commands) == tuple(argv[4:])
    copy = tmp_path / "embedded_rust.py"
    scanner = Path(argv[2])
    shutil.copyfile(scanner, copy)
    for altered in (
        shlex.join(["python", *argv[1:]]),
        shlex.join([argv[0], *argv[2:]]),
        shlex.join([*argv[:2], str(copy), *argv[3:]]),
        shlex.join(argv[:-1]),
        shlex.join([*argv, argv[-1]]),
        shlex.join([*argv, "../outside.py"]),
        command + " && true",
        "ENV=1 " + command,
    ):
        assert not bind_runtime_reads(dispatch, {**payload, "commands_executed": [altered]}).commands
    assert not bind_runtime_reads(dispatch, {**payload, "files_inspected": argv[4:-1]}).commands
    (repository / "tool.py").write_text("value = 2\n")
    assert not bind_runtime_reads(dispatch, payload).commands
    scanner.chmod(0o644)
    scanner.write_text("pass\n")
    with pytest.raises(ValueError, match="runtime read identity changed"):
        verify_runtime_inputs(bound.inputs, str(repository))
    with pytest.raises(ValueError, match="frozen runtime resource changed"):
        bind_runtime_reads(dispatch, payload)


def _prepare_audit(tmp_path: Path) -> DiscoveryAudit:
    """Prepare exact captures and bound commands without claiming an accepted audit."""
    _git, repository, _bundle, dispatches, _frozen, _path = _frozen_run(tmp_path, early=False, checkout="with-instructions")
    entry = next(item for item in dispatches["dispatches"] if item["dispatch"].get("skill_id") == "python-cli-review")
    dispatch = entry["dispatch"]
    _shell(dispatch["audit_observations"]["before"]["capture_command"], repository)
    command = shlex.join([*dispatch["source_discovery"]["command"], "--path", ".", "--glob", "*.py"])
    payload = _compact_audit_payload(entry)
    return repository, dispatch, payload, command


@pytest.fixture(scope="module")
def frozen_audit(tmp_path_factory: pytest.TempPathFactory) -> DiscoveryAudit:
    """Share the frozen checkout only among tests that read its evidence."""
    return _prepare_audit(tmp_path_factory.mktemp("discovery"))


@pytest.fixture
def discovered_audit(frozen_audit: DiscoveryAudit) -> DiscoveryAudit:
    """Give each case independent dispatch and payload data."""
    return deepcopy(frozen_audit)


@pytest.mark.parametrize(
    "suffix", [" --unknown yes", " --path", " && true", "; true", " | cat", "\npython -c 'pass'", " --glob '*.rs' --hidden", " --glob *.py"]
)
def test_unknown_or_compound_operations_remain_in_original_ledger(discovered_audit: DiscoveryAudit, suffix: str) -> None:
    repository, dispatch, payload, command = discovered_audit
    command += suffix
    payload["commands_executed"] = [command]
    bound = bind_runtime_reads(dispatch, payload)
    assert bound.commands == ()
    diagnostic = reuse_eligibility({**payload, "runtime_inputs": bound.inputs, "protocol_commands": bound.commands}, str(repository))
    assert diagnostic["reason_counts"] == {"unclassified-command": 1}
    assert diagnostic["blockers"][0]["command"] == command


@pytest.mark.parametrize(
    ("selector", "status"),
    [
        (("--path", "../outside"), "blocked"),
        (("--path", "tests//src"), "no-findings"),
        (("--path", "*.py"), "blocked"),
        (("--glob", r"bad\pattern"), "no-findings"),
        (("--glob", ""), "blocked"),
    ],
)
def test_failed_discovery_preserves_compilable_ledger(discovered_audit: DiscoveryAudit, selector: tuple[str, str], status: str) -> None:
    repository, dispatch, payload, successful = discovered_audit
    arguments = [*dispatch["source_discovery"]["command"], *selector]
    failed = shlex.join(arguments)
    result = subprocess.run(arguments, cwd=repository, check=False, capture_output=True, timeout=60)  # noqa: S603 - exact frozen fixture command with rejected selectors.
    assert result.returncode == 2, result.stderr
    assert b"source discovery" in result.stderr
    assert json.loads(_shell(successful, repository))["selected_paths"] == ["tool.py"]
    payload.update(status=status, limitations=["The first discovery selector was rejected."], commands_executed=[failed, successful])
    state = dispatch["source_state"]
    _content, metadata = compile_review({"dispatch": {**dispatch, "before_state": state, "after_state": state}, "payload": payload})
    record = metadata["normalized_record"]
    assert record["commands_executed"] == [failed, successful]
    assert record["protocol_commands"] == [successful]
    diagnostic = reuse_eligibility(record, str(repository))
    assert diagnostic["reason_counts"] == {"unclassified-command": 1}
    assert diagnostic["blockers"][0]["command"] == failed


def test_mixed_protocol_reads_preserve_hidden_external_dependencies(discovered_audit: DiscoveryAudit, tmp_path: Path) -> None:
    repository, dispatch, payload, command = discovered_audit
    outside = tmp_path / "unbound.txt"
    outside.write_text("external evidence\n")
    payload["commands_executed"] = [command + "\n" + shlex.join(["cat", str(outside)])]
    bound = bind_runtime_reads(dispatch, payload)
    diagnostic = reuse_eligibility({**payload, "runtime_inputs": bound.inputs, "protocol_commands": bound.commands}, str(repository))
    assert diagnostic["reason_counts"] == {"unbound-external-read": 1}
    assert diagnostic["blockers"][0]["path"] == str(outside)


def test_literal_field_lists_and_publication_are_node_bound(discovered_audit: DiscoveryAudit, tmp_path: Path) -> None:
    repository, dispatch, payload, _ = discovered_audit
    path = dispatch["protocol_input_paths"][0]
    publish = shlex.join(dispatch["worker_payload_persistence"]["publish_command"])
    payload["commands_executed"] = [publish]
    direct = bind_runtime_reads(dispatch, payload)
    assert direct.commands == (publish,)
    assert set(dispatch["protocol_input_paths"]) <= dict(direct.inputs).keys()
    queries = [".worker_payload_persistence, .provenance, .instructions", ".worker_prompt,.result_contract , .dispatch.worker_payload_persistence"]
    valid = [shlex.join(["jq", query, path]) for query in queries]
    bad = [shlex.join(["jq", ".a, .[$key]", path]), shlex.join(["jq", queries[0], str(tmp_path / "peer")]), publish + " && true"]
    bad.extend([f"jq .a.b.c.d.e.f.g.h.i {path}", f"jq -r .dispatch {path}", f"{valid[0]}\njq -r .dispatch {path}"])
    payload["commands_executed"] = [*valid, publish, *bad, "jq -r .dispatch data.json"]
    bound = bind_runtime_reads(dispatch, payload)
    assert bound.commands == (*valid, publish)
    diagnostic = reuse_eligibility({**payload, "protocol_commands": bound.commands, "runtime_inputs": bound.inputs}, str(repository))
    assert "Unsupported jq query" in diagnostic["blockers"][0]["reason"]
    assert "not bound" in diagnostic["blockers"][1]["reason"]
    assert [item["command"] for item in diagnostic["blockers"] if item["reason_code"] == "unclassified-command"] == bad
    submission = tmp_path / "submission.json"
    payload["publication_inputs"] = [{"operation": "publish", "path": str(submission)}]
    quoted = f"{publish} < '{submission}'"
    payload["commands_executed"] = [quoted, publish, quoted + " && true", publish + " < $FILE"]
    submission.write_bytes(json.dumps(payload).encode())
    assert bind_runtime_reads(dispatch, payload).commands == (quoted,)


def test_changed_bound_arguments_remain_unclassified(discovered_audit: DiscoveryAudit, tmp_path: Path) -> None:
    _repository, dispatch, payload, command = discovered_audit
    other = "/unbound/protocol.json"
    context = dispatch["instruction_context"]
    manifest_copy = tmp_path / "other-manifest.json"
    manifest_copy.write_bytes(Path(context["manifest"]["path"]).read_bytes())
    unrelated_read = _instruction_commands(dispatch)[0].replace(shlex.quote(context["manifest"]["path"]), shlex.quote(str(manifest_copy)))
    payload["commands_executed"] = [
        unrelated_read,
        command.replace(dispatch["source_discovery"]["capture_path"], other),
        command.replace(",".join(dispatch["source_state"]), "changed-state"),
        dispatch["audit_observations"]["before"]["capture_command"].replace(dispatch["audit_observations"]["before"]["capture_path"], other),
        shlex.join([*dispatch["worker_payload_persistence"]["publish_command"][:-1], other]),
        shlex.join([*dispatch["instruction_context"]["read_command"], "--path", other, "--chunk", "0"]),
    ]
    assert bind_runtime_reads(dispatch, payload).commands == ()


@pytest.mark.parametrize("artifact", ["capture", "receipt", "contract", "execution", "payload"])
def test_changed_protocol_artifacts_fail_binding(tmp_path: Path, artifact: str) -> None:
    _repository, dispatch, payload, command = _prepare_audit(tmp_path)
    observation = dispatch["audit_observations"]["before"]
    paths = {
        "capture": observation["capture_path"],
        "receipt": observation["receipt_path"],
        "contract": dispatch["worker_payload_persistence"]["input_path"],
        "execution": dispatch["protocol_input_paths"][1],
        "payload": dispatch["worker_payload_path"],
    }
    path = Path(paths[artifact])
    if artifact == "payload":
        path.write_text('{"status":"changed"}')
        payload["publication_inputs"] = [{"operation": "publish", "path": str(path)}]
    else:
        path.chmod(0o644)
        value = json.loads(path.read_bytes())
        value["capture_digest" if artifact == "receipt" else "repository_state_fingerprint" if artifact == "capture" else "tampered"] = "changed"
        path.write_text(json.dumps(value))
        payload["commands_executed"] = [observation["capture_command"] if artifact == "receipt" else command]
    with pytest.raises(ValueError, match=r"source snapshot|protocol.*differs"):
        bind_runtime_reads(dispatch, payload)


def test_discovery_empty_selection_and_literal_roots(discovered_audit: DiscoveryAudit) -> None:
    _repository, dispatch, _payload, _command = discovered_audit
    base = dispatch["source_discovery"]["command"]
    command = shlex.join([*base, "--path", "missing directory", "--glob", "*.py"])
    result = bind_discovery(command, dispatch)
    assert result is not None
    query, _binding = result
    assert query.selected_paths == ()
    capture = source_snapshot(json.loads(Path(dispatch["source_discovery"]["capture_path"]).read_bytes()))
    assert SourceDiscovery(("tool.py",), (), ()).select(capture) == ("tool.py",)
    for invalid in ("../outside", "/outside", "tests/../src", "tests//src", "*.py"):
        with pytest.raises(ValueError, match="canonical repository-relative"):
            SourceDiscovery((invalid,), (), ()).select(capture)
