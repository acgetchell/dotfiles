"""Managed review proof survives project cleanup and follows RRT retention."""

import json
import shlex
import shutil
import sys
from pathlib import Path

import pytest
import review_graph_runtime as runtime
from research_repo_tools import review_clean
from review_graph_files import fsync_directory
from review_graph_starter import STARTER_EXAMPLE, starter_template
from review_graph_store import main, manage
from review_graph_validation_outputs import private_output_blockers
from test_support_review_graph import _run_test_git
from test_support_review_graph_handoffs import _commit_fixture
from test_support_review_graph_lifecycle import _baseline_repository


def _populate_starter_caches(command: str, outside: Path) -> list[Path]:
    """Model uv's internal links and a directory symlink outside the cache."""
    caches = [Path(word.split("=", 1)[1]) for word in shlex.split(command) if word.startswith(("UV_CACHE_DIR=", "XDG_CACHE_HOME="))]
    assert len(caches) == 2
    for cache in caches:
        (cache / "nested").mkdir(parents=True)
        (cache / "nested" / "wheel").write_bytes(b"cached")
        (cache / "linked").hardlink_to(outside)
        (cache / "pointer").symlink_to(outside.parent, target_is_directory=True)
    return caches


def test_managed_evidence_and_project_build_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git, repository = _baseline_repository(tmp_path)
    home = tmp_path / "private tools"
    monkeypatch.setenv("RESEARCH_REPO_TOOLS_HOME", str(home))
    lease = manage("start", repository)
    proof = lease.parents[1] / "proof"
    assert proof.parent.parent == home / "review-runs"
    assert proof.stat().st_mode & 0o077 == 0
    assert (proof.parent / "lease").is_dir()
    assert not review_clean.plan_clean(home)
    with pytest.raises(FileExistsError):
        manage("resume", repository, proof)
    (proof / "capture.json").write_bytes(b"resumable")
    choices = json.loads(STARTER_EXAMPLE.read_bytes())
    choices.update(artifact_root=str(proof / "validation"), ignored_outputs=[{"path": "target", "kind": "build"}])
    capture = {"repository_root": str(repository), "capture_mode": "branch", "captured_scope_paths": ["tool.py"]}
    requirement = starter_template(capture, choices)["validation_requirements"][0]
    assert f"CARGO_TARGET_DIR={repository / 'target'}" in shlex.split(requirement["commands"][0])
    assert requirement["expected_workspace_effects"] == ["target"]
    outside = tmp_path / "unrelated"
    outside.write_bytes(b"preserved")
    caches = _populate_starter_caches(requirement["commands"][0], outside)
    log = proof / "validation" / "ci.log"
    log.write_bytes(b"evidence")
    (repository / "target").mkdir()
    (repository / "target" / "product").write_bytes(b"disposable")
    assert manage("pause", repository, lease) == proof
    shutil.rmtree(repository / "target")
    assert not review_clean.plan_clean(home)
    resumed = manage("resume", repository, proof)
    assert resumed.parents[1] / "proof" == proof
    assert (proof / "capture.json").read_bytes() == b"resumable"
    assert all((cache / "linked").samefile(outside) for cache in caches)
    manage("finish", repository, resumed)
    assert log.read_bytes() == b"evidence"
    assert all(not list(cache.iterdir()) for cache in caches)
    with pytest.raises(ValueError, match="closed"):
        manage("resume", repository, proof)
    assert not review_clean.plan_clean(home)
    live = manage("start", repository).parents[1] / "proof"
    _run_test_git(git, "-C", str(repository), "commit", "--allow-empty", "-m", "supersede")
    plan = review_clean.plan_clean(home)
    assert [item.path for item in plan] == [proof.parent]
    assert proof.exists()
    review_clean.apply_clean(plan)
    assert not proof.exists()
    assert live.exists()
    assert outside.read_bytes() == b"preserved"


@pytest.mark.parametrize("action", ["pause", "finish"])
def test_old_lease_cannot_release_a_resumed_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    _, repository = _baseline_repository(tmp_path)
    monkeypatch.setenv("RESEARCH_REPO_TOOLS_HOME", str(tmp_path / "managed"))
    original = manage("start", repository)
    proof = manage("pause", repository, original)
    resumed = manage("resume", repository, proof)
    with pytest.raises(ValueError, match="lease"):
        manage(action, repository, original)
    assert not (proof.parent / "finished.json").exists()
    with pytest.raises(FileExistsError):
        manage("resume", repository, proof)
    assert manage("finish", repository, resumed) == proof


def test_resume_after_interrupted_empty_lease(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, repository = _baseline_repository(tmp_path)
    monkeypatch.setenv("RESEARCH_REPO_TOOLS_HOME", str(tmp_path / "managed"))
    proof = manage("pause", repository, manage("start", repository))
    lease = proof.parent / "lease"
    lease.mkdir(mode=0o700)
    resumed = manage("resume", repository, proof)
    assert resumed.parent == lease
    receipt = resumed.read_bytes()
    with pytest.raises(FileExistsError):
        manage("resume", repository, proof)
    assert resumed.read_bytes() == receipt
    assert manage("finish", repository, resumed) == proof


@pytest.mark.parametrize("directory", ["lease", "proof", "run"])
def test_resume_reports_issued_receipt_after_sync_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], directory: str
) -> None:
    _, repository = _baseline_repository(tmp_path)
    monkeypatch.setenv("RESEARCH_REPO_TOOLS_HOME", str(tmp_path / "private tools"))
    proof = manage("pause", repository, manage("start", repository))
    lease = proof.parent / "lease"
    target = {"lease": lease, "proof": proof, "run": proof.parent}[directory]

    def fail_after_publication(path: Path) -> None:
        if path == target and any(lease.iterdir()):
            msg = "injected sync failure"
            raise OSError(msg)
        fsync_directory(path)

    with monkeypatch.context() as patch:
        patch.setattr("review_graph_store.fsync_directory", fail_after_publication)
        patch.setattr(sys, "argv", ["review_graph_store.py", "resume", "--repo", str(repository), "--proof", str(proof)])
        with pytest.raises(SystemExit) as error:
            main()
    assert error.value.code == 2
    (receipt,) = lease.iterdir()
    result = capsys.readouterr()
    assert not result.out
    assert "injected sync failure" in result.err
    assert f"pause --lease {shlex.quote(str(receipt))} --quiescent" in result.err
    with pytest.raises(FileExistsError):
        manage("resume", repository, proof)
    assert manage("pause", repository, receipt) == proof
    assert manage("finish", repository, manage("resume", repository, proof)) == proof


def test_recover_private_outputs_preserves_managed_cache_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, repository = _baseline_repository(tmp_path)
    monkeypatch.setenv("RESEARCH_REPO_TOOLS_HOME", str(tmp_path / "managed"))
    lease = manage("start", repository)
    proof = lease.parents[1] / "proof"
    cache = proof / "validation" / "uv-cache"
    outside = tmp_path / "unrelated"
    outside.write_bytes(b"preserved")
    (cache / ".linked").hardlink_to(outside)
    (cache / "pointer").symlink_to(outside)
    grants = {str(cache): "directory"}
    (reason,) = private_output_blockers(grants)
    assert "contents" in reason
    assert "same approved path" in reason

    archive = tmp_path / "prior-cache"
    archive.mkdir(mode=0o700)
    for entry in list(cache.iterdir()):
        entry.rename(archive / entry.name)
    assert not private_output_blockers(grants)
    assert manage("pause", repository, lease) == proof
    resumed = manage("resume", repository, proof)
    assert manage("finish", repository, resumed) == proof
    assert (archive / ".linked").samefile(outside)
    assert (archive / "pointer").is_symlink()
    assert outside.read_bytes() == b"preserved"


def test_store_cli_rejects_a_replaced_cache_before_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _, repository = _baseline_repository(tmp_path)
    monkeypatch.setenv("RESEARCH_REPO_TOOLS_HOME", str(tmp_path / "private tools"))

    def invoke(*args: str) -> Path:
        monkeypatch.setattr(sys, "argv", ["review_graph_store.py", *args, "--repo", str(repository)])
        assert main() == 0
        return Path(capsys.readouterr().out.strip())

    acquired = invoke("start")
    proof = invoke("pause", "--lease", str(acquired), "--quiescent")
    assert proof == acquired.parents[1] / "proof"
    lease = invoke("resume", "--proof", str(proof))
    cache = proof / "validation" / "xdg-cache"
    saved = cache.rename(cache.with_name("saved"))
    cache.mkdir(mode=0o700)
    unrelated = cache / "unrelated"
    unrelated.write_bytes(b"preserve")
    with pytest.raises(SystemExit) as caught:
        invoke("finish", "--lease", str(lease), "--quiescent")
    assert caught.value.code == 2
    assert "identity changed" in capsys.readouterr().err
    assert unrelated.read_bytes() == b"preserve"
    assert lease.exists()
    assert not (proof.parent / "finished.json").exists()
    cache.rename(cache.with_name("replacement"))
    saved.rename(cache)
    assert invoke("finish", "--lease", str(lease), "--quiescent") == proof


@pytest.mark.parametrize("second_commit", [False, True])
def test_store_accepts_only_a_verified_commit_handoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, second_commit: bool) -> None:
    home = tmp_path / "managed"
    monkeypatch.setenv("RESEARCH_REPO_TOOLS_HOME", str(home))
    leases = []
    request, _, _ = _commit_fixture(tmp_path, before_commit=lambda repo: leases.append(manage("start", repo)))
    repository = Path(request["new_capture"]["repository_root"])
    (lease,) = leases
    (proof,) = (home / "review-runs").glob("*/proof")
    request["artifact_store"] = str(proof / "handoff")
    result = runtime.resume_after_authorized_commit(request)
    lifecycle = Path(result["lifecycle_input_path"])
    with pytest.raises(ValueError, match="HEAD"):
        manage("finish", repository, lease)
    invalid = lifecycle.with_name("invalid.json")
    document = json.loads(lifecycle.read_bytes())
    document["plan"]["commit_handoffs"][-1]["commit_handoff"]["authorization"]["user_authorization"] = ""
    invalid.write_text(json.dumps(document))
    with pytest.raises(ValueError, match="authorization"):
        manage("finish", repository, lease, handoff=invalid)
    assert not (proof.parent / "finished.json").exists()
    assert manage("pause", repository, lease, handoff=lifecycle) == proof
    resumed = manage("resume", repository, proof)
    if second_commit:
        _run_test_git(shutil.which("git") or "git", "-C", str(repository), "commit", "--allow-empty", "-m", "move past handoff")
        with pytest.raises(ValueError, match="HEAD"):
            manage("finish", repository, resumed)
        assert manage("pause", repository, resumed) == proof
        assert not resumed.parent.exists()
        assert not (proof.parent / "finished.json").exists()
        with pytest.raises(ValueError, match="HEAD"):
            manage("resume", repository, proof)
        assert not review_clean.plan_clean(home)
        return
    manage("finish", repository, resumed)
    marker = json.loads((proof.parent / "finished.json").read_bytes())
    assert marker["commit"] == request["previous_capture"]["head"]
    assert marker["handoff"] == {"from": marker["commit"], "to": request["new_capture"]["head"], "verified": True}
    assert not review_clean.plan_clean(home)
    _run_test_git(shutil.which("git") or "git", "-C", str(repository), "commit", "--allow-empty", "-m", "supersede handoff")
    assert [entry.path for entry in review_clean.plan_clean(home)] == [proof.parent]


def test_substituted_proof_or_store_cannot_receive_completion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, repository = _baseline_repository(tmp_path)
    home = tmp_path / "private"
    monkeypatch.setenv("RESEARCH_REPO_TOOLS_HOME", str(home))
    lease = manage("start", repository)
    proof = lease.parents[1] / "proof"
    original = proof.rename(proof.with_name("original"))
    shutil.copytree(original, proof)
    with pytest.raises(ValueError, match="identity"):
        manage("finish", repository, lease)
    assert not (proof.parent / "finished.json").exists()
    with pytest.raises(ValueError, match="managed"):
        manage("finish", repository, tmp_path / "elsewhere")
    store = home / "review-runs"
    moved = store.rename(home / "other")
    store.symlink_to(moved, target_is_directory=True)
    with pytest.raises(ValueError, match="managed"):
        manage("start", repository)
    assert not review_clean.plan_clean(home)


def test_resume_verifies_ownership_after_acquisition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, repository = _baseline_repository(tmp_path)
    monkeypatch.setenv("RESEARCH_REPO_TOOLS_HOME", str(tmp_path / "managed"))
    lease = manage("start", repository)
    proof = manage("pause", repository, lease)
    original = proof.rename(proof.with_name("saved"))
    proof.symlink_to(original, target_is_directory=True)
    with pytest.raises(ValueError, match="unsafe managed review directory"):
        manage("resume", repository, proof)
    assert not (proof.parent / "lease").exists()
    assert (original / "owner.json").is_file()
