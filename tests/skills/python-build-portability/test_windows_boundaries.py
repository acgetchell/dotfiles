"""Exercise the Windows portability guide's examples on POSIX and Windows."""

import json
import os
import shutil
import subprocess
import sys
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture
def project_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    with TemporaryDirectory(dir=tmp_path) as directory:
        monkeypatch.setenv("PROJECT_ROOT", directory)
        yield Path(directory)


def test_project_cwd_restored_before_teardown(project_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = Path.cwd()
    with monkeypatch.context() as local:
        local.chdir(project_root)
        assert Path.cwd().samefile(project_root)
    assert Path.cwd() == original
    assert Path(os.environ["PROJECT_ROOT"]).samefile(project_root)


def test_nested_cwd_restored_after_error(project_root: Path) -> None:
    nested = project_root / "src"
    nested.mkdir()

    def read_missing_file() -> None:
        with chdir(nested):
            assert Path.cwd().samefile(nested)
            Path("missing").read_bytes()

    original = Path.cwd()
    with pytest.raises(FileNotFoundError, match="missing"):
        read_missing_file()
    assert Path.cwd() == original


def test_windows_check_after_editing_nested_helper(tmp_path: Path) -> None:
    ty = Path(sys.executable).with_name("ty.exe" if os.name == "nt" else "ty")
    helper = tmp_path / "launcher.py"

    def check(expression: str) -> subprocess.CompletedProcess[str]:
        helper.write_text(
            "import os\nimport sys\n\n"
            "def process_group() -> int | None:\n"
            "    def read_group() -> int | None:\n"
            f"        return {expression}\n"
            "    return read_group()\n",
            encoding="utf-8",
        )
        return subprocess.run(  # noqa: S603
            [ty, "check", "--python-platform", "win32", "--error", "all", "--no-force-exclude", "--no-respect-ignore-files", helper],
            cwd=tmp_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
            timeout=30,
        )

    baseline = check("None")
    assert baseline.returncode == 0, baseline.stdout
    edited = check("os.getpgrp()")
    assert edited.returncode == 1, edited.stdout
    assert "Module `os` has no member `getpgrp`" in edited.stdout, edited.stdout
    guarded = check('None if sys.platform == "win32" else os.getpgrp()')
    assert guarded.returncode == 0, guarded.stdout


def test_generated_justfile(tmp_path: Path) -> None:
    just = shutil.which("just")
    assert just is not None
    path = r"C:\apps with spaces\python.exe"
    shutil.copyfile(Path(__file__).with_name("just_arguments.py"), tmp_path / "just_arguments.py")
    # Pass the recipe line to Python as a script path, with no intervening shell.
    (tmp_path / "justfile").write_text(
        'set shell := ["python", "-I"]\n'
        'set windows-shell := ["python", "-I"]\n'
        "set positional-arguments\n"
        f"probe status target='{path}':\n    @just_arguments.py\n",
        encoding="utf-8",
    )
    for status in (0, 37):
        result = subprocess.run([just, "probe", str(status)], cwd=tmp_path, capture_output=True, text=True, check=False, timeout=30)  # noqa: S603
        assert result.returncode == status, result.stderr
        assert json.loads(result.stdout) == [path]
