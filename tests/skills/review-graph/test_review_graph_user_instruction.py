"""Installed user guidance stays bound through frozen dispatch, compilation and evidence reuse."""

import json
import shlex
import subprocess
from pathlib import Path

import pytest
import review_graph_runtime as runtime
import review_graph_user_instruction as user_instruction
from capture_scope import _scope_data
from review_graph_plan import DEFAULT_SKILL_ROOT
from review_graph_reuse import AuditReuseTransition, ReuseInputError, source_snapshot, verify_reuse_inputs
from review_graph_runtime import _audit_input_identity
from test_support_review_graph_evidence import _compact_audit_payload
from test_support_review_graph_sessions import _cli, _compile, _fixture


def test_focused_override_keeps_global_and_discovered_instructions_in_frozen_view(tmp_path: Path) -> None:
    capture, choices = _fixture(tmp_path)
    repo = Path(capture["repository_root"])
    installed = tmp_path / "AGENTS.md"
    ancestor = repo / Path(capture["requested_paths"][0]).parts[0] / "AGENTS.md"
    guide = repo / "guide.md"
    common = repo / "common.md"
    focused = repo / "rust.md"
    for path in (installed, ancestor, guide, common, focused):
        path.write_text(f"Required guidance from {path.name}\n")
    capture = _scope_data("git", repo, "branch", capture["merge_base"], capture["requested_paths"])
    choices["instruction_paths"] = ["AGENTS.md", guide.name, common.name]
    override = next(item for item in choices["routing_overrides"] if item["catalog_id"] == "rust.build")
    override["instruction_paths"] = [common.name, focused.name]
    capture_file, config, bundle, dispatches = (tmp_path / name for name in ("capture.json", "starter.json", "bootstrap.json", "dispatches.json"))
    capture_file.write_text(json.dumps(capture))
    config.write_text(json.dumps(choices))
    bootstrap = DEFAULT_SKILL_ROOT / "review-graph/scripts/review_graph_bootstrap.py"
    _cli(bootstrap, "--capture", str(capture_file), "--starter-config", str(config), "--output", str(bundle), "--user-instruction", str(installed))
    frozen = Path(json.loads(bundle.read_bytes())["runtime_snapshot"]["path"]).parent
    _cli(frozen / "skills/review-graph/scripts/review_graph_runtime.py", "materialize-dispatches", "--input", str(bundle), "--output", str(dispatches))
    entries = json.loads(dispatches.read_bytes())["dispatches"]
    audit = next(entry for entry in entries if str(focused) in entry["dispatch"]["instruction_paths"])
    view = json.loads(Path(audit["worker_execution_path"]).read_bytes())["dispatch"]
    expected = sorted(map(str, (installed, repo / "AGENTS.md", ancestor, guide, common, focused)))
    assert view["instruction_paths"] == expected
    context = view["instruction_context"]
    assert context["chunk_counts"] == [{"path": path, "chunk_count": 1} for path in expected]
    guide.write_text("Revised global policy.\n")
    with pytest.raises(subprocess.CalledProcessError) as stale:
        subprocess.run([*context["read_command"], "--path", str(guide), "--chunk", "0"], capture_output=True, check=True, timeout=60)  # noqa: S603
    assert b"required instruction identity changed" in stale.value.stderr
    with pytest.raises(subprocess.CalledProcessError) as unpublished:
        _cli(
            frozen / "skills/review-graph/scripts/review_graph_runtime.py",
            "publish-worker-payload",
            "--input",
            audit["worker_payload_contract_path"],
            stdin=json.dumps(_compact_audit_payload(audit)).encode(),
        )
    assert b"audit instructions changed since materialization" in unpublished.value.stderr


def test_installed_instruction_is_listed_once_when_also_discovered_as_an_ancestor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = tmp_path / "repository"
    nested = repository / "src"
    nested.mkdir(parents=True)
    shared = nested / "AGENTS.md"
    shared.write_text("Shared guidance.\n")
    repository_guidance = repository / "AGENTS.md"
    repository_guidance.write_bytes(shared.read_bytes())
    installed = tmp_path / "AGENTS.md"
    installed.symlink_to(shared)
    binding = user_instruction.capture_user_instruction(installed)
    monkeypatch.setattr(runtime, "frozen_user_instruction", lambda: binding)

    paths = runtime._applicable_instruction_paths(repository, ("src/module.py",), (str(shared),))
    assert paths == tuple(sorted((str(installed), str(repository_guidance))))


def test_absolute_instruction_link_preserves_raw_spelling_and_checks_file_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "source.md"
    source.write_bytes(b"Shared instructions\n")
    installed = tmp_path / "AGENTS.md"
    installed.symlink_to(source)
    resolved = tmp_path / "resolved.md"
    resolved.hardlink_to(source)
    # Model two OS spellings of the same file while keeping real filesystem identities.
    original_resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: resolved if self == installed else original_resolve(self, strict=strict))

    binding = user_instruction.capture_user_instruction(installed)
    assert binding["resolved_path"] == str(resolved)
    assert binding["symlinks"] == [[str(installed), str(installed.readlink())]]

    resolved.unlink()
    resolved.write_bytes(source.read_bytes())
    with pytest.raises(ValueError, match="user instruction target changed"):
        user_instruction.capture_user_instruction(installed)


@pytest.mark.parametrize("installed_name", [".agents", "$guidance"])
def test_installed_instruction_in_frozen_branch_review(  # noqa: PLR0915 - exercise one frozen run through reuse.
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installed_name: str
) -> None:
    capture, choices = _fixture(tmp_path)
    installed = tmp_path / installed_name
    installed.mkdir()
    skills = installed / "skills"
    skills.symlink_to(DEFAULT_SKILL_ROOT, target_is_directory=True)
    source = tmp_path / "dotfiles" / "AGENTS.md"
    source.parent.mkdir()
    original = b"Read the shared guidance.\r\n"
    source.write_bytes(original)
    link = installed / "AGENTS.md"
    link.symlink_to(Path("..") / "dotfiles" / "AGENTS.md")
    choices["instruction_paths"].append(str(source))
    capture_file, config, bundle = (tmp_path / name for name in ("capture.json", "starter.json", "bootstrap.json"))
    capture_file.write_text(json.dumps(capture))
    config.write_text(json.dumps(choices))
    bootstrap = skills / "review-graph/scripts/review_graph_bootstrap.py"
    args = ["--capture", str(capture_file), "--starter-config", str(config), "--output", str(bundle), "--skill-root", str(skills)]
    _cli(bootstrap, *args, "--user-instruction", str(link))
    frozen = Path(json.loads(bundle.read_bytes())["runtime_snapshot"]["path"]).parent
    runtime = frozen / "skills/review-graph/scripts/review_graph_runtime.py"
    dispatches = tmp_path / "dispatches.json"
    _cli(runtime, "materialize-dispatches", "--input", str(bundle), "--output", str(dispatches))
    entries = json.loads(dispatches.read_bytes())["dispatches"]
    repo = Path(capture["repository_root"])
    for entry in entries:
        assert {str(link), str(repo / "AGENTS.md")} <= set(entry["dispatch"]["instruction_paths"])
    audit = next(entry for entry in entries if entry["dispatch"]["mode"] == "audit")
    context = audit["dispatch"]["instruction_context"]
    manifest = json.loads(Path(context["manifest"]["path"]).read_bytes())
    record = next(item for item in manifest["files"] if item["path"] == str(link))
    assert Path(record["snapshot_path"]).read_bytes() == original
    assert record["resolved_path"] == str(source)
    assert record["symlinks"] == [[str(link), str(link.readlink())]]
    reads = [[*context["read_command"], "--path", str(link), "--chunk", "0"], ["cat", str(link)], ["cat", str(source)]]
    for argv in reads:
        observed = subprocess.run(argv, capture_output=True, check=True, cwd=repo)  # noqa: S603 - fixture-only bound reader and paths.
        assert observed.stdout == original
    commands = tuple(shlex.join(argv) for argv in reads)
    payload = _compact_audit_payload(audit, commands=commands)
    published = _cli(runtime, "publish-worker-payload", "--input", audit["worker_payload_contract_path"], stdin=json.dumps(payload).encode())
    assert json.loads(published.stdout)["reuse_eligibility"]["blocker_count"] == 0
    _compile(runtime, bundle, dispatches, tmp_path / "journal.jsonl", audit, str(capture_file), str(capture_file), tmp_path / "compiled.json")
    metadata = json.loads(Path(audit["metadata_path"]).read_bytes())
    inputs = _audit_input_identity(metadata["expectation"]["audit_input_identity"])
    assert inputs is not None
    bindings = dict(inputs.runtime_inputs)
    assert {str(link), str(source)} <= bindings.keys()
    sibling = installed / "other.md"
    sibling.write_text("unbound")
    assert str(sibling) not in dict(audit["dispatch"]["runtime_input_digests"])
    choices["instruction_paths"].append(str(sibling))
    config.write_text(json.dumps(choices))
    with pytest.raises(subprocess.CalledProcessError) as denied:
        _cli(bootstrap, *args, "--user-instruction", str(link))
    assert b"outside repository and approved roots" in denied.value.stderr

    (repo / "unrelated.txt").write_text("new source outside the audit\n")
    before = source_snapshot(capture)
    after = source_snapshot(_scope_data("git", repo, "branch", capture["merge_base"], capture["requested_paths"]))
    transition = AuditReuseTransition(
        audit["node_id"],
        before.source_state,
        after.source_state,
        metadata["artifact_digest"],
        audit["artifact_path"],
        audit["metadata_path"],
        inputs.instruction_digests,
    )
    saved = json.loads((frozen / user_instruction.BINDING_FILE).read_bytes())
    monkeypatch.setattr(user_instruction, "frozen_user_instruction", lambda: saved)
    verify_reuse_inputs(before, after, inputs, transition)
    source.write_bytes(b"Changed obligations.\n")
    with pytest.raises(ReuseInputError):
        verify_reuse_inputs(before, after, inputs, transition)
    with pytest.raises(subprocess.CalledProcessError) as stale:
        _cli(runtime, "materialize-dispatches", "--input", str(bundle), "--output", str(dispatches))
    assert b"user instruction identity changed" in stale.value.stderr
    source.write_bytes(original)
    alternate = tmp_path / "another.md"
    alternate.write_bytes(original)
    link.unlink()
    link.symlink_to(alternate)
    with pytest.raises(ReuseInputError):
        verify_reuse_inputs(before, after, inputs, transition)
