"""Exercise scanner ownership and production path filters with the pinned tools."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from research_repo_tools import config, semgrep

REPOSITORY = Path(__file__).resolve().parents[1]


def test_windows_ci_runs_the_native_engine_fixtures() -> None:
    workflow = yaml.safe_load((REPOSITORY / ".github/workflows/ci.yml").read_text())
    steps = workflow["jobs"]["validation-timing"]["steps"]
    windows_commands = [step.get("run", "") for step in steps if step.get("if") == "runner.os == 'Windows'"]
    assert "uv run --locked --group dev research-repo-tools semgrep check-fixtures" in windows_commands


def _check_paths(root: Path, ids: list[str], expected: dict[str, list[int]], monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the shared count checker with the fixture tree as the production root."""
    for name in ("pyproject.toml", "uv.lock", ".python-version"):
        shutil.copyfile(REPOSITORY / name, root / name)
    rules = semgrep.rules(REPOSITORY / "semgrep.yaml")
    (root / "semgrep.yaml").write_text(yaml.safe_dump({"rules": [rules[name] for name in ids]}))
    counts = {(root / "inputs" / path).resolve(): dict(zip(ids, row, strict=True)) for path, row in expected.items()}
    policy = config.SemgrepSettings(config="semgrep.yaml", fixtures="inputs", cwd="inputs", namespace="dotfiles.", counts=counts)
    if "SSL_CERT_FILE" not in os.environ and Path("/etc/ssl/cert.pem").is_file():
        monkeypatch.setenv("SSL_CERT_FILE", "/etc/ssl/cert.pem")
    assert semgrep.check(config.Config(root=root, semgrep=policy)) == 0


def test_production_path_filters_cover_every_owned_rule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise real review-graph paths and the retired workflow token policy."""
    source = """def compile_review():
    return {"record_type": "review"}

def _compile_review():
    return {"record_type": "review"}

def _compile_independent_native():
    return {"record_type": "review"}

def recover_validation_launch(path, value):
    path.write_text(value)

def parse(value, items):
    return next(items), value in {True, None}
"""
    owned = "agents/.agents/skills/review-graph/scripts"
    expected = {
        f"{owned}/review_graph_runtime.py": [1, 3, 1, 1, 0],
        f"{owned}/test_runtime.py": [0, 0, 0, 0, 0],
        f"{owned}/other.py": [1, 0, 0, 1, 0],
        "scripts/review_graph_runtime.py": [0, 0, 0, 0, 0],
        ".github/workflows/dependabot-auto-merge.yml": [0, 0, 0, 0, 1],
        "docs/dependabot-auto-merge.yml": [0, 0, 0, 0, 0],
    }
    # Explicit counts below depend on the rule identity, never its configuration order.
    ids = [
        "dotfiles.review-graph.no-bare-next",
        "dotfiles.review-graph.compiler-uses-canonical-normalizer",
        "dotfiles.review-graph.recovery-publication-must-be-atomic",
        "dotfiles.review-graph.boolean-membership-is-not-type-check",
        "dotfiles.github-actions.no-retired-coderabbit-token",
    ]
    for fixture in expected:
        path = tmp_path / "inputs" / fixture
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source if path.suffix == ".py" else "env:\n  GH_TOKEN: ${{ secrets.CODERABBIT_REVIEW_TOKEN }}\n")
    _check_paths(tmp_path, ids, expected, monkeypatch)


def test_python315_policy_and_consolidated_lock_rule_cover_production_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise aliases, owned paths, exclusions, and both uv subcommands."""
    ids = [
        "dotfiles.python315.no-global-lazy-imports",
        "dotfiles.skills.safe-yaml-loader",
        "dotfiles.python315.no-global-jit-default",
        "dotfiles.tooling.uv-run-locked",
    ]
    assert "dotfiles.github-actions.uv-sync-locked-in-workflows" not in semgrep.rules(REPOSITORY / "semgrep.yaml")
    python = """import sys as runtime
import yaml as parser
from yaml import FullLoader
runtime.set_lazy_imports("all")
parser.CFullLoader("")
getattr(parser, "CLoader", parser.SafeLoader)("")
FullLoader("")
"""
    option_cases = {
        "uv run >run.log --locked python task.py": 0,
        "uv run > >(cat) --locked python task.py": 0,
        "uv run --env-file <(printf 'NAME=value') --locked python task.py": 0,
        "uv run > >(printf --locked) python task.py": 1,
        "uv run --env-file <(printf --locked) python task.py": 1,
        "uv run --locked>(cat) python task.py": 1,
        "uv run 2>&1 --locked python task.py": 0,
        'uv run < "input & data" --locked python task.py': 0,
        "uv run > --locked python task.py": 1,
        "uv run >output.log python task.py && uv sync --locked": 1,
        'uv run "--locked" python': 0,
        "uv sync '--locked'": 0,
        'uv run > "--locked" python': 1,
        "uv run --project $(pwd) --locked python": 0,
        'uv run --project "$(pwd)" --locked python': 0,
        "uv run --project $(pwd) python": 1,
        'uv run --project $(dirname "$(pwd)") --locked python': 0,
        "uv run --project $(printf --locked) python": 1,
        "uv run ${UV_ARGS:- --locked } python": 1,
        "uv run ${UV_ARGS:- --no-sync } --locked python": 0,
        "uv run $UV_ARGS --locked python": 0,
        'uv run --project "${PROJECT//{/}" --locked python task.py': 0,
        'uv run --python "3.$((14 + 1))" --locked python -V': 0,
        'uv run --python "3.$((14 + (2 - 1)))" --locked python -V': 0,
        'uv run --python "3.$((14 + (2 - 1)))" python -V': 1,
        "uv run ${UV_ARGS:-$(: } --locked)} python": 1,
        "uv run ${UV_ARGS:-$(: } --locked)} --locked python": 0,
        "uv run `printf --locked` python": 1,
    }
    commands = f"""export PYTHON_JIT := "1"
export PYTHON_JIT := '1' # enable JIT
export PYTHON_JIT := "0" # keep the default
uv sync
uv run pytest
PYTHON_JIT=1 uv sync --locked
UV_CACHE_DIR="cache" uv run --locked pytest
exec uv run pytest
exec uv run --locked pytest
"$uv_executable" run pytest
"$uv_executable" run --locked pytest
@uv sync
@uv sync --locked
*) exec uv run python program.py ;;
*) exec uv run --locked python program.py ;;
if (cd "$DOTFILES_DIR" && DOTFILES_DIR="$DOTFILES_DIR" uv run python scripts/stow_verify.py); then
if (cd "$DOTFILES_DIR" && DOTFILES_DIR="$DOTFILES_DIR" uv run --locked python scripts/stow_verify.py); then
if (cd "$DOTFILES_DIR" && uv sync --locked); then
uv run --locked&& echo done
uv sync --locked; echo done
uv sync --locked|cat
uv run python task.py && uv sync --locked;
uv sync # documented --locked
uv run python task.py 'literal --locked text'
uv run --with "foo;bar" --locked python task.py
uv run --with 'foo&&bar' --locked python task.py
{"\n".join(option_cases)}
bash bin/linux-review.sh exec uv run python scripts/profile_doctor.py
bash bin/linux-review.sh exec uv run --locked python scripts/profile_doctor.py
exec bash bin/linux-review.sh exec uv run --no-sync python scripts/profile_doctor.py
exec bash bin/linux-review.sh exec uv run --locked --no-sync python scripts/profile_doctor.py
"""
    owned = "agents/.agents/skills/review-graph/scripts"
    expected = {
        "scripts/skill_validate.py": [1, 3, 0, 0],
        "scripts/linux_review.py": [1, 0, 0, 0],
        "scripts/test_runtime.py": [0, 0, 0, 0],
        f"{owned}/capture_scope.py": [1, 0, 0, 0],
        f"{owned}/review_graph_frontmatter.py": [1, 3, 0, 0],
        f"{owned}/test_runtime.py": [0, 0, 0, 0],
        "docs/runtime.py": [0, 0, 0, 0],
        "justfile": [0, 0, 2, 24],
        "bin/check.sh": [0, 0, 0, 24],
        ".github/workflows/check.yml": [0, 0, 0, 24],
        "docs/example.sh": [0, 0, 0, 0],
    }
    for name in expected:
        path = tmp_path / "inputs" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(python if path.suffix == ".py" else commands)
    # Separate fixtures prevent a false positive from offsetting a missed command.
    for index, (command, count) in enumerate(option_cases.items()):
        name = f"bin/option-{index}.sh"
        (tmp_path / "inputs" / name).write_text(command + "\n")
        expected[name] = [0, 0, 0, count]
    _check_paths(tmp_path, ids, expected, monkeypatch)


def _zizmor_finding_ids(path: Path) -> set[str]:
    """Run the pinned offline audit with the repository's regular persona."""
    executable = shutil.which("zizmor")
    assert executable is not None
    result = subprocess.run(  # noqa: S603
        [
            executable,
            "--offline",
            "--persona",
            "regular",
            "--no-config",
            "--no-progress",
            "--format",
            "json",
            "--cache-dir",
            str(path.parent / "cache"),
            str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode in {0, 10, 11, 12, 13, 14}, result.stderr
    return {finding["ident"] for finding in json.loads(result.stdout)}


@pytest.mark.parametrize("form", ["named", "shorthand", "reusable"])
def test_zizmor_owns_sha_pinning(tmp_path: Path, form: str) -> None:
    """Removing the Semgrep duplicate preserves the gate for every workflow form."""
    sha = "1111111111111111111111111111111111111111"
    prefix = "name: Audit\non: workflow_dispatch\npermissions: {}\njobs:\n  check:\n"
    if form == "reusable":
        source = (REPOSITORY / ".github/workflows/dependabot-auto-merge.yml").read_text()
        sha = source.split("dependabot-approve.yml@", 1)[1].split()[0]
    else:
        prefix += "    runs-on: ubuntu-latest\n    steps:\n"
        prefix += "      - name: Setup\n        " if form == "named" else "      - "
        source = prefix + f"uses: actions/setup-python@{sha} # v7.0.0\n"
    path = tmp_path / "workflow.yml"
    for revision, expected in ((sha, False), ("v7", True)):
        path.write_text(source.replace(sha, revision))
        assert ("unpinned-uses" in _zizmor_finding_ids(path)) is expected


@pytest.mark.parametrize(
    "declaration",
    ["on:\n  {event}:\n", "on: {event}\n", "on: [push, {event}]\n", "on:\n  - {event}\n", '"on":\n  "{event}":\n'],
    ids=["mapping", "scalar", "flow-list", "block-list", "quoted"],
)
def test_zizmor_owns_dangerous_triggers(tmp_path: Path, declaration: str) -> None:
    """Retain each retired Semgrep trigger case and its compliant counterpart."""
    path = tmp_path / "workflow.yml"
    job = "permissions: {}\njobs:\n  check:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n"
    for event, expected in (("pull_request", False), ("pull_request_target", True)):
        path.write_text("name: Audit\n" + declaration.format(event=event) + job)
        assert ("dangerous-triggers" in _zizmor_finding_ids(path)) is expected
