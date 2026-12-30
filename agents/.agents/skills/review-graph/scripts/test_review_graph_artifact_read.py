"""Exercise compiler-derived inspection identities against actual Git and Cargo contents."""

import base64
import gzip
import io
import json
import shlex
import stat
import sys
import tarfile
import zipfile
from dataclasses import asdict, replace
from functools import partial
from hashlib import shake_256
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Any, cast

import pytest
import review_graph_runtime as runtime
from capture_scope import _scope_data
from research_repo_tools.archives import ArchiveLimits
from research_repo_tools.process import run_command_bytes
from review_graph_artifact_read import (
    REMOVED_DISPLAY_BYTES,
    ArtifactRead,
    _archive_members,
    _cargo_manifest,
    _list_verified_archive,
    _strict_decoders,
    artifact_command,
    bind_artifact_read,
    inspect_artifact,
    main as artifact_main,
)
from review_graph_bootstrap import _capture_command, bootstrap_document
from review_graph_coverage import coverage_decisions, merge_artifact_reads
from review_graph_discovery import bind_discovery
from review_graph_eligibility import reuse_eligibility
from review_graph_git import metadata_audit_blockers
from review_graph_handoffs import capture_request
from review_graph_integrity import digest_bytes
from review_graph_plan import plan_from_document
from review_graph_read_provenance import bind_runtime_reads
from review_graph_reuse import (
    AuditInputIdentity,
    AuditReuseTransition,
    ExternalMetadataTransition,
    regular_file_fingerprint,
    snapshot_fingerprint,
    source_snapshot,
)
from review_graph_runtime import _inspection_groups, advance_after_mutation, materialize_dispatches, resume_after_external_metadata
from review_graph_scope import capture_summary
from review_graph_views import execution_view_bytes
from test_support_review_graph import ROUTING_CATALOG, SKILL_ROOT, _complete_structural_fixture_routing, _materialize, _run_test_git, _sparse_plan
from test_support_review_graph_evidence import _accept, _payload
from test_support_review_graph_handoffs import _staging_fixture
from test_support_review_graph_lifecycle import _baseline_planning_inputs, _baseline_repository


def test_saved_execution_view_requires_bound_instructions() -> None:
    with pytest.raises(ValueError, match="bound instructions"):
        execution_view_bytes({}, b"{}")


def _archive(path: Path, member: str, content: bytes) -> None:
    with tarfile.open(path, "w:gz") as archive:
        info = tarfile.TarInfo(member)
        info.size = len(content)
        archive.addfile(info, io.BytesIO(content))


def _dispatch(tmp_path: Path, capture: dict[str, Any]) -> dict[str, Any]:
    """Persist the before capture and bind the fixture's artifact reader to it."""
    path = tmp_path / "before.capture.json"
    path.write_text(json.dumps(capture))
    dispatch = {
        "repository_root": capture["repository_root"],
        "source_state": list(source_snapshot(capture).source_state),
        "audit_observations": {"before": {"capture_path": str(path), "capture_command": _capture_command(capture)}},
    }
    dispatch["artifact_read_command"] = artifact_command(dispatch)
    return dispatch


def test_archive_and_removed_blob_bind_distinct_source_inputs(tmp_path: Path) -> None:
    git, root = _baseline_repository(tmp_path)
    (root / "tool.py").unlink()
    _archive(root / "run.tar.gz", "study.csv", b"1,2\n")
    capture = _scope_data(git, root, "branch", "HEAD", ())
    dispatch = _dispatch(tmp_path, capture)
    prefix = artifact_command(dispatch)
    cases = {"archive-list": ("run.tar.gz", ["study.csv"]), "removed-blob": ("tool.py", "value = 1\n")}
    for operation, (path, expected) in cases.items():
        proof, _inputs, output = inspect_artifact(prefix[-3], prefix[-1], operation, path)
        assert output == expected
        command = shlex.join([*prefix, operation, path])
        bound = bind_runtime_reads(dispatch, {"commands_executed": [command]})
        assert bound.artifacts == (proof,)
        assert bound.commands == (command,)
        if operation == "archive-list":
            extra_operand = shlex.join([*prefix, operation, path, "--to-command=tool"])
            assert not bind_runtime_reads(dispatch, {"commands_executed": [extra_operand]}).commands
        if operation == "removed-blob":
            assert proof.comparison == capture["merge_base"]
            assert proof.identity == regular_file_fingerprint("tool.py", b"value = 1\n")
        (root / path).write_bytes(b"replacement")
        with pytest.raises(ValueError, match=r"removed file or its comparison changed|artifact read differs from captured source"):
            proof.verify_source(source_snapshot(_scope_data(git, root, "branch", "HEAD", ())))
        if operation == "archive-list":
            (root / path).unlink()
    for tail in (["extract", "run.tar.gz"], ["archive-list", "../outside.tar"], ["archive-list", "LICENSE"]):
        assert not bind_runtime_reads(dispatch, {"commands_executed": [shlex.join([*prefix, *tail])]}).commands


@pytest.mark.parametrize(("shape", "message"), [("pairs", "root must be a JSON object"), ("duplicate", "duplicate field 'head'")])
def test_artifact_cli_and_compiler_require_canonical_capture_objects(tmp_path: Path, shape: str, message: str) -> None:
    git, root = _baseline_repository(tmp_path)
    (root / "tool.py").unlink()
    capture = _scope_data(git, root, "branch", "HEAD", ())
    dispatch = _dispatch(tmp_path, capture)
    prefix = artifact_command(dispatch)
    command = [*prefix, "removed-blob", "tool.py"]
    assert run_command_bytes(command[0], command[1:]).returncode == 0
    assert bind_artifact_read(shlex.join(command), dispatch) is not None
    malformed = json.dumps(list(capture.items())) if shape == "pairs" else '{"head": "duplicate",' + json.dumps(capture)[1:]
    Path(prefix[-3]).write_text(malformed)
    result = run_command_bytes(command[0], command[1:], check=False)
    assert result.returncode == 2
    assert not result.stdout
    assert message in result.stderr.decode()
    assert bind_artifact_read(shlex.join(command), dispatch) is None


@pytest.mark.parametrize("mode", ["staged", "branch"])
@pytest.mark.parametrize("suffix", ["tgz", "zip"])
def test_listing_budget_is_inclusive_and_shared_by_cli_and_compiler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str, suffix: str
) -> None:
    git, root = _baseline_repository(tmp_path)
    path = root / f"study.{suffix}"
    if suffix == "zip":
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as stored_zip:
            for name in ("report.csv", "notes.txt"):
                stored_zip.writestr(name, b"data")
    else:
        with tarfile.open(path, "w:gz") as archive:
            for name in ("report.csv", "notes.txt"):
                archive.addfile(tarfile.TarInfo(name))
    stored = path.read_bytes()
    limits = ArchiveLimits(archive_bytes=len(stored), members=2, content_bytes=8 if suffix == "zip" else len(gzip.decompress(stored)))
    _run_test_git(git, "-C", str(root), "add", path.name)
    dispatch = _dispatch(tmp_path, _scope_data(git, root, mode, "HEAD" if mode == "branch" else None, ()))
    prefix = artifact_command(dispatch)
    command = shlex.join([*prefix, "archive-list", path.name])
    monkeypatch.setattr(sys, "argv", [*prefix[-5:], "archive-list", path.name])
    monkeypatch.setattr("review_graph_artifact_read.ARCHIVE_LIMITS", limits)
    assert artifact_main() == 0
    assert json.loads(capsys.readouterr().out)["result"] == ["report.csv", "notes.txt"]
    assert bind_artifact_read(command, dispatch) is not None
    for smaller, message in (
        (replace(limits, archive_bytes=len(stored) - 1), "stored byte limit"),
        (replace(limits, members=1), "member count limit"),
        (replace(limits, content_bytes=limits.content_bytes - 1), "expanded byte limit"),
    ):
        monkeypatch.setattr("review_graph_artifact_read.ARCHIVE_LIMITS", smaller)
        assert artifact_main() == 2
        output = capsys.readouterr()
        assert not output.out
        assert message in output.err
        assert bind_artifact_read(command, dispatch) is None


def test_staged_archive_capture_and_read_use_the_selected_git_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git, root = _baseline_repository(tmp_path)
    path = root / "study.tgz"
    _archive(path, "report", b"results")
    _run_test_git(git, "-C", str(root), "add", path.name)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "unrelated.git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "unrelated-index"))
    monkeypatch.setenv("GIT_GLOB_PATHSPECS", "1")
    dispatch = _dispatch(tmp_path, _scope_data(git, root, "staged", None, (path.name,)))
    prefix = artifact_command(dispatch)
    assert inspect_artifact(prefix[-3], prefix[-1], "archive-list", path.name)[2] == ["report"]


@pytest.mark.parametrize("format_name", ["FORMAT_XZ", "FORMAT_ALONE"])
def test_lzma_format_detection_respects_the_decoder_memory_limit(monkeypatch: pytest.MonkeyPatch, format_name: str) -> None:
    lzma = pytest.importorskip("lzma")
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        archive.addfile(tarfile.TarInfo("report"))
    stored = lzma.compress(raw.getvalue(), format=getattr(lzma, format_name), preset=6)
    assert _list_verified_archive(io.BytesIO(stored)) == ["report"]
    monkeypatch.setattr("review_graph_artifact_read.ARCHIVE_LIMITS", ArchiveLimits(content_bytes=1024 * 1024))
    assert len(raw.getvalue()) < 1024 * 1024
    with pytest.raises(lzma.LZMAError, match="Memory usage limit"):
        _list_verified_archive(io.BytesIO(stored))


def test_listing_rejects_repeated_member_offsets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive_path = tmp_path / "fixture.tar.gz"
    _archive(archive_path, "member.txt", b"contents")
    with tarfile.open(archive_path) as archive:
        member = archive.getmember("member.txt")
        monkeypatch.setattr(tarfile.TarFile, "__iter__", lambda _archive: iter((member, member)))
        members = _archive_members(archive)
        assert next(members) is member
        with pytest.raises(tarfile.ReadError, match="header offset"):
            next(members)


def test_materialized_readers_use_the_verified_post_staging_capture(tmp_path: Path) -> None:
    _, root, request, _, _ = _staging_fixture(tmp_path, staging="deletion", mode="branch")
    origin, current = request["previous_capture"], request["new_capture"]
    transition = {"before": origin, "after": current}
    entries = materialize_dispatches(
        {
            "plan": request["plan"],
            "source_state": request["source_state"],
            "external_metadata_transitions": [transition],
            "repository_root": str(root),
            "authorization": "review-and-fix",
            "state_verification_command": _capture_command(origin),
            "artifact_store": str(tmp_path / "after-staging"),
        }
    )
    entry = next(entry for entry in entries["dispatches"] if entry["dispatch"]["mode"] == "audit")
    dispatch = entry["dispatch"]
    assert "truncated:true" in json.loads(Path(entry["worker_execution_path"]).read_bytes())["instructions"]
    Path(dispatch["audit_observations"]["before"]["capture_path"]).write_text(json.dumps(current))
    assert dispatch["source_state"] == list(source_snapshot(origin).source_state)
    discovery = dispatch["source_discovery"]["command"]
    assert discovery[-1] == ",".join(source_snapshot(current).source_state)
    bound = bind_discovery(shlex.join([*discovery, "--glob", "*.py"]), dispatch)
    assert bound is not None
    assert bound[0].selected_paths == ("tool.py",)
    equals = [*discovery, "--glob=*.py"]
    assert bind_discovery(shlex.join(equals), dispatch) == bound
    assert json.loads(run_command_bytes(equals[0], equals[1:]).stdout)["selected_paths"] == ["tool.py"]
    missing_value = [*discovery, "--glob", "--help"]
    assert run_command_bytes(missing_value[0], missing_value[1:], check=False).returncode == 2
    assert bind_discovery(shlex.join(missing_value), dispatch) is None
    command = [*dispatch["artifact_read_command"], "removed-blob", "LICENSE"]
    assert "unchanged baseline fixture" in json.loads(run_command_bytes(command[0], command[1:]).stdout)["result"]
    assert bind_artifact_read(shlex.join(command), dispatch) is not None
    disconnected = {**dispatch, "external_metadata_transitions": []}
    assert bind_artifact_read(shlex.join(command), disconnected) is None
    with pytest.raises(ValueError, match="outside the dispatch metadata chain"):
        bind_discovery(shlex.join(discovery), disconnected)


@pytest.mark.parametrize("version", [1, "1.2", "1.2.3-01", "1.2.3-alpha.1+build"])
def test_cargo_manifest_requires_a_semantic_version(tmp_path: Path, version: int | str) -> None:
    directory = f"fixture-{version}"
    manifest = tmp_path / "registry/src/source" / directory / "Cargo.toml"
    manifest.parent.mkdir(parents=True)
    package = f'name = "fixture"\nversion = {json.dumps(version)}\n'
    manifest.write_text("[package]\n" + package)
    archive = tmp_path / "registry/cache/source" / (directory + ".crate")
    archive.parent.mkdir(parents=True)
    _archive(archive, directory + "/Cargo.toml", manifest.read_bytes())
    digest = digest_bytes(archive.read_bytes())[7:]
    lock = f'[[package]]\n{package}source = "registry+https://github.com/rust-lang/crates.io-index"\nchecksum = "{digest}"\n'.encode()
    if version == "1.2.3-alpha.1+build":
        assert _cargo_manifest(lock, manifest)[0] == manifest.read_bytes()
    else:
        with pytest.raises(ValueError, match="SemVer version"):
            _cargo_manifest(lock, manifest)


def _inspect_fixtures(dispatch: dict[str, Any], payload: dict[str, Any], root: Path, paths: tuple[str, str, str]) -> None:
    image, data, book = paths
    prefix = dispatch["artifact_read_command"]
    results = []
    for name in (image, data, book):
        argv = [*prefix, "notebook-inspect" if name == book else "inventory", "--", name]
        results.append(json.loads(run_command_bytes(argv[0], argv[1:]).stdout)["result"])
        payload["commands_executed"].append(shlex.join(argv))
    assert results[0]["image_header"] == "PNG"
    assert results[0]["sha256"] == digest_bytes((root / image).read_bytes())[7:]
    assert results[1]["keys"] == ["a", "z"]
    cell = results[2]["notebooks"][0]["cells"][0]
    assert cell["id_status"] == "missing"
    assert "preview" not in cell
    for tail in (["execute", book], ["notebook-inspect", book, "--fix"], ["inventory", "../missing"], ["inventory", "-"]):
        assert bind_artifact_read(shlex.join([*prefix, *tail]), dispatch) is None


def test_captured_inventories_follow_staging_and_source_edits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git, root, template, _ = _baseline_planning_inputs(tmp_path)
    image, data, book = "figure.png", "measurements.json", "example.ipynb"
    (root / image).write_bytes(b"\x89PNG\r\n\x1a\nfixture")
    (root / data).write_text('{"z": 1, "a": 2}')
    (root / book).write_text('{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":[{"cell_type":"raw","source":"text","metadata":{}}]}')
    capture = _scope_data(git, root, "baseline", None, ())
    _complete_structural_fixture_routing(template, cast("list[str]", capture["captured_scope_paths"]))
    next(item for item in template["routing_overrides"] if item["catalog_id"] == "python.notebook")["review_surface"].extend([image, data])
    plan = plan_from_document(bootstrap_document(capture, template), repository_root=root)
    command = _capture_command(capture)
    lifecycle, entries, dispatches = _materialize(tmp_path, capture, plan, state_verification_command=command)
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["skill_id"] == "jupyter-notebook-review")
    dispatch = entry["dispatch"]
    Path(dispatch["audit_observations"]["before"]["capture_path"]).write_text(json.dumps(capture))
    payload = _payload(dispatch["owned_paths"], dispatch=dispatch)
    _inspect_fixtures(dispatch, payload, root, (image, data, book))
    journal = tmp_path / "old.jsonl"
    source = _accept({**lifecycle, "journal_path": str(journal)}, entry, payload)
    record = json.loads(Path(source["metadata_path"]).read_bytes())["normalized_record"]
    assert reuse_eligibility(record, str(root))["blockers"] == []
    _run_test_git(git, "-C", str(root), "add", image, data, book)
    staged = _scope_data(git, root, "baseline", None, ())
    resumed = resume_after_external_metadata(
        {
            **lifecycle,
            "previous_capture": capture,
            "new_capture": staged,
            "dispatches_path": str(dispatches),
            "journal_path": str(journal),
            "artifact_store": str(tmp_path / "resumed"),
        }
    )
    assert entry["node_id"] in resumed["preserved_node_ids"]
    (root / "state.rs").write_text("pub fn changed() {}\n")
    request = {
        **resumed["lifecycle_input"],
        "previous_capture": staged,
        "planning_template": template,
        "authorization_before": "review-only",
        "authorization_after": "review-and-fix",
        "repair_epoch": 1,
        "state_verification_command": command,
        "journal_path": resumed["journal_path"],
        "dispatches_path": resumed["dispatches_path"],
    }
    for change in (None, image, data, book):
        asset = root / change if change is not None else None
        paths = ["state.rs", change] if change is not None else ["state.rs"]
        original = asset.read_bytes() if asset is not None else b""
        if asset is not None:
            asset.write_bytes(original + b" ")
        result = advance_after_mutation(
            {
                **request,
                "changed_paths": paths,
                "artifact_store": str(tmp_path / (change or "unrelated")),
                "new_capture": _scope_data(git, root, "baseline", None, ()),
            }
        )
        assert (record["evidence_id"] in result["reused_evidence_ids"]) == (change is None)
        if asset is not None:
            asset.write_bytes(original)
    monkeypatch.setattr("review_graph_artifact_read._notebook_tool", lambda: digest_bytes(b"changed"))
    with pytest.raises(ValueError, match="tool changed"):
        ArtifactRead.parse(record["artifact_reads"][-1]).verify_source(source_snapshot(staged))


def test_cargo_and_line_reads_survive_documentation_repair(tmp_path: Path) -> None:
    git, root, template, _capture = _baseline_planning_inputs(tmp_path)
    manifest = tmp_path / "registry/src/fixture/getrandom-0.4.4/Cargo.toml"
    manifest.parent.mkdir(parents=True)
    manifest.write_bytes(b'[package]\nname = "getrandom"\nversion = "0.4.4"\nrust-version = "1.85"\n')
    archive = tmp_path / "registry/cache/fixture/getrandom-0.4.4.crate"
    archive.parent.mkdir(parents=True)
    _archive(archive, "getrandom-0.4.4/Cargo.toml", manifest.read_bytes())
    lock = root / "Cargo.lock"
    checksum = digest_bytes(archive.read_bytes())[7:]
    lock.write_text(f'[[package]]\nname="getrandom"\nversion="0.4.4"\nsource="registry+https://github.com/rust-lang/crates.io-index"\nchecksum="{checksum}"\n')
    doc = root / "release-notes.txt"
    doc.write_text("Prepare release.\n")
    template["captured_path_dispositions"].append({"paths": [doc.name], "disposition": "historical", "catalog_ids": [], "reason": "Retained release notes."})
    capture = _scope_data(git, root, "baseline", None, ())
    _complete_structural_fixture_routing(template, cast("list[str]", capture["captured_scope_paths"]))
    plan = plan_from_document(bootstrap_document(capture, template), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=root)
    command = _capture_command(capture)
    lifecycle, entries, _ = _materialize(tmp_path, capture, plan, state_verification_command=command)
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["skill_id"] == "python-cli-review")
    dispatch = entry["dispatch"]
    Path(dispatch["audit_observations"]["before"]["capture_path"]).write_text(json.dumps(capture))
    prefix = json.loads(Path(entry["worker_execution_path"]).read_bytes())["dispatch"]["artifact_read_command"]
    read = shlex.join([*prefix, "cargo-manifest", str(manifest)])
    payload = _payload(dispatch["owned_paths"], dispatch=dispatch)
    payload.update(commands_executed=[read, "sed -n '260,277p;501,513p;542,617p' tool.py", "sed -n '1441,$p' tool.py"])
    payload["nearby_contract_owners"].append(str(manifest))
    source = _accept({**lifecycle, "journal_path": str(tmp_path / "old.jsonl")}, entry, payload)
    record = json.loads(Path(source["metadata_path"]).read_bytes())["normalized_record"]
    assert reuse_eligibility(record, str(root))["status"] == "no-known-ledger-blockers"
    doc.write_text("Verified release.\n")
    request = {
        **lifecycle,
        "previous_capture": capture,
        "new_capture": _scope_data(git, root, "baseline", None, ()),
        "planning_template": template,
        "authorization_before": "review-only",
        "authorization_after": "review-and-fix",
        "repair_epoch": 1,
        "changed_paths": [doc.name],
        "artifact_store": str(tmp_path / "repair"),
        "state_verification_command": command,
        "sources": [source],
    }
    assert record["evidence_id"] in advance_after_mutation(request)["reused_evidence_ids"]
    (root / "tool.py").write_text("value = 0\n")
    changed = _scope_data(git, root, "baseline", None, ())
    assert (
        record["evidence_id"]
        not in advance_after_mutation({**request, "new_capture": changed, "changed_paths": [doc.name, "tool.py"], "artifact_store": str(tmp_path / "changed")})[
            "reused_evidence_ids"
        ]
    )
    original = lock.read_text()
    for bad in (original.replace("crates.io-index", "other-index"), original.replace(checksum, "f" * 64), "package = [1]", "package = 1"):
        lock.write_text(bad)
        alternate = _dispatch(tmp_path, _scope_data(git, root, "baseline", None, ()))
        assert not bind_runtime_reads(alternate, {"commands_executed": [shlex.join([*artifact_command(alternate), "cargo-manifest", str(manifest)])]}).commands
    lock.write_text(original)
    original_manifest = manifest.read_bytes()
    for altered in (original_manifest + b"# changed\n", original_manifest.replace(b"1.85", b"1.86")):
        manifest.write_bytes(altered)
        assert not bind_runtime_reads(dispatch, payload).artifacts
    manifest.write_bytes(original_manifest)
    assert bind_runtime_reads(dispatch, payload).artifacts
    archive.unlink()
    assert not bind_runtime_reads(dispatch, payload).artifacts


def test_staged_scope_never_counts_an_unmerged_file_as_deleted(tmp_path: Path) -> None:
    git, root = _baseline_repository(tmp_path)
    _run_test_git(git, "-C", str(root), "switch", "-c", "other")
    (root / "state.rs").write_text("pub fn other() {}\n")
    _run_test_git(git, "-C", str(root), "commit", "-am", "other")
    _run_test_git(git, "-C", str(root), "switch", "-")
    (root / "state.rs").write_text("pub fn ours() {}\n")
    _run_test_git(git, "-C", str(root), "commit", "-am", "ours")
    conflict = run_command_bytes(git, ("-C", str(root), "merge", "other"), check=False)
    assert conflict.returncode == 1
    assert (root / "state.rs").is_file()
    with pytest.raises(ValueError, match=r"unresolved index entry.*state\.rs"):
        capture_summary(_scope_data(git, root, "staged", None, ()))


def test_baseline_counts_live_and_removed_sources_without_losing_audit_ownership(tmp_path: Path) -> None:
    git, root, template, _ = _baseline_planning_inputs(tmp_path)
    src = root / "src"
    src.mkdir()
    for name in ("lib", "old", "deleted"):
        (src / f"{name}.rs").write_text(f"pub fn {name}() {{}}\n")
    _run_test_git(git, "-C", str(root), "add", "src")
    _run_test_git(git, "-C", str(root), "commit", "-m", "crate")
    unchanged = capture_summary(_scope_data(git, root, "baseline", None, ()))
    assert unchanged["src_directory_files"]["Rust"]["selected_by_state"] == {"present": 3, "deleted": 0, "other_absent": 0}
    _run_test_git(git, "-C", str(root), "mv", "src/old.rs", "src/new.rs")
    _run_test_git(git, "-C", str(root), "rm", "src/deleted.rs")
    pending = src / "pending.rs"
    pending.write_text("pub fn pending() {}\n")
    _run_test_git(git, "-C", str(root), "add", "src/pending.rs")
    pending.unlink()
    capture = _scope_data(git, root, "baseline", None, ())
    removed = {"src/old.rs", "src/deleted.rs"}
    summary = capture_summary(capture, {"Rust": removed})
    counts = summary["src_directory_files"]["Rust"]
    assert counts["selected"] == 5
    assert counts["selected_by_state"] == {"present": 2, "deleted": 2, "other_absent": 1}
    assert counts["inspected_by_state"] == {"present": 0, "deleted": 2, "other_absent": 0}
    _complete_structural_fixture_routing(template, cast("list[str]", capture["captured_scope_paths"]))
    plan = plan_from_document(bootstrap_document(capture, template), repository_root=root)
    _, entries, _ = _materialize(tmp_path, capture, plan, state_verification_command=_capture_command(capture))
    assert any(item["dispatch"]["skill_id"].startswith("rust-") and removed <= set(item["dispatch"]["owned_paths"]) for item in entries["dispatches"])


def test_removed_ranges_bind_the_original_comparison_without_head_dependency(tmp_path: Path) -> None:
    git, root = _baseline_repository(tmp_path)
    path = root / "tool.py"
    original = b"x" * (REMOVED_DISPLAY_BYTES - 1) + "🙂".encode() + bytes(range(256)) * 256
    path.write_bytes(original)
    _run_test_git(git, "-C", str(root), "commit", "-am", "original")
    path.write_text("replacement")
    _run_test_git(git, "-C", str(root), "commit", "-am", "replacement")
    path.unlink()
    capture = _scope_data(git, root, "branch", "HEAD~1", ())
    dispatch = _dispatch(tmp_path, capture)
    prefix = [*artifact_command(dispatch), "removed-blob"]
    commands = []
    reconstructed = bytearray()
    for offset in range(0, len(original), REMOVED_DISPLAY_BYTES):
        argv = [*prefix, *(["--offset", str(offset)] if offset else []), "--", path.name]
        response = json.loads(run_command_bytes(argv[0], argv[1:]).stdout)
        commands.append(shlex.join(argv))
        chunk = response["result"]
        assert response["proof"]["comparison"] == capture["merge_base"] != capture["head"]
        assert response["proof"]["offset"] == offset
        data = base64.b64decode(chunk["data"], validate=True)
        assert len(data) == response["proof"]["length"] <= REMOVED_DISPLAY_BYTES
        reconstructed.extend(data)
        assert chunk.get("next_offset") == (len(reconstructed) if len(reconstructed) < len(original) else None)
    assert reconstructed == original
    bound = bind_runtime_reads(dispatch, {"commands_executed": commands})
    assert list(bound.commands) == commands
    assert len(set(bound.artifacts)) == len(commands)
    for proof in bound.artifacts:
        ArtifactRead.parse(asdict(proof)).verify_source(source_snapshot(capture))
    assert reuse_eligibility({"commands_executed": commands, "protocol_commands": bound.commands}, str(root))["blockers"] == []
    for offset in (-1, len(original), len(original) + 1):
        assert bind_artifact_read(shlex.join([*prefix, "--offset", str(offset), path.name]), dispatch) is None


def test_annotated_rule_fixture_and_malformed_notebook_keep_distinct_provenance(tmp_path: Path) -> None:
    git, root, template, _ = _baseline_planning_inputs(tmp_path)
    paths = ["valid.ipynb", "tests/semgrep/notebooks/sample.ipynb", "malformed.ipynb"]
    (root / paths[1]).parent.mkdir(parents=True)
    valid = '{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":[]}'
    (root / paths[0]).write_text(valid)
    for name in paths[1:]:
        (root / name).write_text("# ruleid: example.path-check\n" + valid)
    capture = _scope_data(git, root, "baseline", None, ())
    _complete_structural_fixture_routing(template, cast("list[str]", capture["captured_scope_paths"]))
    plan = plan_from_document(bootstrap_document(capture, template), repository_root=root)
    _, entries, _ = _materialize(tmp_path, capture, plan, state_verification_command=_capture_command(capture))
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["skill_id"] == "jupyter-notebook-review")
    dispatch = entry["dispatch"]
    assert set(paths) <= set(dispatch["owned_paths"])
    Path(dispatch["audit_observations"]["before"]["capture_path"]).write_text(json.dumps(capture))
    commands = [[*dispatch["artifact_read_command"], "notebook-inspect", "--", name] for name in paths]
    valid_result, fixture, malformed = [run_command_bytes(argv[0], argv[1:], check=False) for argv in commands]
    assert json.loads(valid_result.stdout)["result"]["notebooks"][0]["path"] == paths[0]
    assert fixture.returncode == 0
    result = json.loads(fixture.stdout)["result"]
    assert result["kind"] == "semgrep-rule-fixture"
    assert result["annotations"] == [{"line": 1, "directive": "ruleid", "rules": "example.path-check"}]
    assert malformed.returncode == 2
    assert malformed.stderr
    ledger = [*map(shlex.join, commands), "unknown command"]
    bound = bind_runtime_reads(dispatch, {"commands_executed": ledger})
    assert [proof.path for proof in bound.artifacts] == paths[:2]
    eligibility = reuse_eligibility({"commands_executed": ledger, "protocol_commands": bound.commands}, str(root))
    assert eligibility["reason_counts"] == {"unverified-artifact-read": 1, "unclassified-command": 1}


def test_branch_deletion_preserves_mixed_content_and_scope_counts(tmp_path: Path) -> None:
    git, root = _baseline_repository(tmp_path)
    implementation = root / "src/lib.rs"
    implementation.parent.mkdir()
    implementation.write_text("pub fn state() {}\n")
    _run_test_git(git, "-C", str(root), "add", "src")
    _run_test_git(git, "-C", str(root), "commit", "-m", "implementation")
    (root / "Cargo.lock").write_text("version = 3\n")
    (root / "notes.md").write_text("Release notes\n")
    docs = _scope_data(git, root, "branch", "HEAD", ())
    summary = capture_summary(docs, {})
    assert summary["src_directory_files"]["Rust"] == {
        "selected": 0,
        "outside_scope": 1,
        "inspected_by_language_specialist": 0,
        "selected_by_state": {"present": 0, "deleted": 0, "other_absent": 0},
        "inspected_by_state": {"present": 0, "deleted": 0, "other_absent": 0},
    }
    assert summary["base_ref"] == "HEAD"
    assert summary["merge_base"] == docs["head"]
    (root / "tool.py").unlink()
    _run_test_git(git, "-C", str(root), "add", "Cargo.lock")
    origin = source_snapshot(_scope_data(git, root, "branch", "HEAD", ()))
    _run_test_git(git, "-C", str(root), "add", "tool.py")
    staged = source_snapshot(_scope_data(git, root, "branch", "HEAD", ()))
    ExternalMetadataTransition(origin, staged).verify()
    assert set(origin.repository_selection_paths or ()) - set(staged.repository_selection_paths or ()) == {"tool.py"}
    discover = shlex.join(["python", "/frozen/review_graph_discovery.py", "--capture", "/capture", "--source-state", ",".join(origin.source_state)])
    for patterns, blocked in ((("*.py",), True), (("*.rs",), False), (("*.py", "unused\u2028glob"), True)):
        command = discover + " " + shlex.join([word for pattern in patterns for word in ("--glob", pattern)])
        record = {"commands_executed": [command], "protocol_commands": [command]}
        assert bool(metadata_audit_blockers(record, ExternalMetadataTransition(origin, staged))) is blocked
    implementation.chmod(0o755)
    with pytest.raises(ValueError, match="preserving all content"):
        ExternalMetadataTransition(origin, source_snapshot(_scope_data(git, root, "branch", "HEAD", ()))).verify()


def test_packet_queries_require_the_original_dispatch_owned_input(tmp_path: Path) -> None:
    packet = tmp_path / "packet.json"
    packet.write_bytes(b'{"budget": 2, "excerpts": []}')
    other = tmp_path / "other.json"
    other.write_bytes(packet.read_bytes())
    dispatch = {
        "repository_root": str(tmp_path / "repo"),
        "shared_inspection_evidence": {"source_packet_path": str(packet), "source_packet_digest": digest_bytes(packet.read_bytes())},
    }
    for path, query in ((other, "keys"), (other, ".excerpts[] | {path, complete}"), (packet, "input"), (packet, 'include "external"; keys')):
        command = shlex.join(["jq", query, str(path)])
        assert not bind_runtime_reads(dispatch, {"commands_executed": [command]}).commands
    for query in ('.excerpts[] | select(.path=="unowned")', ".excerpts[] | select(.path==input)"):
        assert not bind_runtime_reads(dispatch, {"commands_executed": [shlex.join(["jq", query, str(packet)])]}).commands
    packet.write_bytes(b"{}")
    for query in ("keys", ".excerpts[] | {path, complete}", ".excerpts[]"):
        assert not bind_runtime_reads(dispatch, {"commands_executed": [shlex.join(["jq", query, str(packet)])]}).commands


@pytest.mark.parametrize("mode", ["baseline", "worktree", "branch"])
def test_inspection_rejects_transient_source_during_packet_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    git, root = _baseline_repository(tmp_path)
    source = root / "tool.py"
    expected = b"value = 'selected'\n"
    source.write_bytes(expected)
    capture = _scope_data(git, root, mode, "HEAD" if mode == "branch" else None, ())
    snapshot = source_snapshot(capture)
    plan = _sparse_plan(repository=root)
    node = next(node for node in plan.actual_worker_nodes if node.mode == "audit")
    plan = replace(plan, actual_worker_nodes=(replace(node, coverage=(source.name,)),), capture_request=capture_request(capture))
    read = runtime._inspection_content

    def transient_edit(repository: Path, path: str, identities: dict[str, str] | None) -> bytes | None:
        source.write_bytes(b"value = 'temporary'\n")
        try:
            return read(repository, path, identities)
        finally:
            source.write_bytes(expected)

    with monkeypatch.context() as patch:
        patch.setattr(runtime, "_inspection_content", transient_edit)
        with pytest.raises(ValueError, match="inspection bytes differ"):
            _inspection_groups(plan, snapshot.source_state, tmp_path / "proof", root)
    assert source.read_bytes() == expected
    packet = _inspection_groups(plan, snapshot.source_state, tmp_path / "proof", root)[node.node_id]["source_packet"]
    assert isinstance(packet, dict)
    excerpt = packet["excerpts"][0]
    assert excerpt["complete"] is True
    assert excerpt["text"].encode() == expected
    assert excerpt["content_digest"] == digest_bytes(expected)


def test_initial_materialization_rejects_stale_capture_and_retries(tmp_path: Path) -> None:
    _git, root, template, capture = _baseline_planning_inputs(tmp_path)
    plan = plan_from_document(bootstrap_document(capture, template), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=root)
    source = root / "tool.py"
    original = source.read_bytes()
    source.write_bytes(b"value = 2\n")
    with pytest.raises(ValueError, match="recapture the actual state"):
        _materialize(tmp_path, capture, plan)
    assert not (tmp_path / "old").exists()
    source.write_bytes(original)
    _, entries, _ = _materialize(tmp_path, capture, plan)
    assert any(item["dispatch"].get("shared_inspection_evidence") for item in entries["dispatches"])


def test_staged_inspection_packet_uses_only_the_index(tmp_path: Path) -> None:
    git, root = _baseline_repository(tmp_path)
    source = root / "tool.py"
    source.write_bytes(b"value = 'staged'\n")
    _run_test_git(git, "-C", str(root), "add", source.name)
    source.write_bytes(b"value = 'later'\n")
    snapshot = source_snapshot(_scope_data(git, root, "staged", None, ()))
    plan = _sparse_plan(repository=root)
    node = next(node for node in plan.actual_worker_nodes if node.mode == "audit")
    staged = replace(
        plan, actual_worker_nodes=(replace(node, coverage=(source.name,)),), capture_request={"capture_mode": "staged", "requested_paths": [], "base_ref": None}
    )
    groups = _inspection_groups(staged, snapshot.source_state, tmp_path / "proof", root)
    packet = groups[node.node_id]["source_packet"]
    assert isinstance(packet, dict)
    excerpt = packet["excerpts"][0]
    assert excerpt["text"] == "value = 'staged'\n"
    assert excerpt["content_digest"] == digest_bytes(b"value = 'staged'\n")


def test_staged_archive_cli_and_replay_read_only_the_captured_index(tmp_path: Path) -> None:
    git, root = _baseline_repository(tmp_path)
    archive = root / "-run.tar"
    _archive(archive, "staged.csv", b"staged")
    _run_test_git(git, "-C", str(root), "add", "--", archive.name)
    _archive(archive, "unstaged.csv", b"unstaged")
    dispatch = _dispatch(tmp_path, _scope_data(git, root, "staged", None, ()))
    prefix = artifact_command(dispatch)
    for tail in (["archive-list", "--", archive.name], ["--", "archive-list", archive.name]):
        command = [*prefix, *tail]
        result = json.loads(run_command_bytes(command[0], command[1:]).stdout)
        assert result["result"] == ["staged.csv"]
        receipts = bind_runtime_reads(dispatch, {"commands_executed": [shlex.join(command)]}).artifacts
        assert len(receipts) == 1
        assert receipts[0].identity == result["proof"]["identity"]
    _run_test_git(git, "-C", str(root), "add", "--", archive.name)
    assert run_command_bytes(command[0], command[1:], check=False).returncode == 2
    assert bind_runtime_reads(dispatch, {"commands_executed": [shlex.join(command)]}).artifacts == receipts
    with pytest.raises(ValueError, match="artifact read differs"):
        receipts[0].verify_source(source_snapshot(_scope_data(git, root, "staged", None, ())))


def test_removed_blob_cli_preserves_git_diagnostic(tmp_path: Path) -> None:
    git, root = _baseline_repository(tmp_path)
    oid = run_command_bytes(git, ("rev-parse", "HEAD:tool.py"), cwd=root).stdout.decode().strip()
    _run_test_git(git, "-C", str(root), "rm", "--", "tool.py")
    dispatch = _dispatch(tmp_path, _scope_data(git, root, "staged", None, ()))
    command = [*artifact_command(dispatch), "removed-blob", "--", "tool.py"]
    (root / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
    failed_git = run_command_bytes(git, ("cat-file", "blob", oid), cwd=root, check=False)
    result = run_command_bytes(command[0], command[1:], check=False)
    assert failed_git.returncode != 0
    assert failed_git.stderr.strip()
    assert result.returncode == 2
    assert result.stdout == b""
    assert failed_git.stderr.strip() in result.stderr


@pytest.mark.parametrize("size", [8, REMOVED_DISPLAY_BYTES, REMOVED_DISPLAY_BYTES + 1])
def test_staged_removed_binary_retains_original_bytes_with_a_recreated_working_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int) -> None:
    git, root = _baseline_repository(tmp_path)
    image = root / "-image.bin"
    original = (b"\x89PNG\r\n\xff\x00" * ((size + 7) // 8))[:size]
    image.write_bytes(original)
    _run_test_git(git, "-C", str(root), "add", "--", image.name)
    _run_test_git(git, "-C", str(root), "commit", "-m", "binary input")
    _run_test_git(git, "-C", str(root), "rm", "--", image.name)
    image.write_bytes(b"new working file")
    dispatch = _dispatch(tmp_path, _scope_data(git, root, "staged", None, ()))
    command = [*artifact_command(dispatch), "removed-blob", "--", image.name]
    result = json.loads(run_command_bytes(command[0], command[1:]).stdout)
    assert result["result"]["encoding"] == "base64"
    assert base64.b64decode(result["result"]["data"], validate=True) == original[:REMOVED_DISPLAY_BYTES]
    if size > REMOVED_DISPLAY_BYTES:
        assert result["result"]["total_bytes"] == size
        assert result["result"]["truncated"] is True
    else:
        assert "truncated" not in result["result"]
    monkeypatch.setattr("review_graph_artifact_read.base64.b64encode", lambda *_args: pytest.fail("compiler replay encoded blob contents for display"))
    receipts = bind_runtime_reads(dispatch, {"commands_executed": [shlex.join(command)]}).artifacts
    assert [proof.identity for proof in receipts] == [regular_file_fingerprint(image.name, original)]
    capture = source_snapshot(json.loads(Path(command[command.index("--capture") + 1]).read_bytes()))
    (proof,) = receipts
    assert proof.comparison == capture.head
    proof.verify_source(capture)
    changed_identity = regular_file_fingerprint(image.name, b"unrelated Git blob")
    altered = ArtifactRead.parse({**asdict(proof), "identity": changed_identity})
    with pytest.raises(ValueError, match="removed file or its comparison changed"):
        altered.verify_source(capture)
    if size > REMOVED_DISPLAY_BYTES:

        def corrupt_suffix(_root: Path, _entry: object, spool: Any) -> None:
            spool.write(original[:-1] + bytes([original[-1] ^ 1]))

        monkeypatch.setattr("review_graph_artifact_read._write_git_blob", corrupt_suffix)
        with pytest.raises(ValueError, match="artifact bytes differ"):
            inspect_artifact(str(dispatch["audit_observations"]["before"]["capture_path"]), ",".join(capture.source_state), "removed-blob", image.name)
        assert bind_artifact_read(shlex.join(command), dispatch) is None


@pytest.mark.parametrize("base_kind", ["absent", "directory", "symlink", "regular"])
def test_removed_blob_selects_first_regular_comparison(tmp_path: Path, base_kind: str) -> None:
    git, root = _baseline_repository(tmp_path)
    added = root / "added.py"
    if base_kind == "directory":
        added.mkdir()
        (added / "child.txt").write_text("directory contents\n")
    elif base_kind == "symlink":
        added.symlink_to("tool.py")
    elif base_kind == "regular":
        added.write_text("base content\n")
    if base_kind != "absent":
        _run_test_git(git, "-C", str(root), "add", "--", added.name)
        _run_test_git(git, "-C", str(root), "commit", "-m", "base entry")
        _run_test_git(git, "-C", str(root), "rm", "-r", "--", added.name)
    added.write_text("branch content\n")
    _run_test_git(git, "-C", str(root), "add", "--", added.name)
    _run_test_git(git, "-C", str(root), "commit", "-m", "branch addition")
    added.unlink()
    capture = _scope_data(git, root, "branch", "HEAD~1", ())
    prefix = artifact_command(_dispatch(tmp_path, capture))
    proof, _bindings, content = inspect_artifact(prefix[-3], prefix[-1], "removed-blob", added.name)
    assert content == ("base content\n" if base_kind == "regular" else "branch content\n")
    assert proof.comparison == capture["merge_base" if base_kind == "regular" else "head"]
    snapshot = source_snapshot(capture)
    proof.verify_source(snapshot)
    altered = ArtifactRead.parse({**asdict(proof), "comparison": capture["head" if base_kind == "regular" else "merge_base"]})
    with pytest.raises(ValueError, match="removed file or its comparison changed"):
        altered.verify_source(snapshot)


def test_staged_archive_reuse_verifies_the_entry_in_each_original_capture(tmp_path: Path) -> None:
    git, root = _baseline_repository(tmp_path)
    archive = root / "evidence.tgz"
    _archive(archive, "original", b"first")
    (root / "other").write_text("pending")
    _run_test_git(git, "-C", str(root), "add", "--", archive.name)
    before = _scope_data(git, root, "staged", None, (archive.name,))
    dispatch = _dispatch(tmp_path, before)
    command = [*artifact_command(dispatch), "archive-list", archive.name]
    bound = bind_artifact_read(shlex.join(command), dispatch)
    assert bound is not None
    proof, _inputs = bound
    _run_test_git(git, "-C", str(root), "add", "other")
    origin = source_snapshot(before)
    target = source_snapshot(_scope_data(git, root, "staged", None, (archive.name,)))
    assert origin.index_fingerprint != target.index_fingerprint
    assert bind_artifact_read(shlex.join(command), dispatch) == bound
    assert run_command_bytes(command[0], command[1:], check=False).returncode == 2
    assert origin.scope_fingerprint == target.scope_fingerprint
    ExternalMetadataTransition(origin, target).verify()
    _archive(archive, "changed", b"second")
    _run_test_git(git, "-C", str(root), "add", "--", archive.name)
    inputs = AuditInputIdentity((), (), (), (), artifact_reads=(proof,))
    inputs.verify_discoveries(origin, target)
    with pytest.raises(ValueError, match="artifact read differs"):
        inputs.verify_discoveries(origin, source_snapshot(_scope_data(git, root, "staged", None, (archive.name,))))
    inconsistent = {**before, "staged_index_base64": ""}
    with pytest.raises(ValueError, match="retained index differs"):
        source_snapshot({**inconsistent, "repository_state_fingerprint": snapshot_fingerprint(inconsistent)})


def test_scope_counts_deleted_and_specialist_reviewed_cpp_sources() -> None:
    paths = ["src/module.cppm", "src/module.ixx", "src/old.hxx", "src/public.hh"]
    capture = {
        "capture_mode": "branch",
        "captured_scope_paths": paths,
        "requested_paths": [],
        "repository_path_fingerprints": {**dict.fromkeys(paths, "present"), "src/old.hxx": "absent", "src/other.hpp": "present", "src/gone.hh": "absent"},
    }
    assert capture_summary(capture, {"C++": {"src/old.hxx", "src/module.cppm"}})["src_directory_files"]["C++"] == {
        "selected": 4,
        "inspected_by_language_specialist": 2,
        "outside_scope": 1,
        "selected_by_state": {"present": 3, "deleted": 0, "other_absent": 1},
        "inspected_by_state": {"present": 1, "deleted": 0, "other_absent": 1},
    }


@pytest.mark.parametrize("codec", ["xz", "zst"])
def test_damaged_compressed_member_fails_through_cli_and_binding(tmp_path: Path, codec: str) -> None:
    git, root = _baseline_repository(tmp_path)
    archive = root / f"evidence.tar.{codec}"
    if codec == "xz":
        lzma = pytest.importorskip("lzma")
        compress, codec_error = lzma.compress, lzma.LZMAError
    else:
        zstd = pytest.importorskip("compression.zstd")
        compress = partial(zstd.compress, options={int(zstd.CompressionParameter.checksum_flag): 1})
        codec_error = zstd.ZstdError
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name in ("first", "second"):
            data = shake_256(name.encode()).digest(512 * 1024)
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    # Damage the first compressed stream after the TAR header is available but before the next member.
    split = 256 * 1024
    compressed = bytearray(compress(raw.getvalue()[:split]))
    compressed[len(compressed) // 2] ^= 0xFF
    archive.write_bytes(compressed + compress(raw.getvalue()[split:]))
    with tarfile.open(archive, "r:*") as tar:
        first = tar.next()
        assert first is not None
        assert first.name == "first"
        with pytest.raises(codec_error):
            tar.getmembers()
    dispatch = _dispatch(tmp_path, _scope_data(git, root, "branch", "HEAD", ()))
    command = [*artifact_command(dispatch), "archive-list", archive.name]
    result = run_command_bytes(command[0], command[1:], check=False)
    assert result.returncode == 2
    assert result.stderr
    assert b"Traceback" not in result.stderr
    assert not bind_runtime_reads(dispatch, {"commands_executed": [shlex.join(command)]}).artifacts


@pytest.mark.parametrize("codec", ["bz2", "lzma"])
def test_listing_verifies_all_compressed_streams(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], codec: str) -> None:
    git, root = _baseline_repository(tmp_path)
    library = pytest.importorskip(codec)
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        for name in ("first", "second"):
            archive.addfile(tarfile.TarInfo(name))
    stream = raw.getvalue()
    # A stream boundary can fall inside the first TAR header. XZ also permits four-byte padding.
    padding = bytes(4) if codec == "lzma" else b""
    path = root / "study.tar"
    path.write_bytes(library.compress(stream[:128]) + padding + library.compress(stream[128:]) + padding)
    dispatch = _dispatch(tmp_path, _scope_data(git, root, "branch", "HEAD", ()))
    prefix = artifact_command(dispatch)
    command = shlex.join([*prefix, "archive-list", path.name])
    monkeypatch.setattr(sys, "argv", [*prefix[-5:], "archive-list", path.name])
    assert artifact_main() == 0
    assert json.loads(capsys.readouterr().out)["result"] == ["first", "second"]
    assert bind_artifact_read(command, dispatch) is not None

    # Simulate a decoder error at the final stream boundary without changing the captured file.
    reader, decoder = (library.LZMAFile, library.LZMADecompressor) if codec == "lzma" else (library.BZ2File, library.BZ2Decompressor)

    def final_stream_failure() -> Any:
        return next(decoders)()

    def fail() -> None:
        msg = "second stream could not be decoded"
        raise OSError(msg)

    decoders = iter((decoder, fail, decoder, fail))
    monkeypatch.setitem(_strict_decoders, reader, final_stream_failure)
    assert artifact_main() == 2
    output = capsys.readouterr()
    assert "second stream" in output.err
    assert not output.out
    assert bind_artifact_read(command, dispatch) is None


def test_archive_cli_and_replay_agree_on_negative_numeric_names(tmp_path: Path) -> None:
    git, root = _baseline_repository(tmp_path)
    _archive(root / "-1", "data", b"x")
    dispatch = _dispatch(tmp_path, _scope_data(git, root, "branch", "HEAD", ()))
    prefix = artifact_command(dispatch)
    for operands in (["archive-list", "-1"], ["archive-list", "--", "-1"], ["--", "archive-list", "-1"]):
        command = [*prefix, *operands]
        assert json.loads(run_command_bytes(command[0], command[1:]).stdout)["result"] == ["data"]
        assert bind_artifact_read(shlex.join(command), dispatch) is not None
    assert bind_artifact_read(shlex.join([*prefix, "archive-list", "--help"]), dispatch) is None


def test_listing_checks_the_gzip_trailer_after_tar_padding(tmp_path: Path) -> None:
    git, root = _baseline_repository(tmp_path)
    path = root / "padded.tgz"
    tar = io.BytesIO()
    with tarfile.open(fileobj=tar, mode="w") as archive:
        archive.addfile(tarfile.TarInfo("member"))
    compressed = gzip.compress(tar.getvalue() + bytes(128 * 1024))
    path.write_bytes(compressed)
    prefix = artifact_command(_dispatch(tmp_path, _scope_data(git, root, "branch", "HEAD", ())))
    assert inspect_artifact(prefix[-3], prefix[-1], "archive-list", path.name)[2] == ["member"]
    path.write_bytes(compressed[:-4])
    dispatch = _dispatch(tmp_path, _scope_data(git, root, "branch", "HEAD", ()))
    command = [*artifact_command(dispatch), "archive-list", path.name]
    assert run_command_bytes(command[0], command[1:], check=False).returncode == 2
    assert bind_artifact_read(shlex.join(command), dispatch) is None


@pytest.mark.parametrize("damage", ["checksum", "zeroed-header"])
def test_listing_rejects_a_corrupt_second_header(tmp_path: Path, damage: str) -> None:
    git, root = _baseline_repository(tmp_path)
    path = root / "two.tar"
    with tarfile.open(path, "w") as archive:
        archive.addfile(tarfile.TarInfo("first"))
        second = tarfile.TarInfo("second")
        second.size = 1
        archive.addfile(second, io.BytesIO(b"x"))
    prefix = artifact_command(_dispatch(tmp_path, _scope_data(git, root, "branch", "HEAD", ())))
    assert inspect_artifact(prefix[-3], prefix[-1], "archive-list", path.name)[2] == ["first", "second"]
    damaged = bytearray(path.read_bytes())
    if damage == "zeroed-header":
        damaged[tarfile.BLOCKSIZE : tarfile.BLOCKSIZE * 2] = bytes(tarfile.BLOCKSIZE)
    else:
        damaged[tarfile.BLOCKSIZE] ^= 1
    path.write_bytes(damaged)
    dispatch = _dispatch(tmp_path, _scope_data(git, root, "branch", "HEAD", ()))
    command = [*artifact_command(dispatch), "archive-list", path.name]
    assert run_command_bytes(command[0], command[1:], check=False).returncode == 2
    assert bind_artifact_read(shlex.join(command), dispatch) is None


def test_git_timeout_is_an_unbound_read_and_a_cli_diagnostic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    git, root = _baseline_repository(tmp_path)
    _archive(root / "input.tar.gz", "data", b"x")
    _run_test_git(git, "-C", str(root), "add", "input.tar.gz")
    dispatch = _dispatch(tmp_path, _scope_data(git, root, "staged", None, ()))
    prefix = artifact_command(dispatch)
    command = [*prefix, "archive-list", "input.tar.gz"]

    def timeout(_root: Path, *args: str) -> bytes:
        raise TimeoutExpired(args, 120)

    monkeypatch.setattr("review_graph_artifact_read._git_bytes", timeout)
    assert bind_artifact_read(shlex.join(command), dispatch) is None
    monkeypatch.setattr(sys, "argv", [*prefix[-5:], "archive-list", "input.tar.gz"])
    assert artifact_main() == 2
    assert "timed out" in capsys.readouterr().err


@pytest.mark.parametrize(
    "invalid",
    [
        {"operation": "archive-lits"},
        {"identity": []},
        {"path": "../a"},
        {"comparison": "a" * 40},
        {"operation": "removed-blob"},
        {"operation": "cargo-manifest"},
        {"extra": 1},
    ],
)
def test_saved_artifact_proofs_require_their_operation_fields(invalid: dict[str, Any]) -> None:
    proof = ArtifactRead("archive-list", "a", regular_file_fingerprint("a", b"input"))
    assert ArtifactRead.parse(asdict(proof)) == proof
    with pytest.raises(ValueError, match="invalid artifact read proof"):
        ArtifactRead.parse({**asdict(proof), **invalid})


@pytest.mark.parametrize(
    ("mode", "error"),
    [
        ("branch", TimeoutExpired("git", 30)),
        ("branch", RuntimeError("git comparison failed")),
        ("staged", TimeoutExpired("git", 30)),
        ("staged", RuntimeError("git index failed")),
        ("staged", None),
    ],
)
def test_failed_comparison_rechecks_only_the_dependent_unit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, error: Exception | None) -> None:
    git, root = _baseline_repository(tmp_path)
    if mode == "branch":
        (root / "tool.py").unlink()
    else:
        _run_test_git(git, "-C", str(root), "rm", "tool.py")
    capture = _scope_data(git, root, mode, "HEAD" if mode == "branch" else None, ())
    command = artifact_command(_dispatch(tmp_path, capture))
    proof, _, _ = inspect_artifact(command[-3], command[-1], "removed-blob", "tool.py")
    owned = ("state.rs", "LICENSE")
    units = [
        {
            "unit_id": path,
            "owned_paths": [path],
            "dependency_paths": ["tool.py"] if path == "state.rs" else [],
            "dependency_uncertainty": "",
            "finding_indices": [],
        }
        for path in owned
    ]
    snapshot = source_snapshot(capture)
    inputs = AuditInputIdentity(owned, owned, (), (), artifact_reads=(proof,))
    transition = AuditReuseTransition("audit", snapshot.source_state, snapshot.source_state, "", "", "", ())

    def fail_lookup(*_args: object) -> bytes:
        if error is None:
            return b""
        raise error

    monkeypatch.setattr("review_graph_artifact_read._git_bytes", fail_lookup)
    decisions = coverage_decisions({"findings": [], "coverage_units": units}, snapshot, snapshot, inputs, transition)
    assert [unit["disposition"] for unit in decisions] == ["recheck", "reused"]
    assert (str(error) if error is not None else "regular blob") in decisions[0]["reason"]
    if mode == "staged":
        with pytest.raises(ValueError, match=r"could not verify staged index|index no longer matches"):
            inspect_artifact(command[-3], command[-1], "removed-blob", "tool.py")


def test_external_manifest_unit_keeps_the_lock_proof(tmp_path: Path) -> None:
    git, root = _baseline_repository(tmp_path)
    lock = root / "Cargo.lock"
    lock.write_text('[[package]]\nname = "fixture"\nversion = "1.0.0"\n')
    manifest = tmp_path / "registry/fixture-1.0.0/Cargo.toml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('[package]\nname = "fixture"\nversion = "1.0.0"\n')
    origin = source_snapshot(_scope_data(git, root, "baseline", None, ()))
    proof = ArtifactRead("cargo-manifest", lock.name, dict(origin.repository_path_fingerprints)[lock.name])
    owned = (lock.name, "tool.py")
    inputs = AuditInputIdentity(
        owned, owned, (str(manifest),), (), runtime_inputs=((str(manifest), digest_bytes(manifest.read_bytes())),), artifact_reads=(proof,)
    )
    units = [
        {
            "unit_id": path,
            "owned_paths": [path],
            "dependency_paths": [str(manifest)] if path == "tool.py" else [],
            "dependency_uncertainty": "",
            "finding_indices": [],
        }
        for path in owned
    ]
    for unchanged in (True, False):
        if not unchanged:
            lock.write_text("version = 3\n")
        target = source_snapshot(_scope_data(git, root, "baseline", None, ()))
        transition = AuditReuseTransition("audit", origin.source_state, target.source_state, "", "", "", ())
        decisions = coverage_decisions({"findings": [], "coverage_units": units}, origin, target, inputs, transition)
        expected = "reused" if unchanged else "recheck"
        assert sorted((unit["unit_id"], unit["disposition"]) for unit in decisions) == [(lock.name, expected), ("tool.py", expected)]


@pytest.mark.parametrize("assigned", [True, False])
def test_archive_dependency_rechecks_only_its_coverage_units(tmp_path: Path, *, assigned: bool) -> None:
    git, root = _baseline_repository(tmp_path)
    archive = root / "data.tar.gz"
    _archive(archive, "first", b"first")
    capture = _scope_data(git, root, "baseline", None, ())
    prefix = artifact_command(_dispatch(tmp_path, capture))
    proof, _, _ = inspect_artifact(prefix[-3], prefix[-1], "archive-list", archive.name)
    origin = source_snapshot(capture)
    _archive(archive, "second", b"second")
    target = source_snapshot(_scope_data(git, root, "baseline", None, ()))
    owned = ("state.rs", "tool.py")
    units = [
        {
            "unit_id": path,
            "owned_paths": [path],
            "dependency_paths": [archive.name] if assigned and path == "state.rs" else [],
            "dependency_uncertainty": "",
            "finding_indices": [],
        }
        for path in owned
    ]
    inputs = AuditInputIdentity(owned, owned, (), (), artifact_reads=(proof,))
    transition = AuditReuseTransition("audit", origin.source_state, target.source_state, "", "", "", ())
    result = coverage_decisions({"findings": [], "coverage_units": units}, origin, target, inputs, transition)
    assert [unit["disposition"] for unit in result] == ["recheck", "reused" if assigned else "recheck"]
    _run_test_git(git, "-C", str(root), "add", "--", archive.name)
    staging = ExternalMetadataTransition(target, source_snapshot(_scope_data(git, root, "baseline", None, ())))
    staging.verify()
    context = {
        "evidence_id": "audit",
        "original_git_context": {"artifact_reads": [asdict(proof)]},
        "units": [{**units[0], "disposition": "recheck"}, {**units[1], "disposition": "reused"}],
    }
    blockers = metadata_audit_blockers({"coverage_reuse": context}, staging, fresh_current=True)
    assert [blocker["path"] for blocker in blockers] == ([] if assigned else [archive.name])
    reconciled = {
        **context,
        "original_git_context": {**context["original_git_context"], "git_dependencies": [{"kind": "index"}]},
        "units": [context["units"][0], {**context["units"][1], "disposition": "instruction-review"}],
        "instruction_reconciliations": [{"unit_id": "tool.py", "disposition": "unchanged"}],
    }
    after_instruction_review = metadata_audit_blockers({"coverage_reuse": reconciled}, staging, fresh_current=True)
    assert any(blocker.get("dependency") == "index" for blocker in after_instruction_review)
    assert [blocker for blocker in after_instruction_review if "path" in blocker] == blockers
    fresh_prefix = artifact_command(_dispatch(tmp_path, _scope_data(git, root, "baseline", None, ())))
    fresh, _, _ = inspect_artifact(fresh_prefix[-3], fresh_prefix[-1], "archive-list", archive.name)
    assert fresh != proof
    assert merge_artifact_reads((fresh,), (proof,), context, str(root)) == ((fresh,) if assigned else (fresh, proof))


def test_continued_audit_preserves_an_unassigned_archive_dependency(tmp_path: Path) -> None:
    git, root = _baseline_repository(tmp_path)
    archive = root / "data.tar.gz"
    _archive(archive, "first", b"first")
    capture = _scope_data(git, root, "baseline", None, ())
    command = artifact_command(_dispatch(tmp_path, capture))
    proof, _, _ = inspect_artifact(command[-3], command[-1], "archive-list", archive.name)
    owned = ("state.rs", "tool.py")
    inputs = AuditInputIdentity(owned, owned, (), (), artifact_reads=(proof,))
    units = [{"unit_id": path, "owned_paths": [path], "dependency_paths": [], "finding_indices": [], "dependency_uncertainty": ""} for path in owned]
    origin = source_snapshot(capture)
    (root / "state.rs").write_bytes(b"pub fn changed() {}\n")
    middle = source_snapshot(_scope_data(git, root, "baseline", None, ()))
    first = AuditReuseTransition("audit", origin.source_state, middle.source_state, "", "", "", ())
    decisions = coverage_decisions({"findings": [], "coverage_units": units}, origin, middle, inputs, first)
    assert [unit["disposition"] for unit in decisions] == ["recheck", "reused"]
    continued = {
        "findings": [],
        "coverage_reuse": {"evidence_id": "audit", "units": decisions, "original_findings": [], "original_git_context": {"artifact_reads": [asdict(proof)]}},
    }
    fresh = replace(inputs, inspected_paths=("state.rs",), inherited_paths=("tool.py",), nearby_contract_owners=(archive.as_posix(),))
    for changed in (False, True):
        if changed:
            _archive(archive, "second", b"second")
        target = source_snapshot(_scope_data(git, root, "baseline", None, ()))
        second = replace(first, source_state=middle.source_state, target_state=target.source_state)
        decisions = coverage_decisions(continued, middle, target, fresh, second)
        assert {unit["owned_paths"][0]: unit["disposition"] for unit in decisions} == dict.fromkeys(owned, "recheck" if changed else "reused")


def _zip_bytes(*names: str) -> bytes:
    stored = io.BytesIO()
    with zipfile.ZipFile(stored, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in names:
            archive.writestr(name, b"data")
    return stored.getvalue()


def test_zip_listing_follows_captured_staging(tmp_path: Path) -> None:
    git, root = _baseline_repository(tmp_path)
    archive = root / "results.zip"
    names = ["evidence/data.csv", "notes.md"]
    archive.write_bytes(_zip_bytes(*names))
    (root / "other").write_text("pending")
    _run_test_git(git, "-C", str(root), "add", archive.name)
    before = _scope_data(git, root, "staged", None, (archive.name,))
    dispatch = _dispatch(tmp_path, before)
    command = [*artifact_command(dispatch), "archive-list", archive.name]
    result = run_command_bytes(command[0], command[1:], check=False)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["result"] == names
    assert not (root / "evidence").exists()
    bound = bind_artifact_read(shlex.join(command), dispatch)
    assert bound is not None
    _run_test_git(git, "-C", str(root), "add", "other")
    origin = source_snapshot(before)
    target = source_snapshot(_scope_data(git, root, "staged", None, (archive.name,)))
    ExternalMetadataTransition(origin, target).verify()
    inputs = AuditInputIdentity((), (), (), (), artifact_reads=(bound[0],))
    inputs.verify_discoveries(origin, target)
    archive.write_bytes(_zip_bytes("different.md"))
    _run_test_git(git, "-C", str(root), "add", archive.name)
    assert run_command_bytes(command[0], command[1:], check=False).returncode == 2
    with pytest.raises(ValueError, match="artifact read differs"):
        inputs.verify_discoveries(origin, source_snapshot(_scope_data(git, root, "staged", None, (archive.name,))))


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        ("../a", "unsafe or nonportable archive path"),
        ("/a", "unsafe archive path"),
        ("a\\b", "unsafe archive path"),
        ("A", "duplicate archive path"),
        ("a/b", "archive file overlaps a directory"),
        ("a//b", "unsafe or nonportable archive path"),
        ("C:bad", "unsafe archive path"),
    ],
)
def test_zip_rejects_ambiguous_members(bad: str, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        _list_verified_archive(io.BytesIO(_zip_bytes("a", bad)))
    if bad not in {"A", "a/b"}:
        with pytest.raises(ValueError, match=reason):
            _list_verified_archive(io.BytesIO(_zip_bytes(bad)))


@pytest.mark.parametrize("size", [65536, 65537, 65538, 65600, 65790, 131073])
def test_zip_drains_deflated_member_after_last_compressed_byte(size: int) -> None:
    stored = io.BytesIO()
    with zipfile.ZipFile(stored, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("report", b"a" * size)
    stored.seek(0)
    assert _list_verified_archive(stored) == ["report"]


def test_zip_refuses_links_and_alternate_directory_records() -> None:
    link = zipfile.ZipInfo("indirect")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    stored = io.BytesIO()
    with zipfile.ZipFile(stored, "w") as archive:
        archive.writestr(link, b"../outside")
    stored.seek(0)
    with pytest.raises(ValueError, match="unsupported member"):
        _list_verified_archive(stored)
    data = _zip_bytes("a" * 20)
    with pytest.raises(ValueError, match="ZIP64 locator"):
        _list_verified_archive(io.BytesIO(data[:-42] + b"PK\x06\x07" + data[-38:]))


def test_zip_integrity_and_inclusive_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    data = _zip_bytes("first", "second")
    for invalid, reason in (
        (data[:-1], "end record"),
        (data + b"x", "end record"),
        (data.replace(b"first", b"other", 1), "local header differs"),
        (data[:36] + bytes([data[36] ^ 1]) + data[37:], "checksum"),
    ):
        with pytest.raises(ValueError, match=reason):
            _list_verified_archive(io.BytesIO(invalid))
    limits = ArchiveLimits(archive_bytes=len(data), members=2, content_bytes=8)
    monkeypatch.setattr("review_graph_artifact_read.ARCHIVE_LIMITS", limits)
    assert _list_verified_archive(io.BytesIO(data)) == ["first", "second"]
    for smaller, message in [(replace(limits, members=1), "member count limit"), (replace(limits, content_bytes=7), "expanded byte limit")]:
        monkeypatch.setattr("review_graph_artifact_read.ARCHIVE_LIMITS", smaller)
        with pytest.raises(ValueError, match=message):
            _list_verified_archive(io.BytesIO(data))
