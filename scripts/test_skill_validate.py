#!/usr/bin/env python3
"""Tests for skill_validate.py."""

import runpy
import shutil
import subprocess
import sys
from types import ModuleType
from typing import TYPE_CHECKING

import pytest
import yaml

import skill_validate

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(
    params=[skill_validate.frontmatter_yaml.PythonSkillLoader, skill_validate.frontmatter_yaml.CSkillLoader]
    if hasattr(skill_validate.frontmatter_yaml, "CSkillLoader")
    else [skill_validate.frontmatter_yaml.PythonSkillLoader]
)
def safe_loader(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise parsing and merge semantics against every available safe implementation."""
    monkeypatch.setattr(skill_validate.frontmatter_yaml, "SAFE_YAML_LOADER", request.param)


def test_import_falls_back_without_libyaml() -> None:
    """An installation without the optional extension still imports and validates."""
    result = subprocess.run(  # noqa: S603 - isolated import probe, no source changes.
        [sys.executable, str(skill_validate.Path(__file__).with_name("import_probe.py")), "yaml"],
        cwd=skill_validate.Path(__file__).parent,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_import_probe_rejects_selection_loaded_during_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = skill_validate.Path(__file__).with_name("import_probe.py")
    selection = "research_repo_tools.selection"
    parse = skill_validate.parse_frontmatter

    def parse_with_import(text: str) -> tuple[dict[str, object] | None, str]:
        monkeypatch.setitem(sys.modules, selection, ModuleType(selection))
        return parse(text)

    monkeypatch.setattr(sys, "argv", [str(probe), "yaml"])
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
    monkeypatch.setattr(skill_validate.frontmatter_yaml, "SAFE_YAML_LOADER", skill_validate.frontmatter_yaml.PythonSkillLoader)
    monkeypatch.setattr(skill_validate, "parse_frontmatter", parse_with_import)
    monkeypatch.delitem(sys.modules, selection, raising=False)
    with pytest.raises(SystemExit, match=r"research_repo_tools\.selection"):
        runpy.run_path(str(probe), run_name="__main__")


@pytest.mark.parametrize("filename", ["SKILL.md", "agents/openai.yaml"])
@pytest.mark.parametrize("content", ["!!python/object:builtins.object {}", "updated: 2026-02-30"])
@pytest.mark.usefixtures("safe_loader")
def test_invalid_yaml_returns_a_diagnostic(tmp_path: Path, filename: str, content: str) -> None:
    """Both input paths diagnose unsafe tags and impossible dates with either loader."""
    skill_dir = tmp_path / "example-skill"
    write_skill(skill_dir, "name: example-skill\ndescription: Example.")
    if filename == "SKILL.md":
        content = f"---\n{content}\n---\n"
    (skill_dir / filename).write_text(content, encoding="utf-8")
    valid, message = skill_validate.validate_skill(skill_dir)
    assert not valid
    assert message.startswith("Invalid YAML")


def write_skill(skill_dir: Path, frontmatter: str, *, include_openai_metadata: bool = True) -> None:
    """Write a minimal skill file."""
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(f"---\n{frontmatter}\n---\n\n# Skill\n", encoding="utf-8")
    if include_openai_metadata:
        agents_dir = skill_dir / "agents"
        agents_dir.mkdir()
        (agents_dir / "openai.yaml").write_text(
            "interface:\n"
            '  display_name: "Example Skill"\n'
            '  short_description: "Validate an example skill"\n'
            f'  default_prompt: "Use ${skill_dir.name} to validate this example."\n',
            encoding="utf-8",
        )


@pytest.mark.usefixtures("safe_loader")
def test_duplicate_interface_prompt_cannot_hide_invalid_metadata(tmp_path: Path) -> None:
    skill_dir = tmp_path / "example-skill"
    write_skill(skill_dir, "name: example-skill\ndescription: Use for tests.")
    path = skill_dir / "agents/openai.yaml"
    original = path.read_text(encoding="utf-8")
    path.write_text(original.replace("interface:\n", "interface:\n  default_prompt: invalid\n"), encoding="utf-8")
    valid, message = skill_validate.validate_skill(skill_dir)
    assert not valid
    assert "Duplicate key in agents/openai.yaml: default_prompt" in message


def test_validate_skill_accepts_minimal_frontmatter(tmp_path: Path) -> None:
    """A skill with name and description is valid."""
    skill_dir = tmp_path / "example-skill"
    write_skill(skill_dir, 'name: example-skill\ndescription: "Use for tests."')

    valid, message = skill_validate.validate_skill(skill_dir)

    assert valid
    assert message == "Skill is valid!"


@pytest.mark.parametrize(
    "relative", ["scripts/test_reader.py", "reader_test.py", "scripts/reader_fixture.py", "conftest.py", "references/fixtures", "scripts/tests"]
)
def test_validate_skill_rejects_regression_material(tmp_path: Path, relative: str) -> None:
    skill = tmp_path / "example-skill"
    write_skill(skill, "name: example-skill\ndescription: Example.")
    path = skill / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix:
        path.touch()
    else:
        path.mkdir()

    valid, message = skill_validate.validate_skill(skill)

    assert not valid
    assert relative in message
    assert "tests/skills/example-skill/" in message


def test_validate_skill_rejects_missing_skill_file(tmp_path: Path) -> None:
    """A skill directory must contain SKILL.md."""
    valid, message = skill_validate.validate_skill(tmp_path / "missing-skill")

    assert not valid
    assert message == "SKILL.md not found"


@pytest.mark.parametrize("case", ["valid", "malformed", "missing-metadata", "removed", "invalid-encoding"])
def test_batch_matches_single_and_reports_every_failure(tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str) -> None:
    """Batch validation retains single-skill semantics and continues after errors."""
    skills = [tmp_path / name for name in ("first-skill", "second-skill")]
    expected = []
    for skill in skills:
        write_skill(skill, f"name: {skill.name}\ndescription: Use for tests.", include_openai_metadata=case != "missing-metadata")
        if case == "malformed":
            (skill / "SKILL.md").write_text("---\nname: [\n---\n", encoding="utf-8")
        elif case == "removed":
            (skill / "SKILL.md").unlink()
        elif case == "invalid-encoding":
            (skill / "SKILL.md").write_bytes(b"\xff")
        assert skill_validate.main([str(skill)]) == (0 if case == "valid" else 1)
        out, err = capsys.readouterr()
        if case == "valid":
            assert (out, err) == ("Skill is valid!\n", "")
        else:
            assert not out
            assert err.strip()
            if case == "invalid-encoding":
                assert "failed to validate skill" in err
                assert "Traceback" not in err
        expected.append(f"{skill}: {out or err}")

    assert skill_validate.main([str(skill) for skill in skills]) == (0 if case == "valid" else 1)
    messages = "".join(expected)
    assert capsys.readouterr() == ((messages, "") if case == "valid" else ("", messages))


def test_repository_batch_preserves_inventory_and_git_state(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Deleted/ignored/nested entrypoints are omitted, while every selected error is reported."""
    git = shutil.which("git")
    assert git is not None

    def run_git(*args: str) -> bytes:
        return subprocess.run([git, "-C", str(tmp_path), *args], check=True, capture_output=True, timeout=10).stdout  # noqa: S603 - isolated fixture Git.

    run_git("init", "-q")
    root = tmp_path / "agents/.agents/skills"
    root.mkdir(parents=True)
    for name in ("tracked", "removed"):
        write_skill(root / name, f"name: {name}\ndescription: Fixture.")
    run_git("add", ".")
    (root / "removed/SKILL.md").unlink()
    (tmp_path / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    for name in ("untracked", "ignored", "malformed", "missing-metadata", "misplaced"):
        write_skill(root / name, f"name: {name}\ndescription: Fixture.", include_openai_metadata=name != "missing-metadata")
    (root / "malformed/SKILL.md").write_text("No frontmatter", encoding="utf-8")
    (root / "misplaced/test_parser.py").touch()
    (root / "tracked/references").mkdir()
    (root / "tracked/references/testing.md").touch()
    external = tmp_path / "tests/skills/tracked"
    external.mkdir(parents=True)
    (external / "test_parser.py").touch()
    write_skill(root / "tracked/nested", "name: nested\ndescription: Fixture.")
    before = (run_git("status", "--porcelain=v1", "-z"), run_git("ls-files", "--stage", "-z"))
    assert skill_validate.main(["--repository", str(tmp_path)]) == 1
    output = capsys.readouterr()
    assert output.out.count("Skill is valid!") == 2
    assert f"{root / 'malformed'}: No YAML frontmatter found" in output.err
    assert f"{root / 'missing-metadata'}: agents/openai.yaml not found" in output.err
    assert f"{root / 'misplaced'}:" in output.err
    assert "test_parser.py" in output.err
    assert "tests/skills/misplaced/" in output.err
    assert all(name not in output.out + output.err for name in ("removed", "ignored", "nested"))
    assert before == (run_git("status", "--porcelain=v1", "-z"), run_git("ls-files", "--stage", "-z"))


def test_repository_inventory_failure_is_not_empty_success(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A directory outside Git cannot silently pass as an empty skill inventory."""
    assert skill_validate.main(["--repository", str(tmp_path)]) == 1
    output = capsys.readouterr()
    assert output.err.startswith("failed to inventory skills:")
    assert not output.out


def test_validate_skill_rejects_malformed_closing_delimiter(tmp_path: Path) -> None:
    """The frontmatter closing delimiter must occupy its complete line."""
    skill_dir = tmp_path / "example-skill"
    write_skill(skill_dir, 'name: example-skill\ndescription: "Use for tests."')
    (skill_dir / "SKILL.md").write_text('---\nname: example-skill\ndescription: "Use for tests."\n---garbage\n', encoding="utf-8")

    valid, message = skill_validate.validate_skill(skill_dir)

    assert not valid
    assert message == "Invalid frontmatter format"


@pytest.mark.parametrize(
    ("directory_name", "frontmatter", "expected_message", "exact_message"),
    [
        pytest.param(
            "example-skill",
            'name: ignored\nname: example-skill\ndescription: "Use for tests."',
            "Duplicate key in frontmatter: name",
            True,
            id="duplicate_frontmatter_key",
        ),
        pytest.param(
            "example-skill",
            'name: example-skill\ndescription: "Use for tests."\nmetadata:\n  nested:\n    yes: first\n    true: second',
            "Duplicate key in frontmatter: true",
            True,
            id="equivalent_nested_frontmatter_keys",
        ),
        pytest.param(
            "example-skill",
            'name: different-skill\ndescription: "Use for tests."',
            "Frontmatter name 'different-skill' must match skill directory 'example-skill'",
            True,
            id="name_that_differs_from_directory",
        ),
        pytest.param("bad-skill", 'name: bad-skill\ndescription: "Use for tests."\nextra: nope', "Unexpected key", False, id="unexpected_frontmatter_key"),
        pytest.param(
            "bad-skill", 'name: bad-skill\ndescription: "Use for tests."\n1: nope', "Frontmatter keys must be strings: 1", True, id="non_string_frontmatter_key"
        ),
        pytest.param("bad-skill", 'name: Bad_Skill\ndescription: "Use for tests."', "hyphen-case", False, id="invalid_name"),
        pytest.param("bad-skill", 'name: ""\ndescription: "Use for tests."', "Name cannot be empty", True, id="empty_name"),
        pytest.param("bad-skill", 'name: bad-skill\ndescription: "Use for <tests>."', "angle brackets", False, id="angle_brackets_in_description"),
        pytest.param("bad-skill", 'name: bad-skill\ndescription: ""', "Description cannot be empty", True, id="empty_description"),
    ],
)
@pytest.mark.usefixtures("safe_loader")
def test_validate_skill_rejects_invalid_frontmatter(tmp_path: Path, directory_name: str, frontmatter: str, expected_message: str, exact_message: bool) -> None:
    """Each malformed frontmatter case retains its original diagnostic contract."""
    skill_dir = tmp_path / directory_name
    write_skill(skill_dir, frontmatter)

    valid, message = skill_validate.validate_skill(skill_dir)

    assert not valid
    if exact_message:
        assert message == expected_message
    else:
        assert expected_message in message


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ("{<<: {owner: inherited}, revision: 1}", {"owner": "inherited", "revision": 1}),
        ("{owner: explicit, <<: {owner: inherited}}", {"owner": "explicit"}),
        ("{<<: [{owner: first}, {owner: second, revision: 1}]}", {"owner": "first", "revision": 1}),
        ("{<<: [&base {owner: first}, {owner: second}, *base]}", {"owner": "first"}),
        ("{<<: [{<<: {owner: base}, owner: local}, {owner: later, extra: kept}]}", {"owner": "local", "extra": "kept"}),
        ('{<<: [{1: number}, {"1": text}]}', {1: "number", "1": "text"}),
        ('{<<: {owner: inherited}, "<<": literal}', {"owner": "inherited", "<<": "literal"}),
        ("{=: literal}", {"=": "literal"}),
    ],
)
@pytest.mark.usefixtures("safe_loader")
def test_parse_frontmatter_preserves_mapping_key_semantics(metadata: str, expected: dict[object, object]) -> None:
    """Merges, explicit overrides, and mapping-context tags retain YAML semantics."""
    frontmatter, message = skill_validate.parse_frontmatter(f"name: example-skill\ndescription: Use for tests.\nmetadata: {metadata}")

    assert message == ""
    assert frontmatter is not None
    assert frontmatter["metadata"] == expected


@pytest.mark.parametrize("merge", ["value", "[{owner: first}, value]"])
@pytest.mark.usefixtures("safe_loader")
def test_parse_frontmatter_rejects_non_mapping_merge_sources(merge: str) -> None:
    frontmatter, message = skill_validate.parse_frontmatter(f"metadata: {{<<: {merge}}}")
    assert frontmatter is None
    assert message.startswith("Invalid YAML in frontmatter:")


@pytest.mark.parametrize(
    ("metadata", "duplicate"),
    [
        ("{<<: {owner: first, owner: second}}", "owner"),
        ("{<<: [{owner: first}, {revision: 1, revision: 2}]}", "revision"),
        ("{<<: {owner: inherited}, owner: first, owner: second}", "owner"),
        ("{<<: {owner: first}, <<: {revision: 1}}", "<<"),
        ('{=: first, "=": second}', "="),
        ("[{owner: first, owner: second}]", "owner"),
        ("!!pairs [{? {owner: first, owner: second}: value}]", "owner"),
        ("!!omap [{? {owner: first, owner: second}: value}]", "owner"),
    ],
)
@pytest.mark.usefixtures("safe_loader")
def test_parse_frontmatter_rejects_explicit_duplicates(metadata: str, duplicate: str) -> None:
    """Merge handling must not hide explicit duplicates in source mappings."""
    frontmatter, message = skill_validate.parse_frontmatter(f"name: example-skill\ndescription: Use for tests.\nmetadata: {metadata}")

    assert frontmatter is None
    assert message == f"Duplicate key in frontmatter: {duplicate}"


@pytest.mark.usefixtures("safe_loader")
def test_parse_frontmatter_accepts_recursive_aliases() -> None:
    """The duplicate scan terminates while preserving recursive YAML values."""
    frontmatter, message = skill_validate.parse_frontmatter("name: example-skill\ndescription: Use for tests.\nmetadata: &metadata {self: *metadata}")

    assert message == ""
    assert frontmatter is not None
    metadata = frontmatter["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["self"] is metadata


@pytest.mark.parametrize("key", ["!!map invalid", "!!seq invalid", "!!set invalid", "[unhashable]"])
@pytest.mark.usefixtures("safe_loader")
def test_parse_frontmatter_rejects_malformed_keys(key: str) -> None:
    """Invalid constructed keys return a validation error rather than an exception."""
    frontmatter, message = skill_validate.parse_frontmatter(f"name: example-skill\ndescription: Use for tests.\nmetadata: {{{key}: value}}")

    assert frontmatter is None
    assert message.startswith("Invalid YAML in frontmatter:")


@pytest.mark.usefixtures("safe_loader")
def test_main_accepts_merged_frontmatter(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Valid merged metadata retains successful CLI output and exit status."""
    skill_dir = tmp_path / "example-skill"
    write_skill(skill_dir, "name: example-skill\ndescription: Use for tests.\nmetadata: {<<: {owner: inherited}, owner: explicit}")

    code = skill_validate.main([str(skill_dir)])

    captured = capsys.readouterr()
    assert code == 0
    assert captured.out == "Skill is valid!\n"
    assert captured.err == ""


@pytest.mark.usefixtures("safe_loader")
def test_main_reports_malformed_tagged_key(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Malformed tagged keys produce a concise CLI failure without a traceback."""
    skill_dir = tmp_path / "example-skill"
    write_skill(skill_dir, "name: example-skill\ndescription: Use for tests.\nmetadata: {!!map invalid: value}")

    code = skill_validate.main([str(skill_dir)])

    captured = capsys.readouterr()
    assert code == 1
    assert captured.out == ""
    assert captured.err.startswith("Invalid YAML in frontmatter:")
    assert "Traceback" not in captured.err


def test_validate_skill_rejects_missing_openai_metadata(tmp_path: Path) -> None:
    """A standalone skill must include user-facing metadata."""
    skill_dir = tmp_path / "example-skill"
    write_skill(skill_dir, 'name: example-skill\ndescription: "Use for tests."', include_openai_metadata=False)

    valid, message = skill_validate.validate_skill(skill_dir)

    assert not valid
    assert message == "agents/openai.yaml not found"


def test_metadata_loader_reports_invalid_utf8(tmp_path: Path) -> None:
    skill_dir = tmp_path / "example-skill"
    write_skill(skill_dir, "name: example-skill\ndescription: Validate this skill.")
    (skill_dir / "agents/openai.yaml").write_bytes(b"\xff")
    valid, message = skill_validate.validate_skill(skill_dir)
    assert not valid
    assert message.startswith("Invalid YAML in agents/openai.yaml:")


@pytest.mark.usefixtures("safe_loader")
def test_metadata_loader_rejects_non_string_top_level_keys(tmp_path: Path) -> None:
    skill_dir = tmp_path / "example-skill"
    write_skill(skill_dir, "name: example-skill\ndescription: Validate this skill.")
    metadata_path = skill_dir / "agents/openai.yaml"
    with metadata_path.open("a", encoding="utf-8") as stream:
        stream.write("1: unexpected\n")
    message = "agents/openai.yaml keys must be strings: 1"
    assert skill_validate.load_openai_metadata(skill_dir) == (None, message)
    assert skill_validate.validate_skill(skill_dir) == (False, message)


@pytest.mark.usefixtures("safe_loader")
def test_validate_skill_uses_first_merged_interface_prompt(tmp_path: Path) -> None:
    """Use the same merge order in agents/openai.yaml and SKILL.md."""
    skill_dir = tmp_path / "example-skill"
    write_skill(skill_dir, "name: example-skill\ndescription: Validate this skill.")
    (skill_dir / "agents/openai.yaml").write_text(
        "interface:\n"
        "  <<: [{default_prompt: 'Use $example-skill.'}, {default_prompt: 'Fallback only.'}]\n"
        "  display_name: Example\n"
        "  short_description: Validate a skill with a merged prompt\n",
        encoding="utf-8",
    )
    assert skill_validate.validate_skill(skill_dir) == (True, "Skill is valid!")


@pytest.mark.parametrize(
    ("description", "prompt", "diagnostic"),
    [
        pytest.param(
            "Too short", "Use $example-skill to validate this example.", "interface.short_description must be 25-64 characters", id="short-description"
        ),
        pytest.param("Validate an example skill", "Validate this example.", "interface.default_prompt must mention $example-skill", id="missing-invocation"),
        pytest.param(
            "Validate an example skill",
            "Use $example-skill-extra to validate this example.",
            "interface.default_prompt must mention $example-skill",
            id="partial-invocation",
        ),
    ],
)
def test_validate_skill_rejects_invalid_ui_metadata(tmp_path: Path, description: str, prompt: str, diagnostic: str) -> None:
    """Invalid UI fields retain their specific diagnostics through file validation."""
    skill_dir = tmp_path / "example-skill"
    write_skill(skill_dir, 'name: example-skill\ndescription: "Use for tests."', include_openai_metadata=False)
    metadata = skill_dir / "agents" / "openai.yaml"
    metadata.parent.mkdir()
    metadata.write_text(f'interface:\n  display_name: "Example Skill"\n  short_description: "{description}"\n  default_prompt: "{prompt}"\n', encoding="utf-8")

    assert skill_validate.validate_skill(skill_dir) == (False, diagnostic)


def test_main_reports_invalid_skill_on_stderr(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Invalid skill diagnostics are written to stderr."""
    skill_dir = tmp_path / "bad-skill"
    write_skill(skill_dir, 'name: bad-skill\ndescription: "Use for <tests>."')

    code = skill_validate.main([str(skill_dir)])

    captured = capsys.readouterr()
    assert code == 1
    assert captured.out == ""
    assert "angle brackets" in captured.err
