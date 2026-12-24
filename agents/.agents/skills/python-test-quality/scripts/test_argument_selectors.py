"""Demonstrate missed injections and counts without executing historical argv."""

import sys
from pathlib import Path

import protocol_fixture as doubles
import pytest
from argument_selectors import main, selectors


def test_unchanged_selectors_depend_on_removed_arguments() -> None:
    old = ["python", "-I", "-c", "import fixture_dependency"]
    current = ["python", "-I", "verify.py", "dependency"]
    assert {name for name, _line in selectors(Path(doubles.__file__), old[-1:])} == {"record", "inject_failure"}
    assert {name for name, _line in selectors(Path(doubles.__file__), ["fixture_dependency"])} == {"record", "inject_failure"}
    assert not selectors(Path(doubles.__file__), current[-2:])
    assert doubles.unrelated("fixture_dependency")
    with pytest.raises(RuntimeError, match="verification failed"):
        doubles.inject_failure(old)
    doubles.inject_failure(current)
    previous_calls: list[list[str]] = []
    current_calls: list[list[str]] = []
    for _ in range(2):
        doubles.record(old, previous_calls)
        doubles.record(current, current_calls)
    assert previous_calls == [old, old]
    assert current_calls == []


def test_incomplete_selection_still_reports_other_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    missing, broken = tmp_path / "missing.py", tmp_path / "broken.py"
    broken.write_bytes(b"def (")
    monkeypatch.setattr(sys, "argv", ["selectors", "--removed", "fixture_dependency", str(missing), str(broken), doubles.__file__])
    assert main() == 2
    output = capsys.readouterr()
    assert "FileNotFoundError" in output.err
    assert "SyntaxError" in output.err
    assert str(missing) in output.err
    assert str(broken) in output.err
    assert [line.split()[-1] for line in output.out.splitlines()] == ["inject_failure", "record"]


def test_exact_argv_match_attributes_nested_double_once(tmp_path: Path) -> None:
    path = tmp_path / "test_unmodified.py"
    path.write_bytes(
        b"def test_verify():\n"
        b"    def capture(cmd):\n"
        b"        return cmd[1:] == ['-I', '-c', 'import fixture_dependency']\n"
        b"    assert label == 'import fixture_dependency'\n"
    )
    assert selectors(path, ["import fixture_dependency"]) == [("capture", 3)]


@pytest.mark.parametrize(
    "expression",
    [
        'command[-1] in {"import fixture_dependency"}',
        'any(piece == "fixture_dependency" for token in command for piece in token.split())',
        'any(any("fixture_dependency" in piece for piece in token.split()) for token in command)',
        'any("fixture_dependency" in token for _, token in enumerate(command))',
        'any("fixture_dependency" in token for [_, token] in enumerate(command))',
    ],
)
def test_selector_tracks_only_the_command(tmp_path: Path, expression: str) -> None:
    path = tmp_path / "double.py"
    unrelated = expression.replace("command", "labels")
    path.write_text(f"def capture(command):\n    return {expression}\ndef unrelated(labels):\n    return {unrelated}\n", encoding="utf-8")
    assert selectors(path, ["import fixture_dependency"]) == [("capture", 2)]


@pytest.mark.parametrize(
    ("iterable", "expected"),
    [
        ("[command for command in labels]", []),
        ("[piece for piece in command]", [("capture", 2)]),
        ("[command for command in command]", [("capture", 2)]),
        ("[item for command in labels for item in command]", []),
        ("[part for command in labels for part in request.command]", [("capture", 2)]),
        ("[part for command in labels for part in request.labels]", []),
    ],
)
def test_nested_comprehension_reads_only_visible_arguments(tmp_path: Path, iterable: str, expected: list[tuple[str, int]]) -> None:
    path = tmp_path / "double.py"
    path.write_text(f'def capture(command, labels, request):\n    return any("fixture_dependency" in token for token in {iterable})\n', encoding="utf-8")
    assert selectors(path, ["import fixture_dependency"]) == expected


def test_comprehension_target_does_not_escape_or_shadow_unrelated_items(tmp_path: Path) -> None:
    path = tmp_path / "double.py"
    path.write_bytes(
        b"def check(command, labels):\n    hits = [token for token in command]\n    return any('fixture_dependency' in token for token in labels)\n"
    )
    assert selectors(path, ["import fixture_dependency"]) == []


@pytest.mark.parametrize(
    ("target", "items", "expected"), [("token", "command", [("capture", 4)]), ("token", "labels", []), ("command", "labels", [("capture", 4)])]
)
def test_loop_binding_after_possible_zero_iterations(tmp_path: Path, target: str, items: str, expected: list[tuple[str, int]]) -> None:
    path = tmp_path / "double.py"
    path.write_text(
        f'def capture(command, labels):\n    for {target} in {items}:\n        pass\n    return "fixture_dependency" in {target}\n', encoding="utf-8"
    )
    assert selectors(path, ["import fixture_dependency"]) == expected


@pytest.mark.parametrize(("iterable", "expected"), [("command", [("capture", 4), ("capture", 7)]), ("labels", [("capture", 7)])])
def test_loop_carried_target_matches_each_comparison_once(tmp_path: Path, iterable: str, expected: list[tuple[str, int]]) -> None:
    path = tmp_path / "double.py"
    path.write_text(
        "def capture(command, labels):\n"
        "    token = None\n"
        "    for _ in range(2):\n"
        '        if token == "fixture_dependency": return True\n'
        f"        for token in {iterable}: pass\n"
        "        for arg in command:\n"
        '            if arg == "fixture_dependency": return True\n',
        encoding="utf-8",
    )
    assert selectors(path, ["import fixture_dependency"]) == expected


def test_unpacked_loop_variables_distinguish_arguments_from_labels(tmp_path: Path) -> None:
    path = tmp_path / "double.py"
    path.write_bytes(
        b"def check(argv, labels):\n"
        b"    for _, token in enumerate(argv):\n"
        b"        if 'fixture_dependency' in token: return True\n"
        b"    for _, label in enumerate(labels):\n"
        b"        if 'fixture_dependency' in label: return False\n"
    )
    assert selectors(path, ["import fixture_dependency"]) == [("check", 3)]
