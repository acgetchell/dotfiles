"""Consumer checks for dotfiles' public CodeRabbit recipes."""

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from test_support_git import isolated_git
from test_support_tools import executable

REPOSITORY = Path(__file__).resolve().parents[1]


def _consumer(tmp_path: Path, git: str, environment: dict[str, str]) -> tuple[Path, str]:
    """Give the real recipes their own refs, including on detached CI checkouts."""
    root = tmp_path / "review consumer ü"
    root.mkdir()
    for name in ("justfile", "pyproject.toml", "uv.lock", ".python-version", "AGENTS.md", ".coderabbit.yaml"):
        shutil.copy2(REPOSITORY / name, root / name)
    adapter = Path("agents/.agents/skills/local-validation/scripts/review_coverage.py")
    (root / adapter).parent.mkdir(parents=True)
    shutil.copy2(REPOSITORY / adapter, root / adapter)
    (root / "tracked.txt").write_bytes(b"original\n")
    hooks = tmp_path / "empty-hooks"
    hooks.mkdir()
    for arguments in (
        ["init", "--initial-branch=main"],
        ["add", "."],
        ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", "commit", "-qm", "Fixture"],
        ["update-ref", "refs/remotes/origin/main", "HEAD"],
        ["checkout", "--detach", "--quiet"],
    ):
        subprocess.run(  # noqa: S603 - isolated fixture repository; never mutate the actual checkout.
            [git, "-C", str(root), "-c", f"core.hooksPath={hooks}", *arguments], env=environment, capture_output=True, text=True, check=True, timeout=30
        )
    head = subprocess.run(  # noqa: S603 - read the fixture's actual commit for the remote freshness response.
        [git, "-C", str(root), "rev-parse", "HEAD"], env=environment, capture_output=True, text=True, check=True, timeout=30
    ).stdout.strip()
    return root, head


@pytest.mark.parametrize(("recipe", "stale"), [(["review"], False), (["review", "main"], False), (["review-uncommitted"], False), (["review"], True)])
def test_review_recipe_preserves_scope_and_shared_exit_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recipe: list[str], stale: bool) -> None:
    caller_index = tmp_path / "caller-index"
    caller_index.write_bytes(b"preserve the caller's index")
    monkeypatch.setenv("GIT_INDEX_FILE", str(caller_index))
    # Git location overrides take precedence over -C, including in nested uv/just
    # commands. Keep every operation confined to the fixture repository.
    real_git = isolated_git(monkeypatch)
    environment = os.environ.copy()
    root, head = _consumer(tmp_path, real_git, environment)
    log = tmp_path / "review.json"
    executable(tmp_path / "coderabbit", "shared_tool", mode="review", log=log)
    # Model read-only Git inspection, including remote freshness for the default
    # base. Explicit local overrides retain their offline behavior.
    git_log = tmp_path / "git.jsonl"
    git = tmp_path / "git"
    executable(git, "shared_tool", mode="git", log=git_log, head="b" * 40 if stale else head, git=real_git)
    just = shutil.which("just")
    assert just is not None
    environment = {
        **environment,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "UV_PROJECT_ENVIRONMENT": sys.prefix,
        "UV_CACHE_DIR": str(tmp_path / ".uv-cache"),
        "UV_OFFLINE": "1",
    }

    result = subprocess.run([just, *recipe], cwd=root, env=environment, capture_output=True, text=True, check=False, timeout=30)  # noqa: S603

    assert caller_index.read_bytes() == b"preserve the caller's index"
    assert result.returncode != 0
    git_calls = [json.loads(line) for line in git_log.read_text().splitlines()] if git_log.exists() else []
    assert any("ls-remote" in call for call in git_calls) is (recipe == ["review"])
    if stale:
        assert "origin/main is stale" in result.stderr
        assert not log.exists()
        return
    assert "exit code 23" in result.stderr
    arguments = json.loads(log.read_text())
    assert ("--base=origin/main" in arguments) == (recipe == ["review"])
    assert ("--base=main" in arguments) == (recipe == ["review", "main"])
    assert ("--uncommitted" in arguments) == (recipe[0] == "review-uncommitted")
    assert str(root / "AGENTS.md") in arguments
    assert str(root / ".coderabbit.yaml") in arguments
    assert "--agent" in arguments
    assert "--include-untracked" in arguments
    assert "--use-credits" not in arguments


@dataclass
class ReviewConsumer:
    root: Path
    git: str
    just: str

    def change(self, *arguments: str) -> None:
        subprocess.run(  # noqa: S603 - disposable checkout with isolated Git configuration.
            [self.git, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", *arguments],
            cwd=self.root,
            capture_output=True,
            check=True,
            timeout=10,
        )

    def run(self, *recipe: str, files: tuple[str, ...] = (), reused: bool = False, status: str = "review_completed") -> subprocess.CompletedProcess[str]:
        folder = self.root.parent
        log = folder / "review.json"
        log.unlink(missing_ok=True)
        kind = "action_required" if status == "awaiting_confirmation" else "complete"
        event = {"type": kind, "status": status, "findings": 0, "reviewedFiles": files, "reused": reused}
        executable(folder / "coderabbit", "shared_tool", mode="review", log=log, event=event)
        environment = {
            **os.environ,
            "PATH": f"{folder}{os.pathsep}{os.environ['PATH']}",
            "UV_PROJECT_ENVIRONMENT": sys.prefix,
            "UV_CACHE_DIR": str(folder / ".uv-cache"),
            "UV_OFFLINE": "1",
            "XDG_CACHE_HOME": str(folder / "cache"),
            "TMPDIR": str(folder),
        }
        result = subprocess.run([self.just, *recipe], cwd=self.root, env=environment, capture_output=True, text=True, check=False, timeout=30)  # noqa: S603
        if recipe[0] == "review-coverage":
            assert not log.exists()
        else:
            assert log.exists(), result.stderr
            assert {"--fresh", "--gate", "--use-credits"}.isdisjoint(json.loads(log.read_text()))
        return result


@pytest.fixture
def consumer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ReviewConsumer:
    git = isolated_git(monkeypatch)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    just = shutil.which("just")
    assert just is not None
    root, _ = _consumer(tmp_path, git, os.environ.copy())
    checkout = ReviewConsumer(root, git, just)
    checkout.change("remote", "add", "origin", str(root))
    return checkout


def test_reuse_after_staged_edit_and_identical_commit(consumer: ReviewConsumer) -> None:
    """Reproduce #509 with the real locked RRT and an offline provider."""
    path = consumer.root / "review_graph_files.py"
    path.write_bytes(b"before\n")
    consumer.change("add", path.name)
    assert consumer.run("review", files=(path.name,)).returncode == 0
    assert consumer.run("review", reused=True).returncode == 0

    path.write_bytes(b"after!\n")
    consumer.change("add", path.name)
    staged = consumer.run("review", reused=True)
    assert staged.returncode != 0
    assert path.name in staged.stderr
    consumer.change("commit", "-qm", "Preserve staged content")
    committed = consumer.run("review", reused=True)
    assert committed.returncode != 0
    assert path.name in committed.stderr

    assert consumer.run("review", "main", files=(path.name,)).returncode == 0
    assert consumer.run("review-coverage").returncode == 0


def test_incremental_review_requires_each_changed_path(consumer: ReviewConsumer) -> None:
    first = consumer.root / "tracked.txt"
    second = consumer.root / "new name.txt"
    first.write_bytes(b"modified\n")
    assert consumer.run("review", reused=True, files=(first.name,)).returncode != 0
    assert consumer.run("review", files=(first.name,)).returncode == 0
    second.write_bytes(b"new\n")
    assert consumer.run("review", files=(second.name,)).returncode == 0

    first.write_bytes(b"changed again\n")
    second.write_bytes(b"changed too\n")
    partial = consumer.run("review", files=(second.name,))
    assert partial.returncode != 0
    terminal = json.loads(partial.stdout.splitlines()[-1])
    assert terminal["status"] == "incomplete"
    assert [entry["path"] for entry in terminal["unreviewed_files"]] == [first.name]
    assert consumer.run("review-coverage").returncode != 0
    assert consumer.run("review", files=(first.name,)).returncode == 0


def test_uncommitted_selection_survives_staging_and_commit(consumer: ReviewConsumer) -> None:
    tracked = consumer.root / "tracked.txt"
    staged = consumer.root / "staged"
    new = consumer.root / "new"
    tracked.write_bytes(b"unstaged\n")
    staged.write_bytes(b"staged\n")
    consumer.change("add", staged.name)
    new.write_bytes(b"new\n")
    assert consumer.run("review-uncommitted", files=(tracked.name, staged.name, new.name)).returncode == 0
    consumer.change("add", ".")
    consumer.change("commit", "-qm", "Same reviewed snapshot")
    assert consumer.run("review", reused=True).returncode == 0
    assert consumer.run("review-coverage").returncode == 0

    consumer.change("update-index", "--chmod=+x", staged.name)
    mode = consumer.run("review-coverage")
    assert mode.returncode != 0
    assert staged.name in mode.stderr
    tracked.unlink()
    deletion = consumer.run("review-coverage")
    assert deletion.returncode != 0
    assert tracked.name in deletion.stderr


@pytest.mark.parametrize("edit", [b"", b"edit\n"])
def test_reviewed_rename_binds_both_paths_across_commit(consumer: ReviewConsumer, edit: bytes) -> None:
    old = "tracked.txt"
    new = "moved file ü.txt"
    consumer.change("mv", old, new)
    path = consumer.root / new
    path.write_bytes(path.read_bytes() + edit)
    consumer.change("add", new)
    assert consumer.run("review", files=(new,), reused=True).returncode != 0
    reviewed = consumer.run("review", files=(new,))
    assert reviewed.returncode == 0, reviewed.stderr
    consumer.change("commit", "-qm", "Relocate the reviewed file")
    assert consumer.run("review-coverage").returncode == 0

    consumer.change("mv", new, "elsewhere.txt")
    moved = consumer.run("review-coverage")
    assert moved.returncode != 0
    assert old in moved.stderr


def test_rename_cannot_lend_coverage_to_an_unrelated_deletion(consumer: ReviewConsumer) -> None:
    consumer.change("mv", "tracked.txt", "moved.txt")
    consumer.change("rm", ".python-version")
    result = consumer.run("review-uncommitted", files=("moved.txt",))
    assert result.returncode != 0
    assert ".python-version" in result.stderr
    assert "tracked.txt" not in result.stderr
    assert consumer.run("review", files=(".python-version",)).returncode == 0


def test_duplicate_destinations_need_explicit_source_review(consumer: ReviewConsumer) -> None:
    consumer.change("mv", "tracked.txt", "first.txt")
    shutil.copyfile(consumer.root / "first.txt", consumer.root / "second.txt")
    consumer.change("add", "second.txt")
    result = consumer.run("review", files=("first.txt", "second.txt"))
    assert result.returncode != 0
    assert "tracked.txt" in result.stderr


@pytest.mark.parametrize(("sources", "destinations"), [(("a", "b"), ("c",)), (("a",), ("c", "d")), (("a", "b"), ("c", "d"))])
def test_equally_similar_edits_need_explicit_source_review(consumer: ReviewConsumer, sources: tuple[str, ...], destinations: tuple[str, ...]) -> None:
    """Each blob is distinct, but every source matches every destination equally well."""
    for name in (*sources, *destinations):
        (consumer.root / name).write_bytes(b"shared content\n" + name.encode() + b"\n")
    consumer.change("add", *sources)
    consumer.change("commit", "-qm", "Base for edited moves")
    consumer.change("rm", *sources)
    consumer.change("add", *destinations)

    result = consumer.run("review-uncommitted", files=destinations)
    assert result.returncode != 0
    terminal = json.loads(result.stdout.splitlines()[-1])
    assert {entry["path"] for entry in terminal["unreviewed_files"]} == set(sources)
    assert consumer.run("review-uncommitted", files=sources).returncode == 0


@pytest.mark.parametrize("other", [b"unrelated\n", b"original\nbbbb\n"])
def test_edited_move_under_original_name_checks_only_competitors(consumer: ReviewConsumer, other: bytes) -> None:
    old = "tracked.txt"
    new = f"{old}/file"
    consumer.change("rm", old)
    (consumer.root / old).mkdir()
    (consumer.root / new).write_bytes(b"original\naaaa\n")
    (consumer.root / "other").write_bytes(other)
    consumer.change("add", new, "other")

    result = consumer.run("review-uncommitted", files=(new, "other"))
    if other == b"unrelated\n":
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert old in result.stderr


def test_partial_rename_cannot_cover_different_bytes_or_mode(consumer: ReviewConsumer) -> None:
    consumer.change("mv", "tracked.txt", "moved.txt")
    (consumer.root / "moved.txt").write_bytes(b"original\nedit\n")
    partial = consumer.run("review", files=("moved.txt",))
    assert partial.returncode != 0
    assert "tracked.txt" in partial.stderr
    consumer.change("add", "moved.txt")
    assert consumer.run("review", files=("moved.txt",)).returncode == 0
    consumer.change("update-index", "--chmod=+x", "moved.txt")
    assert consumer.run("review-coverage").returncode != 0


def test_partial_staging_and_base_tip_are_bound(consumer: ReviewConsumer) -> None:
    path = consumer.root / "tracked.txt"
    path.write_bytes(b"index\n")
    consumer.change("add", path.name)
    path.write_bytes(b"worktree\n")
    assert consumer.run("review", files=(path.name,)).returncode == 0
    path.write_bytes(b"other index\n")
    consumer.change("add", path.name)
    path.write_bytes(b"worktree\n")
    assert consumer.run("review-coverage").returncode != 0
    consumer.change("add", path.name)
    assert consumer.run("review", files=(path.name,)).returncode == 0
    consumer.change("commit", "-qm", "Reviewed")
    assert consumer.run("review-coverage").returncode == 0
    consumer.change("switch", "-qc", "advanced", "main")
    consumer.change("commit", "--allow-empty", "-qm", "Base tip advances without tree changes")
    consumer.change("checkout", "--detach", "-q", "@{-1}")
    stale = consumer.run("review-coverage", "advanced")
    assert stale.returncode != 0
    assert path.name in stale.stderr


def test_staged_restore_cannot_hide_an_unreviewed_commit(consumer: ReviewConsumer) -> None:
    sibling = consumer.root / "reviewed.txt"
    sibling.write_bytes(b"reviewed\n")
    consumer.change("add", sibling.name)
    assert consumer.run("review", files=(sibling.name,)).returncode == 0
    hidden = consumer.root / "tracked.txt"
    hidden.write_bytes(b"unreviewed\n")
    consumer.change("add", hidden.name)
    consumer.change("commit", "-qm", "Include an unreviewed change")
    consumer.change("restore", "--source=main", "--staged", "--worktree", "--", hidden.name)

    for result in (consumer.run("review-coverage"), consumer.run("review", reused=True)):
        assert result.returncode != 0
        assert hidden.name in result.stderr
        assert sibling.name not in result.stderr
    consumer.change("commit", "-qm", "Remove the unreviewed change")
    assert consumer.run("review-coverage").returncode == 0


def test_reviewed_worktree_cannot_hide_different_committed_bytes(consumer: ReviewConsumer) -> None:
    path = consumer.root / "tracked.txt"
    path.write_bytes(b"B\n")
    consumer.change("add", path.name)
    consumer.change("commit", "-qm", "Baseline branch change")
    path.write_bytes(b"C\n")
    assert consumer.run("review", files=(path.name,)).returncode == 0
    path.write_bytes(b"D\n")
    consumer.change("add", path.name)
    path.write_bytes(b"C\n")
    assert consumer.run("review-coverage").returncode != 0
    consumer.change("commit", "-qm", "Commit different bytes")

    for result in (consumer.run("review-coverage"), consumer.run("review", reused=True)):
        assert result.returncode != 0
        assert path.name in result.stderr
    consumer.change("add", path.name)
    consumer.change("commit", "-qm", "Commit the reviewed bytes")
    assert consumer.run("review-coverage").returncode == 0


@pytest.mark.parametrize(("status", "expected"), [("review_skipped", "failed"), ("awaiting_confirmation", "consent_required")])
def test_skips_and_consent_do_not_create_evidence(consumer: ReviewConsumer, status: str, expected: str) -> None:
    path = consumer.root / "tracked.txt"
    path.unlink()
    result = consumer.run("review", files=(path.name,), status=status)
    assert result.returncode != 0
    assert json.loads(result.stdout.splitlines()[-1])["status"] == expected
    assert consumer.run("review-coverage").returncode != 0


def test_corrupt_receipt_and_changed_instructions_require_new_evidence(consumer: ReviewConsumer) -> None:
    path = consumer.root / "tracked.txt"
    path.unlink()
    consumer.change("add", path.name)
    assert consumer.run("review", files=(path.name,)).returncode == 0
    (payload,) = (consumer.root.parent / "cache").rglob("coverage.json")
    payload.write_bytes(b"{}")
    corrupt = consumer.run("review", reused=True)
    assert corrupt.returncode != 0
    assert path.name in corrupt.stderr

    assert consumer.run("review", files=(path.name,)).returncode == 0
    instructions = consumer.root / "AGENTS.md"
    instructions.write_bytes(b"Different review policy\n")
    changed = consumer.run("review", files=(instructions.name,))
    assert changed.returncode != 0
    assert path.name in changed.stderr
