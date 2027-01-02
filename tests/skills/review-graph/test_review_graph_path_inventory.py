"""Whole-repository path assessment stays distinct from specialist closure."""

import json
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import review_graph_files as graph_files
import review_graph_runtime as runtime
from capture_scope import _scope_data
from review_graph_bootstrap import main as bootstrap_main
from review_graph_files import publish_bytes_once
from review_graph_integrity import digest_bytes
from review_graph_path_inventory import captured_path_inventory
from review_graph_plan import plan_from_document
from review_graph_reuse import ExternalMetadataTransition, source_snapshot
from review_graph_starter import main as starter_main, prepare_release
from test_support_review_graph import ROUTING_CATALOG, SKILL_ROOT, _json_plan, _run_test_git, _sparse_plan, _sparse_plan_document
from test_support_review_graph_lifecycle import _baseline_planning_inputs
from test_support_review_graph_reuse import _audit_request

if TYPE_CHECKING:
    from typing import BinaryIO

FIXTURE = Path(__file__).parent / "fixtures" / "baseline_path_inventory.json"


def test_release_starter_rejects_ambiguous_capture_before_writing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    capture, output = tmp_path / "capture.json", tmp_path / "choices.json"
    capture.write_text('{"repository_root":"first","repository_root":"second"}', encoding="utf-8")
    assert starter_main(["baseline-release", "--capture", str(capture), "--artifact-root", str(tmp_path), "--output", str(output)]) == 2
    assert "duplicate field 'repository_root'" in capsys.readouterr().err
    assert not output.exists()


@pytest.fixture
def release_request(tmp_path: Path) -> tuple[list[str], Path, Path]:
    """Supply a valid capture and separate destinations for both starter outputs."""
    _, _, _, capture = _baseline_planning_inputs(tmp_path)
    source = tmp_path / "capture.json"
    source.write_text(json.dumps(capture), encoding="utf-8")
    root = tmp_path / "validation"
    root.mkdir()
    output = tmp_path / "release.json"
    args = ["baseline-release", "--capture", str(source), "--artifact-root", str(root), "--output", str(output)]
    return args, output, output.with_suffix(".discovery.json")


def test_release_starter_preflights_discovery(release_request: tuple[list[str], Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    args, output, discovery = release_request
    discovery.write_bytes(b"unrelated discovery")
    assert starter_main(args) == 2
    assert "non-identical starter output" in capsys.readouterr().err
    assert discovery.read_bytes() == b"unrelated discovery"
    assert not output.exists()


@pytest.mark.parametrize("in_place", [False, True])
def test_release_starter_preserves_concurrent_replacement(
    release_request: tuple[list[str], Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, in_place: bool
) -> None:
    args, output, discovery = release_request
    replacement = output.with_name("edited.json")
    replacement.write_bytes(b"edited choices")
    link = Path.hardlink_to

    def replace_choices(path: Path, target: Path) -> None:
        link(path, target)
        if path == discovery:
            if in_place:
                output.write_bytes(replacement.read_bytes())
            else:
                replacement.replace(output)

    monkeypatch.setattr(Path, "hardlink_to", replace_choices)
    assert starter_main(args) == 2
    assert "non-identical starter output" in capsys.readouterr().err
    assert output.read_bytes() == b"edited choices"
    assert not discovery.exists()


def test_rollback_preserves_edit_through_open_handle_after_hash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "choices.json"
    digest = graph_files._stream_digest

    def interrupt_publication() -> None:
        with publish_bytes_once(path, b"original", mode=0o600):
            editor = path.open("r+b")

            def save_after_hash(stream: BinaryIO) -> bytes:
                observed = digest(stream)
                monkeypatch.setattr(graph_files, "_stream_digest", digest)
                with editor:
                    editor.write(b"modified")
                    editor.flush()
                return observed

            monkeypatch.setattr(graph_files, "_stream_digest", save_after_hash)
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt) as caught:
        interrupt_publication()
    assert path.read_bytes() == b"modified"
    assert any("changed" in note for note in caught.value.__notes__)


def test_release_starter_reports_recovery_for_late_writes(
    release_request: tuple[list[str], Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    args, output, discovery = release_request
    link = Path.hardlink_to
    editors: list[BinaryIO] = []

    def fail_second_link(path: Path, target: Path) -> None:
        if path == discovery:
            editors.append(output.open("r+b"))
            msg = "discovery failed"
            raise OSError(msg)
        link(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "hardlink_to", fail_second_link)
        assert starter_main(args) == 2
    with editors[0] as editor:
        editor.write(b"late edit")
        editor.truncate()
    assert not output.exists()
    assert not discovery.exists()
    recovered = list(output.parent.rglob(".rollback-*/release.json"))
    assert [path.read_bytes() for path in recovered] == [b"late edit"]
    assert str(recovered[0]) in json.loads(capsys.readouterr().err)["message"]
    assert starter_main(args) == 0
    assert recovered[0].read_bytes() == b"late edit"


@pytest.mark.parametrize("moved", [False, True])
def test_rollback_destination_failure_protects_a_new_save(
    release_request: tuple[list[str], Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, moved: bool
) -> None:
    args, output, discovery = release_request
    rename = Path.rename
    link = Path.hardlink_to

    def fail_discovery(path: Path, target: Path) -> None:
        if path == discovery:
            msg = "discovery failed"
            raise OSError(msg)
        link(path, target)

    def fail_move(path: Path, target: Path) -> Path:
        if target.parent.parent == output.parent:
            return rename(path, target)
        if moved:
            rename(path, target)
            path.write_bytes(b"new save")
        msg = "recovery move failed"
        raise OSError(msg)

    monkeypatch.setattr(Path, "hardlink_to", fail_discovery)
    monkeypatch.setattr(Path, "rename", fail_move)
    assert starter_main(args) == 2
    if moved:
        assert output.read_bytes() == b"new save"
    else:
        assert not output.exists()
    (saved,) = output.parent.rglob(".rollback-*/release.json")
    assert (saved.parent.parent == output.parent) is not moved
    assert json.loads(saved.read_bytes())["preset"] == "baseline-release"
    assert str(saved) in json.loads(capsys.readouterr().err)["message"]


@pytest.mark.parametrize("edited", [False, True])
def test_streamed_rollback_preserves_in_place_edits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, edited: bool) -> None:
    path = tmp_path / "archive.log"
    detached: list[Path] = []
    rename = Path.rename

    def record_move(source: Path, destination: Path) -> Path:
        if source == path:
            detached.append(destination)
        return rename(source, destination)

    monkeypatch.setattr(Path, "rename", record_move)

    def write_log(stream: BinaryIO) -> None:
        stream.write(b"original")

    def interrupt_publication() -> None:
        with publish_bytes_once(path, write_log, mode=0o600) as created:
            assert created
            if edited:
                path.write_bytes(b"modified")
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt) as caught:
        interrupt_publication()
    if edited:
        assert not detached
        assert path.read_bytes() == b"modified"
        assert any("changed" in note for note in caught.value.__notes__)
    else:
        assert not path.exists()


@pytest.mark.parametrize("existing_choices", [False, True])
def test_release_starter_interrupted_pair_and_retry(
    release_request: tuple[list[str], Path, Path], monkeypatch: pytest.MonkeyPatch, *, existing_choices: bool
) -> None:
    args, output, discovery = release_request
    assert starter_main(args) == 0
    expected = {path: path.read_bytes() for path in (output, discovery)}
    original = output.stat()
    discovery.unlink()
    if not existing_choices:
        output.unlink()
    before = set(output.parent.iterdir())
    link = Path.hardlink_to

    def interrupt_after_link(path: Path, target: Path) -> None:
        link(path, target)
        if path == discovery:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(Path, "hardlink_to", interrupt_after_link)
        with pytest.raises(KeyboardInterrupt):
            starter_main(args)
    assert set(output.parent.iterdir()) == before
    if existing_choices:
        assert output.stat().st_ino == original.st_ino
        assert output.read_bytes() == expected[output]
    assert starter_main(args) == 0
    identities = {path: path.stat().st_ino for path in expected}
    assert starter_main(args) == 0
    assert {path: path.stat().st_ino for path in expected} == identities
    assert {path: path.read_bytes() for path in expected} == expected


def _mixed_baseline(tmp_path: Path) -> tuple[Path, dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Capture a mixed-path checkout and derive routing choices from its matched inventory."""
    git, repository, template, _capture = _baseline_planning_inputs(tmp_path)
    fixture = json.loads(FIXTURE.read_bytes())
    for group in fixture.values():
        for path, content in group.items():
            target = repository / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
    _run_test_git(git, "-C", str(repository), "add", ".")
    _run_test_git(git, "-C", str(repository), "commit", "-m", "mixed baseline inventory")
    capture = _scope_data(git, repository, "baseline", None, ())
    artifact_root = tmp_path / "validation"
    artifact_root.mkdir()
    choices, discovery = prepare_release(capture, artifact_root)
    projection = discovery["routing_projection"]
    matches = {entry["catalog_id"]: set(entry["matched_paths"]) for entry in projection["entries"]}
    assert set(fixture["tooling"]) <= matches["repo.tooling"]
    assert set(fixture["documentation"]) <= matches["docs.repository"]
    assert {path for name in ("semantic_owner", "dependency", "historical", "archive") for path in fixture[name]} <= set(projection["unmatched_captured_paths"])
    choices.update(
        ignored_outputs=[],
        command_policy={"disposition": "allowed", "reason": "Protocol fixture does not execute the gate"},
        execution_prerequisites={"executables": ["env"], "native_available": True, "reason": "POSIX fixture"},
        captured_path_dispositions=template["captured_path_dispositions"],
        routing_overrides=[
            {
                "catalog_id": entry["catalog_id"],
                "disposition": "selected",
                "reason": "Explicit scripted semantic decisions for this mixed protocol fixture",
                "applicability_evidence": entry["matched_paths"],
                "review_surface": [path for path in entry["matched_paths"] if path != ".config/nextest.toml"],
                "owners": ["fixture"],
            }
            for entry in projection["entries"]
            if entry["target_kind"] == "leaf" and entry["matched_paths"]
        ],
    )
    return repository, capture, choices, fixture


def test_closed_specialist_ledger_blocks_unassessed_paths_before_fanout(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repository, capture, choices, fixture = _mixed_baseline(tmp_path)
    capture_path, choices_path = tmp_path / "capture.json", tmp_path / "operator.json"
    capture_path.write_text(json.dumps(capture))
    choices_path.write_text(json.dumps(choices))
    blocked = tmp_path / "blocked.json"
    assert bootstrap_main(["--capture", str(capture_path), "--starter-config", str(choices_path), "--output", str(blocked)]) == 2
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["preflight_status"] == "ready"
    assert not receipt["dispatch_allowed"]
    assert receipt["next_command"] is None
    bundle = json.loads(blocked.read_bytes())
    assert bundle["plan"]["routing_catalog_closed"]
    assert bundle["plan"]["routing_completion_blockers"] == []
    reference = receipt["captured_path_inventory_reference"]
    inventory_bytes = Path(reference["path"]).read_bytes()
    assert digest_bytes(inventory_bytes) == reference["digest"]
    inventory = json.loads(inventory_bytes)
    assert inventory == bundle["plan"]["captured_path_inventory"]
    expected = {".config/nextest.toml", *(path for name in ("semantic_owner", "dependency", "historical", "archive") for path in fixture[name])}
    assert set(inventory["unassessed_captured_paths"]) == expected
    assert reference["unassessed_path_count"] == len(expected)
    assert reference["unassigned_path_count"] == len(expected) + 3
    with pytest.raises(ValueError, match="blocked"):
        runtime.materialize_dispatches(bundle["materialization_input"])

    tooling = next(item for item in choices["routing_overrides"] if item["catalog_id"] == "repo.tooling")
    tooling["review_surface"].extend([".config/nextest.toml", *fixture["semantic_owner"]])
    choices["captured_path_dispositions"].extend(
        {
            "paths": list(fixture[name]),
            "disposition": name,
            "reason": f"Inspected fixture {name} role",
            "catalog_ids": ["repo.tooling"] if name == "dependency" else [],
        }
        for name in ("dependency", "historical", "archive")
    )
    # This transitive instruction is declared after inspecting AGENTS.md; a path
    # match does not prove that its instruction closure has been read.
    choices["instruction_paths"].append("instructions/review-rules.txt")
    choices_path.write_text(json.dumps(choices))
    ready = tmp_path / "ready.json"
    assert bootstrap_main(["--capture", str(capture_path), "--starter-config", str(choices_path), "--output", str(ready)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["captured_path_inventory_reference"]["unassessed_path_count"] == 0
    assert receipt["captured_path_inventory_reference"]["unassigned_path_count"] == 7
    bundle = json.loads(ready.read_bytes())
    _assert_inventory_dispatches(bundle, repository)


def _assert_inventory_dispatches(bundle: dict[str, Any], repository: Path) -> None:
    """Verify the materialized path assignments and the instructions available on continuation."""
    dispatches = runtime.materialize_dispatches(bundle["materialization_input"])
    tooling_dispatch = next(entry["dispatch"] for entry in dispatches["dispatches"] if entry["dispatch"]["skill_id"] == "project-tooling-review")
    assert "build.policy" in tooling_dispatch["owned_paths"]
    context = "instructions/review-rules.txt"
    assert context not in tooling_dispatch["owned_paths"]
    assert str(repository / context) in tooling_dispatch["required_read_paths"]
    assert str(repository / context) in tooling_dispatch["instruction_paths"]
    assert "context-only/release-context.txt" not in tooling_dispatch["owned_paths"]
    assert str(repository / "context-only/release-context.txt") in tooling_dispatch["required_read_paths"]
    assert str(repository / "context-only/release-context.txt") not in tooling_dispatch["instruction_paths"]
    assert "context-only/AGENTS.md" not in tooling_dispatch["owned_paths"]
    assert str(repository / "context-only/AGENTS.md") in tooling_dispatch["instruction_paths"]
    raw_plan = deepcopy(bundle["plan"])
    restored = runtime._graph_plan(raw_plan)
    digest = runtime.graph_plan_digest(restored)
    inventory = raw_plan["captured_path_inventory"]
    inventory["unassigned_captured_paths"].clear()
    inventory["dispositions"][0]["paths"].clear()
    inventory["dispositions"].clear()
    assert restored.captured_path_inventory == bundle["plan"]["captured_path_inventory"]
    assert runtime.graph_plan_digest(restored) == digest
    synthesis = next(entry for entry in dispatches["dispatches"] if entry["dispatch"]["skill_id"] == "repository-production-review")
    view = json.loads(Path(synthesis["worker_execution_path"]).read_bytes())
    reference = view["dispatch"]["captured_path_inventory_reference"]
    assert digest_bytes(Path(reference["path"]).read_bytes()) == reference["digest"]
    assert json.loads(Path(reference["path"]).read_bytes()) == bundle["plan"]["captured_path_inventory"]
    _run_test_git("git", "-C", str(repository), "checkout", "-b", "fixture-context-continuation")
    transition = ExternalMetadataTransition(source_snapshot(bundle["capture"]), source_snapshot(_scope_data("git", repository, "baseline", None, ())))
    transition.verify()
    runtime._verify_continuation_instructions(runtime._graph_plan(bundle["plan"]), {entry["node_id"]: entry for entry in dispatches["dispatches"]}, transition)


@pytest.mark.parametrize(("allowed", "blockers"), [(True, ["unresolved routing"]), (False, [])])
def test_contradictory_saved_plan_cannot_dispatch(tmp_path: Path, allowed: bool, blockers: list[str]) -> None:
    store = tmp_path / "artifacts"
    raw = {**_json_plan(_sparse_plan()), "dispatch_allowed": allowed, "blockers": blockers}
    with pytest.raises(ValueError, match="dispatch_allowed must agree with its blockers"):
        runtime.materialize_dispatches({"plan": raw, "artifact_store": str(store)})
    assert not store.exists()


def test_saved_blocked_plan_retains_inventory_when_routing_extends_outside_capture() -> None:
    document = _sparse_plan_document()
    document["routing_overrides"][0]["review_surface"].append("outside.rs")
    plan = plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=SKILL_ROOT.parents[2])
    assert not plan.dispatch_allowed
    assert plan.captured_path_inventory["assigned_captured_path_count"] == 1
    assert runtime._graph_plan(_json_plan(plan)) == plan


@pytest.mark.parametrize(
    "mutation",
    [
        {"dispositions": [{}]},
        {"unassigned_captured_paths": ["../other"]},
        {"unassessed_captured_paths": ["other"]},
        {"captured_path_count": True},
        {"captured_paths_digest": "sha256:" + "0" * 64},
    ],
)
def test_saved_inventory_rejected_before_dispatch(tmp_path: Path, mutation: dict[str, Any]) -> None:
    store = tmp_path / "artifacts"
    plan = _sparse_plan()
    raw = {**_json_plan(plan), "captured_path_inventory": {**plan.captured_path_inventory, **mutation}}
    with pytest.raises(ValueError, match="captured_path_"):
        runtime.materialize_dispatches({"plan": raw, "artifact_store": str(store)})
    assert not store.exists()


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ({"paths": ["missing"]}, "captured repository paths"),
        ({"paths": ["owned"]}, "audit ownership"),
        ({"paths": ["context", "context"]}, "more than once"),
        ({"reason": " "}, "nonblank"),
        ({"catalog_ids": []}, "require distinct selected"),
        ({"catalog_ids": ["repo.synthesis"]}, "selected audit leaves"),
        ({"disposition": "historical"}, "only dependency"),
    ],
)
def test_nonowned_assessments_reject_invalid_claims(mutation: dict[str, Any], message: str) -> None:
    assessment = {"paths": ["context"], "disposition": "dependency", "reason": "Required build context", "catalog_ids": ["repo.tooling"]}
    assessment.update(deepcopy(mutation))
    with pytest.raises(ValueError, match=message):
        captured_path_inventory(("owned", "context"), {"repo.tooling": ("owned",)}, {"repo.tooling"}, [assessment])


@pytest.mark.parametrize("context_path", ["cliff.toml", ".codecov.yml"])
def test_declared_context_reuse_requires_existing_read_evidence(tmp_path: Path, context_path: str) -> None:
    request, original, _payload = _audit_request(tmp_path)
    repository = Path(request["previous_capture"]["repository_root"])
    (repository / "tool.py").write_text("value = 1\n")
    (repository / "state.rs").write_text("pub fn state() { let value = 2; }\n")
    request.update(new_capture=_scope_data("git", repository, "baseline", None, ()), changed_paths=["state.rs"])
    dispositions = request["planning_template"]["captured_path_dispositions"]
    dispositions[0]["paths"].remove(context_path)
    dispositions.append({"paths": [context_path], "disposition": "dependency", "reason": "Explicit CLI context assessment", "catalog_ids": ["python.cli"]})
    result = runtime.advance_after_mutation(request)
    audits = [entry for entry in result["dispatch_set"]["dispatches"] if entry["dispatch"]["skill_id"] == original["dispatch"]["skill_id"]]
    if context_path == "cliff.toml":
        assert not audits
        assert result["reused_evidence_ids"]
    else:
        assert len(audits) == 1
        assert not audits[0]["dispatch"].get("coverage_reuse")
        assert str(repository / context_path) in audits[0]["dispatch"]["required_read_paths"]
