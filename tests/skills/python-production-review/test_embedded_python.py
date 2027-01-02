"""Regression inputs are parsed as data and never evaluated."""

import subprocess
import sys
from pathlib import Path

import embedded_python
import pytest
from embedded_python import Finding, ShellPlatform, inspect_source

CHECK = Path(embedded_python.__file__)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        pytest.param(b'["env", "uv", "run", "--python", "python3", "--", "python", "-c", code]', [Finding(1, 1, "python -c", dynamic=True)], id="uv-selector"),
        pytest.param(b'["env", "echo", "python", "-c", data]', [], id="echo-argument"),
        pytest.param(b'["poetry", "run", "echo", "python", "-c", code]', [], id="poetry-data"),
        pytest.param(b'["poetry", "run", "python", "-c", code]', [Finding(1, 1, "python -c", dynamic=True)], id="poetry-python"),
        pytest.param(b'["uv", "pip", "install", "python", "-c", data]', [], id="uv-pip-data"),
        pytest.param(b'["/usr/bin/env", "-u", "python", "--", "A=1", sys.executable, "-c", code]', [Finding(1, 1, "python -c", dynamic=True)], id="unset"),
        pytest.param(b'["env", "-C", root, "PATH=/bin", "env", "echo", "python", "-c", data]', [], id="nested-env"),
        pytest.param(b'["uv", "run", "env", "-C", root, f"A={value}", "python", "-c", code]', [Finding(1, 1, "python -c", dynamic=True)], id="uv-env"),
        pytest.param(b'["env", "-S", "python -I", "-c", "print(1)"]', [Finding(1, 1, "python -c", dynamic=False)], id="split-string"),
        pytest.param(b'["env", "--split-string=echo python", "-c", data]', [], id="split-data"),
        pytest.param(b'["env", f"ROOT={root}", "uv", "run", "named.py", "python", "-c", data]', [], id="script-arguments"),
    ],
)
def test_env_preserves_the_command_boundary(argv: bytes, expected: list[Finding]) -> None:
    assert inspect_source(b"subprocess.run(" + argv + b")", Path("driver.py")) == expected


def test_uv_run_consumes_the_interpreter_selector_before_the_command() -> None:
    data = b"""\
subprocess.run(["uv", "run", "--python", sys.executable, "--", "python", "-c", code])
subprocess.run(["uv", "run", "-p", "/opt/bin/python", "--locked", "python3", "-c", "print(1)"])
subprocess.run(["uv", "run", "--python=3.15", "--group", "dev", sys.executable], input=code)
"""
    assert inspect_source(data, Path("driver.py")) == [
        Finding(1, 1, "python -c", dynamic=True),
        Finding(2, 2, "python -c", dynamic=False),
        Finding(3, 3, "python stdin", dynamic=True),
    ]


def test_uv_run_does_not_treat_script_arguments_as_a_command() -> None:
    data = b"""\
subprocess.run(["uv", "run", "--python", sys.executable, "--", "named.py", "-c", data])
subprocess.run(["uv", "run", "named.py", "python", "-c", data])
subprocess.run(["uv", "run", "--python", sys.executable, "--version"], input=data)
subprocess.run(["uv", "run", "-m", "tool", "python", "-c", data])
"""
    assert inspect_source(data, Path("driver.py")) == []


def test_uv_run_with_global_options_separates_tool_and_command_arguments() -> None:
    data = b"""\
prefix = ["uv", "--offline", "--project", root, "run", "--python", sys.executable]
subprocess.run([*prefix, "--", "python", "-c", code])
subprocess.run(["uv", "--offline", "run", "--", "tool", "python", "-c", data])
"""
    assert inspect_source(data, Path("driver.py")) == [Finding(2, 2, "python -c", dynamic=True)]


def test_uv_run_keeps_implicit_python_inputs_after_a_selector() -> None:
    data = b"""\
prefix = ["uv", "run", "--python", sys.executable]
subprocess.run([*prefix, "-"], input=code)
script = root / "generated.py"
script.write_text(code)
subprocess.run([*prefix, "--", script, "-c", data])
subprocess.run([*prefix, "named.py", "-c", data])
"""
    assert inspect_source(data, Path("driver.py")) == [Finding(2, 2, "python stdin", dynamic=True), Finding(4, 5, "generated script", dynamic=True)]


def test_attached_options_respect_the_interpreter_boundary() -> None:
    data = b"""\
subprocess.run([sys.executable, "-cprint(1)"])
subprocess.run(["python", "-Icprint(2)"])
subprocess.run(["python", "-mtool", "-c", "data"])
subprocess.run(["python", "-mjson.tool"], input=data)
subprocess.run(["python", "-VV"], input=data)
subprocess.run(["python", "-Wignore", "-Xdev", "-c", code])
"""
    assert inspect_source(data, Path("driver.py")) == [
        Finding(1, 1, "python -c", dynamic=False),
        Finding(2, 2, "python -c", dynamic=False),
        Finding(6, 6, "python -c", dynamic=True),
    ]


def test_keyword_write_and_subprocess_arguments() -> None:
    data = b'program.write_text(data="print(1)")\nsubprocess.run(args=[sys.executable, program])\n'
    assert inspect_source(data, Path("driver.py")) == [Finding(1, 2, "generated script", dynamic=False)]


def test_interpolated_and_concatenated_interpreter_options() -> None:
    source = b"""\
subprocess.run(["python", f"-c{code}"])
subprocess.run(["python", "-Ic" + code])
subprocess.run(["python", "-c" + "print(1)"])
subprocess.run(["python", f"-m{module}", "-c", data])
subprocess.run(["python", f"-W{warning}", "-c", code])
"""
    assert inspect_source(source, Path("driver.py")) == [
        Finding(1, 1, "python -c", dynamic=True),
        Finding(2, 2, "python -c", dynamic=True),
        Finding(3, 3, "python -c", dynamic=False),
        Finding(5, 5, "python -c", dynamic=True),
    ]


def test_source_to_execution_sites(tmp_path: Path) -> None:
    fixture = tmp_path / "test_isolated.py"
    fixture.write_bytes(
        b"import subprocess, sys\n"
        b"def invoke(argv):\n"
        b"    subprocess.run(argv, check=True)\n"
        b'code = """import os\nprint(os.getcwd())"""\n'
        b'command = [sys.executable, "-I", "-c", code]\n'
        b"invoke(command)\n"
        b'dynamic = f"print({value})"\n'
        b"exec(dynamic)\n"
        b'program = tmp_path / "worker.py"\n'
        b'program.write_text("print(" + user + ")")\n'
        b'invoke(["python3.15", str(program)])\n'
    )
    assert inspect_source(fixture.read_bytes(), fixture) == [
        Finding(4, 3, "python -c", dynamic=False),
        Finding(8, 9, "exec", dynamic=True),
        Finding(11, 3, "generated script", dynamic=True),
    ]
    result = subprocess.run([sys.executable, "-I", str(CHECK), str(fixture)], text=True, capture_output=True, check=False, timeout=10)  # noqa: S603
    assert result.returncode == 1
    assert result.stderr == ""
    assert f"{fixture}:4 -> {fixture}:3" in result.stdout
    assert "fixed source escapes ordinary module checks" in result.stdout
    assert "dynamic data can become code" in result.stdout
    assert result.stdout.count("named script or module") == 3


def test_scope_is_execution_sensitive() -> None:
    data = b"""
subprocess.run([sys.executable, "-I", "named.py", "-c", value])
subprocess.run(["git", "-c", "maintenance.auto=false", "status"])
ast.parse("print(1)")
notebook = {"cells": [{"source": "print('hello')"}]}
sample = tmp / "lint.py"
sample.write_text("print(1)")
run_linter(sample)
subprocess.run(["python", "-m", "pytest", "-c", "pytest.ini"])
"""
    assert inspect_source(data, Path("conftest.py")) == []


def test_saved_argv_keeps_dynamic_source_when_parameter_is_cleared() -> None:
    data = b"""\
def launch(source):
    argv = [sys.executable, "-c", source]
    source = None
    subprocess.run(argv)
"""
    assert inspect_source(data, Path("driver.py")) == [Finding(2, 4, "python -c", dynamic=True)]


def test_saved_argv_does_not_turn_a_script_into_an_option() -> None:
    data = b"""\
def launch(script):
    argv: tuple = (sys.executable, script, "data")
    script = "-c"
    subprocess.run(args=argv)
launch("named.py")
"""
    assert inspect_source(data, Path("driver.py")) == []


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        pytest.param(rb"""subprocess.run(r'C:\Python315\python.exe -c "print(1)"')""", [Finding(1, 1, "python -c", dynamic=False)], id="drive"),
        pytest.param(rb"""subprocess.run(r'.venv\Scripts\python.exe -c "print(1)"')""", [Finding(1, 1, "python -c", dynamic=False)], id="relative"),
        pytest.param(rb"""subprocess.run(r'\\server\tools\python.exe -I -c "print(1)"')""", [Finding(1, 1, "python -c", dynamic=False)], id="unc"),
        pytest.param(rb"""subprocess.run(r'"C:\Program Files\Python\python.exe" -c "print(1)"')""", [Finding(1, 1, "python -c", dynamic=False)], id="quoted"),
        pytest.param(rb"""subprocess.run([r'C:\Python315\python.exe -c "print(1)"'])""", [], id="one-argv-element"),
        pytest.param(rb"""subprocess.run(r'C:\Python315\python.exe named.py -c "data"')""", [], id="script-argument"),
        pytest.param(rb"""subprocess.run(r'C:\tools\other.exe C:\Python315\python.exe -c "data"')""", [], id="other-program"),
        pytest.param(rb"""subprocess.run(r'tool\ python -c "data"', shell=True)""", [], id="escaped-space"),
    ],
)
def test_windows_command_boundaries(command: bytes, expected: list[Finding]) -> None:
    assert inspect_source(command, Path("driver.py")) == expected


def test_single_executable_paths_preserve_spaces_and_windows_separators() -> None:
    data = b"""\
subprocess.run(["/opt/My Tools/python"], input=code)
command = (r"C:\\Program Files\\Python\\python.exe",)
subprocess.run(args=command, input=b"print(1)")
"""
    assert inspect_source(data, Path("driver.py")) == [Finding(1, 1, "python stdin", dynamic=True), Finding(3, 3, "python stdin", dynamic=False)]


def test_direct_executable_path_and_quoted_shell_command_read_stdin() -> None:
    data = b"""\
subprocess.run("/opt/My Tools/python", input=b"print(1)")
interpreter = r"C:\\Program Files\\Python\\python.exe"
subprocess.run(args=interpreter, shell=False, input=source)
subprocess.run('"/opt/My Tools/python" -I', shell=True, input=source)
subprocess.run("echo /opt/My Tools/python", shell=True, input=source)
"""
    assert inspect_source(data, Path("driver.py")) == [
        Finding(1, 1, "python stdin", dynamic=False),
        Finding(3, 3, "python stdin", dynamic=True),
        Finding(4, 4, "python stdin", dynamic=True),
    ]


@pytest.mark.parametrize(("platform", "lines"), [("posix", [3, 4]), ("windows", [2, 4]), ("both", [2, 3, 4])])
def test_shell_parameters_are_separate_from_the_command(platform: ShellPlatform, lines: list[int]) -> None:
    data = b"""\
use_shell = True
subprocess.run(["python", "-c", "shell data"], shell=use_shell)
subprocess.run(["python -c 'print(1)'", "shell data"], shell=True)
os.system("python -c 'print(2)'")
"""
    assert inspect_source(data, Path("driver.py"), shell_platform=platform) == [Finding(line, line, "python -c", dynamic=False) for line in lines]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        pytest.param(b'["python"] + ["-c", "data"]', [], id="list-parameters"),
        pytest.param(b'''"python " + "-c 'print(1)'"''', [Finding(1, 1, "python -c", dynamic=False)], id="scalar-command"),
        pytest.param(b'''"echo " + "python -c 'print(1)'"''', [], id="scalar-data"),
        pytest.param(b"""["python -c 'print(1)'"] + ["arg"]""", [Finding(1, 1, "python -c", dynamic=False)], id="list-command"),
        pytest.param(b'("python",) + ("-c",) + ("data",)', [], id="tuple-parameters"),
        pytest.param(b'() + ("python -c pass",) + ("arg",)', [Finding(1, 1, "python -c", dynamic=False)], id="tuple-command"),
        pytest.param(b'["python -c pass"] + extra', [Finding(1, 1, "python -c", dynamic=False)], id="unknown-tail"),
        pytest.param(b'["python"] + ["-c", "data"] + extra', [], id="parameters-before-tail"),
    ],
)
def test_concatenated_shell_arguments(command: bytes, expected: list[Finding]) -> None:
    assert inspect_source(b"subprocess.run(" + command + b", shell=True)", Path("driver.py"), shell_platform="posix") == expected


def test_portable_review_includes_windows_shell_arguments() -> None:
    source = b'subprocess.run(["python", "-c", "print(1)"], shell=True)\nsubprocess.run(["git", "-c", data], shell=True)'
    assert inspect_source(source, Path("driver.py")) == [Finding(1, 1, "python -c", dynamic=False)]


def test_single_argument_is_not_a_shell_command() -> None:
    data = b"""\
command = "python -c 'print(1)'"
subprocess.run([command])
subprocess.run(command, shell=True)
"""
    assert inspect_source(data, Path("driver.py")) == [Finding(1, 3, "python -c", dynamic=False)]


def test_wrapper_captures_inline_arguments_in_the_callers_scope() -> None:
    data = b"""\
def launch(argv):
    flag = "-c"
    source = None
    subprocess.run(argv)
flag = "-m"
launch([sys.executable, flag, "module"])
launch(argv=[sys.executable, "-c", source])
"""
    assert inspect_source(data, Path("driver.py")) == [Finding(7, 4, "python -c", dynamic=True)]


@pytest.mark.parametrize(("option", "count"), [("-c", 1), ("-m", 0)])
@pytest.mark.parametrize("other", ['subprocess.run(["echo"])', "pass"])
def test_nested_wrappers_forward_arguments(option: str, count: int, other: str) -> None:
    source = f"""\
import subprocess

def inner(argv):
    subprocess.run(argv)

def outer(argv):
    inner(argv)
    {other}

outer(["python", "{option}", "pass"])
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(10, 4, "python -c", dynamic=False)] * count


@pytest.mark.parametrize(("argument", "count"), [("argv", 1), ("[*argv]", 0)])
def test_nested_wrapper_returns_mutations_to_caller(argument: str, count: int) -> None:
    source = f"""\
def inner(command):
    command.append("-c")
    subprocess.run(["echo"])
def outer(argv):
    argv.append("python")
    inner({argument})
    argv.append("pass")
    subprocess.run(["echo"])
args = []
outer(args)
subprocess.run(args)
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(7, 11, "python -c", dynamic=False)] * count


@pytest.mark.parametrize(("skip", "count"), [("True", 1), ("False", 0), ("unknown", 1)])
def test_nested_wrapper_early_return_preserves_caller_arguments(skip: str, count: int) -> None:
    source = f"""\
import subprocess

def inner(argv):
    argv.clear()
    subprocess.run(["echo"])

def outer(argv, skip):
    if skip:
        return
    inner(argv)
    subprocess.run(["echo"])

argv = ["python", "-c", "pass"]
outer(argv, {skip})
subprocess.run(argv)
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(13, 15, "python -c", dynamic=False)] * count


@pytest.mark.parametrize(("skip", "count"), [("True", 0), ("False", 1), ("unknown", 1)])
def test_wrapper_only_launches_on_continuing_path(skip: str, count: int) -> None:
    source = f"""\
def outer(argv, skip):
    if skip:
        return subprocess.run(["echo"])
    subprocess.run(argv)
outer(["python", "-c", "pass"], {skip})
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(5, 4, "python -c", dynamic=False)] * count


def test_dispatcher_does_not_consume_wrapper_budget() -> None:
    source = "def dispatch(cmd):\n" + "".join(f"    if cmd == {i}: return {i}\n" for i in range(65)) + "    return None\n"
    payload = source.encode("utf-8")
    assert inspect_source(payload, Path("demo.py")) == []
    launch = b'subprocess.run(["python", "-c", "print(1)"])\n'
    assert inspect_source(payload + launch, Path("demo.py")) == [Finding(68, 68, "python -c", dynamic=False)]


def test_wrapper_limit_diagnostic_excludes_source_and_arguments(tmp_path: Path) -> None:
    path = tmp_path / "demo.py"
    guards = "".join(f"    if private_flag == {i}: return {i}\n" for i in range(65))
    path.write_text(f'def launch():\n{guards}    subprocess.run(["python", "-c", "private_argument"])\n')
    run = subprocess.run([sys.executable, "-I", str(CHECK), str(path)], text=True, capture_output=True, check=False, timeout=10)  # noqa: S603
    assert run.returncode == 2
    assert not run.stdout
    assert run.stderr.strip() == f"{path}:65: incomplete review (conditional returns in process wrapper, limit 64)"


def test_return_budget_counts_reachable_paths_across_sibling_branches() -> None:
    branches = b"    if enabled:\n        if done: return\n" * 7
    source = b"def launch(argv):\n" + branches + b"    subprocess.run(argv)\n"
    with pytest.raises(ValueError, match="conditional returns"):
        inspect_source(source, Path("driver.py"))


def test_wrapper_cycle_preserves_reachable_sink() -> None:
    source = b"""\
def inner(argv):
    if retry: outer(argv)
    subprocess.run(argv)
def outer(argv):
    inner(argv)
    subprocess.run(["echo"])
outer(["python", "-c", "pass"])
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(7, 3, "python -c", dynamic=False)]


@pytest.mark.parametrize(("global_call", "local_call", "count"), [("subprocess.run", "print", 1), ("print", "subprocess.run", 0)])
def test_forwarder_resolves_wrappers_where_defined(global_call: str, local_call: str, count: int) -> None:
    source = f"""\
def invoke(argv):
    {global_call}(argv)
def launch(argv):
    invoke(argv)
def caller():
    def invoke(argv):
        {local_call}(argv)
    launch(["python", "-c", "pass"])
caller()
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(8, 2, "python -c", dynamic=False)] * count


def test_nested_wrapper_budget_is_per_top_level_call() -> None:
    inner = b"def inner(args): subprocess.run(args)\n"
    call = b'inner(["echo"])\n'
    assert inspect_source(inner + call * 65, Path("driver.py")) == []
    with pytest.raises(ValueError, match="nested process wrapper"):
        inspect_source(inner + b"def outer():\n" + (b"    " + call) * 65 + b"outer()", Path("driver.py"))


def test_async_wrapper_receives_awaited_calls() -> None:
    source = b"""\
async def launch(argv):
    await asyncio.create_subprocess_exec(*argv)
async def main():
    await launch(["python", "-c", "print(1)"])
    await launch(["python", "-m", "tool"])
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(4, 2, "python -c", dynamic=False)]


@pytest.mark.parametrize(
    ("default", "initial", "replacement", "expected"),
    [
        ("argv", "-m", "-c", [Finding(1, 3, "python -c", dynamic=False)]),
        ("argv", "-c", "-m", []),
        ("[*argv]", "-c", "-m", [Finding(1, 3, "python -c", dynamic=False)]),
        ("shlex.join(argv)", "-m", "-c", []),
    ],
)
def test_wrapper_default_list_identity(default: str, initial: str, replacement: str, expected: list[Finding]) -> None:
    source = f"""\
argv = ["python", "{initial}", "print(1)"]
def launch(command={default}):
    subprocess.run(command)
argv[1] = "{replacement}"
launch()
"""
    assert inspect_source(source.encode(), Path("driver.py")) == expected


@pytest.mark.parametrize(
    ("branch", "other", "after", "count"),
    [
        ('if stop: return\n        mode = "-m"', 'mode = "-c"', "argv[1] = mode", 1),
        ('argv[1] = "-c"\n        return', "pass", "pass", 0),
        ('argv[1] = "-m"', 'argv[1] = "-c"', "pass", 1),
        ('argv[1] = "-c"', 'argv[1] = "-m"', 'argv[1] = "-m"', 0),
    ],
)
def test_wrapper_default_follows_only_reachable_mutations(branch: str, other: str, after: str, count: int) -> None:
    source = f"""\
def outer(flag, stop):
    argv = ["python", "-m", "print(1)"]
    def launch(command=argv): subprocess.run(command)
    if flag:
        {branch}
    else:
        {other}
    {after}
    launch()
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(2, 3, "python -c", dynamic=False)] * count


def test_joined_command_keeps_the_arguments_used_at_join_time() -> None:
    data = b"""\
argv = [sys.executable, "-c", code]
command = shlex.join(argv)
argv = [sys.executable, "-m", "tool"]
subprocess.run(command, shell=True)
"""
    assert inspect_source(data, Path("driver.py")) == [Finding(1, 4, "python -c", dynamic=True)]


def test_argv_takes_the_option_value_at_construction() -> None:
    data = b"""\
flag = "-c"
argv = [sys.executable, flag, code]
flag = "-m"
subprocess.run(argv)
prefix = [sys.executable]
module = (*prefix, flag, "tool")
flag = "-c"
subprocess.run(module)
"""
    assert inspect_source(data, Path("controller.py")) == [Finding(2, 4, "python -c", dynamic=True)]


@pytest.mark.parametrize(
    ("initial", "mutation", "expected"),
    [
        ('[sys.executable, "-c", "print(1)"]', "argv[2] = payload", [Finding(3, 4, "python -c", dynamic=True)]),
        ('[sys.executable, "-c", "print(1)"]', 'alias[1] = "-m"', []),
        ('[sys.executable, "-c"]', "alias.append(payload)", [Finding(3, 4, "python -c", dynamic=True)]),
        ("[sys.executable]", 'argv.extend(["-c", payload])', [Finding(3, 4, "python -c", dynamic=True)]),
        ("[sys.executable]", 'alias += ["-c", payload]', [Finding(3, 4, "python -c", dynamic=True)]),
        ('[sys.executable, "-m", "app"]', 'alias.append("-c")', []),
        ('["-c", "print(1)"]', "alias.insert(0, sys.executable)", [Finding(1, 4, "python -c", dynamic=False)]),
        ('["python", "-c", "app"]', 'argv.insert(1, "-m")', []),
        ('["python", "-c", "app"]', 'alias.remove("-c")', []),
        ('["python", "-c", "app"]', "argv.clear()", []),
        ('["python", "-c", "app"]', "del argv[1]", []),
        ('["python", "-m", "-c", code]', "alias.pop(1)", [Finding(1, 4, "python -c", dynamic=True)]),
        ('[code, "-c", "python"]', "argv.reverse()", [Finding(1, 4, "python -c", dynamic=True)]),
        ('[*["python", *("-m",)], "pass"]', 'alias[1] = "-c"', [Finding(1, 4, "python -c", dynamic=False)]),
        ('[*("python", "-c"), "app"]', 'argv[-2] = "-m"', []),
        ('["python", "-c", "print(0)", *extra]', 'argv[2] = "print(1)"', [Finding(3, 4, "python -c", dynamic=False)]),
        ('["python", "-c", "app", *extra]', 'alias[1] = "-m"', []),
        ('["python", "-c", payload, *extra, "arg"]', "argv[-1] = data", [Finding(1, 4, "python -c", dynamic=True)]),
    ],
)
def test_list_mutation_at_launch(initial: str, mutation: str, expected: list[Finding]) -> None:
    source = f"argv = {initial}\nalias = argv\n{mutation}\nsubprocess.run(argv)\n"
    assert inspect_source(source.encode(), Path("driver.py")) == expected


@pytest.mark.parametrize(("part", "dynamic"), [("user", True), ('"1"', False)])
def test_augmented_string_keeps_inputs_and_original_copy(part: str, *, dynamic: bool) -> None:
    source = f'source = "print("\nsaved = source\nsource += {part}\nsource += ")"\nexec(source)\nexec(saved)'
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(1, 6, "exec", dynamic=False), Finding(4, 5, "exec", dynamic=dynamic)]


@pytest.mark.parametrize(
    ("branch", "expected"),
    [
        ('if use_module:\n    argv = ["python", "-m", "tool"]', [Finding(1, 4, "python -c", dynamic=True)]),
        ('if use_module:\n    argv[1] = "-m"', [Finding(1, 4, "python -c", dynamic=True)]),
        ('if flag:\n    argv = ["git"]\nelse:\n    argv = ["python", "tool.py"]', []),
        ('if True:\n    argv = ["python", "-m", "tool"]', []),
        ('if guard:\n    argv = ["python", "-m", "tool"]\nargv[1] = "-m"', []),
    ],
)
def test_launch_after_conditional_assignment(branch: str, expected: list[Finding]) -> None:
    source = f'argv = ["python", "-c", code]\n{branch}\nsubprocess.run(argv)'
    assert inspect_source(source.encode(), Path("driver.py")) == expected


@pytest.mark.parametrize(("binding", "count"), [("argv", 1), ("[*argv]", 0)])
def test_branch_merge_preserves_shared_list_identity(binding: str, count: int) -> None:
    source = f"""\
argv = ["python", "-m", "payload"]
alias = {binding}
if flag:
    argv.append("extra")
alias[1] = "-c"
subprocess.run(argv)
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(1, 6, "python -c", dynamic=False)] * count


@pytest.mark.parametrize("command", ["shlex.join(argv), shell=True", 'argv + ["tail"]', '["env", *argv]', '["env"] + argv'])
@pytest.mark.parametrize(("option", "count"), [("-c", 1), ("-m", 0)])
def test_transformed_conditional_argv(command: str, option: str, count: int) -> None:
    source = f'argv = ["python", "{option}", "pass"]\nif flag:\n    argv.append("extra")\nsubprocess.run({command})'
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(1, 4, "python -c", dynamic=False)] * count


def test_conditional_argument_budget_reports_incomplete_scan() -> None:
    source = b'argv = ["python", "-m", "tool"]\n' + b"if flag: argv.append(value)\n" * 10
    with pytest.raises(ValueError, match="conditional"):
        inspect_source(source + b"subprocess.run(argv)", Path("driver.py"))
    assert inspect_source(source + b'exec("pass")', Path("driver.py")) == [Finding(12, 12, "exec", dynamic=False)]


def test_guarded_receipts_exhaust_the_budget_only_at_launch(tmp_path: Path) -> None:
    source = (
        b"""\
def execute(results):
    subprocess.run(["echo"])
    results.append({"done": True})
results = []
if enabled:
"""
        + b"    execute(results)\n" * 8
    )
    path = tmp_path / "driver.py"
    assert inspect_source(source, path) == []
    path.write_bytes(source + b"    subprocess.run(results)\n")
    run = subprocess.run([sys.executable, "-I", str(CHECK), str(path)], text=True, capture_output=True, check=False, timeout=10)  # noqa: S603
    assert run.returncode == 2
    assert run.stderr.strip() == f"{path}:14: incomplete review (conditional argument alternatives, limit 64)"


def test_over_budget_mutation_reaches_possible_argv_alias() -> None:
    source = b'argv = ["python", "-c"]\nselected = ' + b"[] if flag else " * 64 + b"argv\nselected.append(code)\n"
    assert inspect_source(source, Path("driver.py")) == []
    with pytest.raises(ValueError, match="conditional argument alternatives"):
        inspect_source(source + b"subprocess.run(argv)", Path("driver.py"))


@pytest.mark.parametrize(
    ("prepare", "command"),
    [
        ("", "argv.copy()"),
        ("", "list(argv)"),
        ("", "argv[:]"),
        ("forwarded = []\nforwarded.extend(argv)\n", "forwarded"),
        ("forwarded = []\nforwarded += argv\n", "forwarded"),
    ],
)
def test_forwarded_alias_keeps_alternatives_limit_at_launch(tmp_path: Path, prepare: str, command: str) -> None:
    source = 'argv = ["python", "-c"]\nselected = ' + "[] if flag else " * 64 + "argv\nselected.append(code)\n" + prepare
    path = tmp_path / "driver.py"
    assert inspect_source(source.encode(), path) == []
    path.write_text(source + f"subprocess.run({command})\n", encoding="utf-8")
    run = subprocess.run([sys.executable, "-I", str(CHECK), str(path)], text=True, capture_output=True, check=False, timeout=10)  # noqa: S603
    assert run.returncode == 2
    assert run.stderr.strip() == f"{path}:{len(source.splitlines()) + 1}: incomplete review (conditional argument alternatives, limit 64)"


@pytest.mark.parametrize(("tool", "count"), [("python", 1), ("echo", 0)])
def test_conditional_command_prefix(tool: str, count: int) -> None:
    source = f'prefix = "{tool} " if flag else "echo "\nsubprocess.run(prefix + "-c pass", shell=True)'
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(2, 2, "python -c", dynamic=False)] * count


@pytest.mark.parametrize(("condition", "count"), [("False", 0), ("flag", 1)])
def test_shell_keeps_only_reachable_arms(condition: str, count: int) -> None:
    source = f'subprocess.run(["python", "-m", "app"], input="pass", shell=True if {condition} else False)'
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(1, 1, "python stdin", dynamic=False)] * count


@pytest.mark.parametrize(("option", "count"), [("-m", 0), ("-c", 1)])
def test_wrapper_inherits_callable_branch(option: str, count: int) -> None:
    source = f"""\
def invoke(argv):
    subprocess.run(argv)
if flag:
    launch = invoke
    args = ["python", "{option}", "app"]
else:
    launch = print
    args = ["python", "-c", "pass"]
launch(args)
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(5, 2, "python -c", dynamic=False)] * count


@pytest.mark.parametrize(("alternative", "count"), [("print", 1), ("invoke", 0)])
def test_conditional_wrapper_mutation_is_local_to_its_call(alternative: str, count: int) -> None:
    source = f"""\
def invoke(argv):
    argv[1] = "-m"
    subprocess.run(["echo"])

args = ["python", "-c", "pass"]
chosen = args if other else ["echo"]
if flag:
    launch = invoke
else:
    launch = {alternative}
launch(args)
subprocess.run(chosen)
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(5, 12, "python -c", dynamic=False)] * count


@pytest.mark.parametrize(("binding", "initial", "replacement", "expected"), [("argv", "-m", "-c", 1), ("[*argv]", "-m", "-c", 0), ("argv", "-c", "-m", 1)])
def test_mutating_conditional_alias_updates_only_selected_list(binding: str, initial: str, replacement: str, expected: int) -> None:
    source = f'argv = ["python", "{initial}", "pass"]\nselected = {binding} if flag else ["echo", "ready"]\nselected[1] = "{replacement}"\nsubprocess.run(argv)'
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(1, 4, "python -c", dynamic=False)] * expected


@pytest.mark.parametrize(("alias", "count"), [("args", 1), ("[*args]", 0)])
def test_conditional_list_alias_sees_item_assignment(alias: str, count: int) -> None:
    source = f'args = ["python", "-m", "app"]\nchosen = {alias} if flag else ["echo"]\nargs[1] = "-c"\nsubprocess.run(chosen)'
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(1, 4, "python -c", dynamic=False)] * count


def test_independent_conditional_arguments_share_one_budget() -> None:
    source = "".join(f'if enabled{i}: a{i} = ["x"]\nelse: a{i} = []\n' for i in range(7))
    args = ", ".join(f"*a{i}" for i in range(7))
    with pytest.raises(ValueError, match="conditional"):
        inspect_source(f'{source}subprocess.run(["python", {args}])'.encode(), Path("driver.py"))


def test_list_mutation_preserves_copied_arguments() -> None:
    data = b"""\
argv = [sys.executable, "-c", "pass"]
saved = [*argv]
joined = shlex.join(argv)
argv[1] = "-m"
subprocess.run(saved)
subprocess.run(joined, shell=True)
subprocess.run(argv)
"""
    assert inspect_source(data, Path("driver.py")) == [Finding(1, 5, "python -c", dynamic=False), Finding(1, 6, "python -c", dynamic=False)]


@pytest.mark.parametrize(
    ("items", "count"),
    [
        ('("python", "-c", "pass")', 0),
        ('("pass", "-c", "python")', 1),
        ('("pass", "-c") + ("python",)', 1),
        ('("pass", "-c", "python") if flag else ("true",)', 1),
    ],
)
def test_reverse_operates_on_the_contents_of_a_copied_sequence(items: str, count: int) -> None:
    source = f"argv = list({items})\nargv.reverse()\nsubprocess.run(argv)"
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(1, 3, "python -c", dynamic=False)] * count


@pytest.mark.parametrize(
    ("initial", "grow"),
    [
        ('("echo",)', "items = items + items"),
        ('["echo"]', "items = items + items"),
        ('["echo"]', "items.extend(items)"),
        ('["echo"]', "items = [*items, *items]"),
    ],
)
def test_sequence_expansion_is_bounded_before_launch(tmp_path: Path, initial: str, grow: str) -> None:
    path = tmp_path / "driver.py"
    source = f"items = {initial}\n" + f"{grow}\n" * 12
    assert inspect_source((source + "subprocess.run(items)").encode(), path) == []
    source += f"{grow}\n" * 2
    assert inspect_source(source.encode(), path) == []
    path.write_text(source + "subprocess.run(list(items))", encoding="utf-8")
    result = subprocess.run([sys.executable, "-I", str(CHECK), str(path)], text=True, capture_output=True, check=False, timeout=10)  # noqa: S603
    assert result.returncode == 2
    assert result.stderr.strip() == f"{path}:16: incomplete review (expanded sequence elements, limit 4096)"


@pytest.mark.parametrize(
    ("copy", "alias_count"),
    [
        ("base[:]", 0),
        ("list(base)", 1),
        ("list(base)[:]", 1),
        ('(base if flag else ("true",))[:]', 0),
        ('(base if flag else ["true"])[:]', 0),
        ('(["true"] if flag else base)[:]', 0),
    ],
)
def test_sliced_tuple_addition_rebinds_only_the_target(copy: str, alias_count: int) -> None:
    source = f'base = ("env",)\nargv = {copy}\nalias = argv\nargv += ("python", "-c", "pass")\nsubprocess.run(alias)\nsubprocess.run(argv)'
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(4, 5, "python -c", dynamic=False)] * alias_count + [
        Finding(4, 6, "python -c", dynamic=False)
    ]


def test_empty_unpacking_at_sequence_limit_keeps_the_command() -> None:
    source = b'items = ["python", "-c", "pass", "extra"]\n' + b"items = items + items\n" * 10
    assert inspect_source(source + b"subprocess.run([*items, *[]])", Path("driver.py")) == [Finding(1, 12, "python -c", dynamic=False)]


def test_clear_rebuilds_oversized_list_for_all_direct_aliases() -> None:
    source = b'items = ["echo"]\nalias = items\n' + b"items.extend(items)\n" * 13
    source += b'alias.clear()\nitems.extend(["python", "-c", "print(1)"])\nsubprocess.run(alias)'
    assert inspect_source(source, Path("driver.py")) == [Finding(17, 18, "python -c", dynamic=False)]


@pytest.mark.parametrize("operation", ["text + text", '"".join([text, text])'])
def test_large_literal_expansion_is_deferred_to_its_consumer(operation: str) -> None:
    source = ('text = "x"\n' + f"text = {operation}\n" * 23).encode()
    path = Path("driver.py")
    assert inspect_source(source, path) == []
    with pytest.raises(ValueError, match="expanded literal length, limit 1048576"):
        inspect_source(source + b"exec(text)", path)


def test_copied_argv_index_write_keeps_first_match_and_original() -> None:
    source = b"""\
command = [sys.executable, "-c", "pass", "-c", "later"]
changed = command.copy()
changed[changed.index("-c") + 1] = code
subprocess.run(changed)
subprocess.run(command)
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(1, 5, "python -c", dynamic=False), Finding(3, 4, "python -c", dynamic=True)]


def test_augmented_command_remains_resolvable() -> None:
    source = b'cmd = "python "\ncmd += "-c pass"\nsubprocess.run(cmd, shell=True)'
    assert inspect_source(source, Path("driver.py")) == [Finding(2, 3, "python -c", dynamic=False)]


@pytest.mark.parametrize(
    "setup",
    [
        b'args = ["python", "-c", "pass"]\nargs[index] = data',
        b'args = ["python", "-c", "pass"]\nargs.sort()',
        b'args = ["python", "-c", "pass"]\nargs.pop(index)',
        b'args = ["python", "-c", "pass"]\nargs.insert(index, flag)',
        b'def prefix():\n    return []\nargs = [*prefix(), "-c", "print(1)"]\nargs[0] = "python"',
        b'args = []\nargs.extend([*prefix(), "-c"])\nargs.append(code)\nargs[0] = "python"',
        b'args = ["python", "-c", "pass", *extra, "arg"]\nargs[-2] = data',
        b'items = []\nitems.extend(load_items())\nargs = ["python"]\nalias = args\nalias.extend(items)',
    ],
)
def test_unresolved_mutation_is_incomplete(tmp_path: Path, setup: bytes) -> None:
    path = tmp_path / "driver.py"
    path.write_bytes(setup + b"\nsubprocess.run(args)\n")
    result = subprocess.run([sys.executable, "-I", str(CHECK), str(path)], capture_output=True, check=False)  # noqa: S603 - named local scanner
    assert result.returncode == 2
    assert b"incomplete review" in result.stderr
    assert result.stdout == b""


@pytest.mark.parametrize("copy", [b"copied = []\ncopied.extend(items)", b"copied = [*items]\ncopied.append(code)"])
def test_unrelated_mutation_does_not_hide_execution(copy: bytes) -> None:
    source = b"items = []\nitems.extend(load_items())\n" + copy + b'\nexec("print(1)")\n'
    assert inspect_source(source, Path("driver.py")) == [Finding(5, 5, "exec", dynamic=False)]


def test_nested_argument_lists_capture_options_before_rebinding() -> None:
    data = b"""\
flag = "-c"
argv = [sys.executable] + [flag, code]
expanded = [sys.executable, *[flag, code]]
flag = "-m"
subprocess.run(argv)
subprocess.run(expanded)
module = [sys.executable] + [flag, "tool"]
unpacked = (sys.executable, *(flag, "tool"))
flag = "-c"
subprocess.run(module)
subprocess.run(unpacked)
"""
    assert inspect_source(data, Path("controller.py")) == [Finding(2, 5, "python -c", dynamic=True), Finding(3, 6, "python -c", dynamic=True)]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param(b"from app import main as run\nsubprocess.run", [Finding(2, 2, "python -c", dynamic=True)], id="qualified-run"),
        pytest.param(
            b"if flag:\n    from subprocess import run as launch\nelse:\n    from subprocess import check_call as launch\nlaunch",
            [Finding(5, 5, "python -c", dynamic=True)],
            id="conditional-import",
        ),
        pytest.param(b"from subprocess import run as launch\nclient.launch", [], id="unrelated-method"),
        pytest.param(b"def local():\n    from subprocess import run as launch\nlaunch", [], id="local-import"),
        pytest.param(b"class Local:\n    from subprocess import run as launch\nlaunch", [], id="class-import"),
        pytest.param(
            b"from subprocess import run as launch\nclass C:\n    launch = print\n    def run_it(self): launch",
            [Finding(4, 4, "python -c", dynamic=True)],
            id="method-skips-class",
        ),
        pytest.param(b"launch = print\nclass C:\n    from subprocess import run as launch\n    def run_it(self): launch", [], id="class-alias-invisible"),
        pytest.param(b"from subprocess import run as launch\ndef local(launch):\n    launch", [], id="parameter"),
        pytest.param(b"from subprocess import run as launch\nlaunch = log\nlaunch", [], id="reassigned"),
        pytest.param(b"from subprocess import run as launch\ndef launch(argv): print(argv)\nlaunch", [], id="function-replaces-alias"),
        pytest.param(b"from subprocess import run as launch\nclass launch: pass\nlaunch", [], id="class-replaces-alias"),
        pytest.param(
            b"from subprocess import run as launch\ndef launch(argv, invoke=launch): invoke(argv)\nlaunch",
            [Finding(3, 2, "python -c", dynamic=True)],
            id="replacement-keeps-default",
        ),
        pytest.param(
            b"from subprocess import run as launch\ndef invoke(argv): launch(argv)\ninvoke", [Finding(3, 2, "python -c", dynamic=True)], id="forwarded-alias"
        ),
        pytest.param(b"from subprocess import run as launch\ndef invoke(argv, launch=print): launch(argv)\ninvoke", [], id="default-shadows-alias"),
        pytest.param(
            b"from subprocess import run as launch\ndef invoke(argv, *, launch=launch): launch(argv)\nlaunch = print\ninvoke",
            [Finding(4, 2, "python -c", dynamic=True)],
            id="default-captures-alias",
        ),
        pytest.param(
            b"def invoke(argv): launch(argv)\ndef caller():\n    from subprocess import run as launch\n    invoke", [], id="caller-alias-invisible-to-wrapper"
        ),
        pytest.param(
            b"from subprocess import run as launch\nasync def local():\n    from app import main as launch\nlaunch",
            [Finding(4, 4, "python -c", dynamic=True)],
            id="outer-import",
        ),
        pytest.param(
            b"def wrapper():\n    from subprocess import run as launch\n    subprocess.run(['git'])\nwrapper()\nlaunch", [], id="wrapper-local-import"
        ),
    ],
)
def test_import_aliases_apply_only_to_visible_names(source: bytes, expected: list[Finding]) -> None:
    assert inspect_source(source + b'([sys.executable, "-c", code])', Path("driver.py")) == expected


@pytest.mark.parametrize(("option", "count"), [("-c", 1), ("-m", 0)])
def test_conditional_process_uses_its_own_arguments(option: str, count: int) -> None:
    source = f"""\
if flag:
    from asyncio import create_subprocess_exec as launch
    args = ["python", "{option}", "app"]
else:
    launch = print
    args = ["python", "-c", "pass"]
launch(*args)
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(3, 7, "python -c", dynamic=False)] * count


@pytest.mark.parametrize(
    ("argument", "mutation", "initial", "expected"),
    [
        ("argv", 'command[1] = "-c"', "-m", [Finding(1, 6, "python -c", dynamic=False)]),
        ("argv", 'command[1] = "-m"', "-c", []),
        ("[*argv]", 'command[1] = "-c"', "-m", []),
        ("argv", 'command = ["python", "-c", code]', "-m", []),
    ],
)
def test_wrapper_updates_shared_arguments_only(argument: str, mutation: str, initial: str, expected: list[Finding]) -> None:
    source = f"""\
argv = ["python", "{initial}", "print(1)"]
def prepare(command):
    {mutation}
    subprocess.run(["echo", "ready"])
prepare({argument})
subprocess.run(argv)
"""
    assert inspect_source(source.encode(), Path("driver.py")) == expected


@pytest.mark.parametrize(("option", "count"), [("-c", 1), ("-m", 0)])
def test_caller_keeps_shared_arguments_after_wrapper_branches(option: str, count: int) -> None:
    source = f"""\
import subprocess

argv = ["echo"]
def prepare(flag):
    if flag:
        argv.append("extra")
    argv.clear()
    argv.extend(["python", "{option}", "pass"])
    subprocess.run(["echo"])

prepare(bool(1))
subprocess.run(argv)
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(8, 12, "python -c", dynamic=False)] * count


@pytest.mark.parametrize(("option", "count"), [("-c", 1), ("-m", 0)])
def test_wrapper_mutates_conditional_alias_after_original(option: str, count: int) -> None:
    source = f"""\
import subprocess

flag = True
argv = ["echo"]
selected = argv if flag else ["echo"]

def prepare():
    argv.append("extra")
    selected.clear()
    selected.extend(["python", "{option}", "pass"])
    subprocess.run(["echo"])

prepare()
subprocess.run(selected)
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(10, 14, "python -c", dynamic=False)] * count


@pytest.mark.parametrize(("otherwise", "count"), [("print", 1), ("copy_module", 0)])
def test_wrapper_copy_only_overwrites_the_selected_path(otherwise: str, count: int) -> None:
    source = f"""\
program = Path("tool.py")
program.write_text("pass")
def copy_module():
    program.write_text(Path("module.py").read_text())
    subprocess.run(["echo"])
launch = copy_module if flag else {otherwise}
launch()
subprocess.run(["python", program])
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(2, 8, "generated script", dynamic=False)] * count


@pytest.mark.parametrize(
    ("content", "command", "expected"),
    [
        ('"pass"', '["python", target]', [Finding(2, 3, "generated script", dynamic=False)]),
        ('"#!/usr/bin/env python3\\npass"', "[target]", [Finding(2, 3, "generated executable", dynamic=False)]),
        ('Path("fixture.py").read_text()', '["python", target]', []),
        ('"pass"', '["python", "other.py"]', []),
    ],
)
def test_conditional_generated_target(content: str, command: str, expected: list[Finding]) -> None:
    source = f'target = Path("a.py") if flag else Path("b.py")\ntarget.write_text({content})\nsubprocess.run({command})'
    assert inspect_source(source.encode(), Path("driver.py")) == expected


@pytest.mark.parametrize(("target", "count"), [("a.py", 1), ("b.py", 0)])
def test_generated_write_selects_compatible_target_and_source(target: str, count: int) -> None:
    source = f"""\
if flag:
    program = Path("a.py")
    data = "pass"
else:
    program = Path("b.py")
    data = Path("fixture.py").read_text()
program.write_text(data)
subprocess.run(["python", "{target}"])
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(3, 8, "generated script", dynamic=False)] * count


def test_definition_cannot_freeze_later_global_condition() -> None:
    source = b'enabled = False\ndef execute():\n    if enabled: exec("pass")\nenabled = True\nexecute()'
    assert inspect_source(source, Path("driver.py")) == [Finding(3, 3, "exec", dynamic=False)]


@pytest.mark.parametrize(("prefix", "indent"), [("enabled = False\nfor enabled in [True]:\n", "    "), ("enabled = str(0)\n", "")])
@pytest.mark.parametrize("call", ['if enabled: subprocess.run(["python", "-c", "pass"])', 'subprocess.run(["python", "-c", "pass"] if enabled else ["echo"])'])
def test_condition_ignores_stale_or_converted_command_values(prefix: str, indent: str, call: str) -> None:
    source = prefix + indent + call
    line = len(source.splitlines())
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(line, line, "python -c", dynamic=False)]


@pytest.mark.parametrize(("first", "second", "count"), [("True", "False", 1), ("start", "finish", 1), ("False", "True", 0)])
def test_repeated_wrapper_calls_make_independent_decisions(first: str, second: str, count: int) -> None:
    source = f"""\
program = Path("tool.py")
def step(write):
    if write:
        program.write_text("pass")
    else:
        subprocess.run(["python", program])
step({first})
step({second})
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(4, 6, "generated script", dynamic=False)] * count


@pytest.mark.parametrize(("second", "count"), [("False", 0), ("True", 1)])
def test_wrapper_conditional_source_uses_current_argument(second: str, count: int) -> None:
    source = f"""\
def stage(inline):
    program.write_text("pass" if inline else fixture.read_text())
    subprocess.run(["echo"])
stage(True)
stage({second})
subprocess.run(["python", program])
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(2, 6, "generated script", dynamic=False)] * count


@pytest.mark.parametrize(
    "launch",
    [
        "subprocess.run([program])",
        'subprocess.run(["python", program])',
        'subprocess.run(["python"], input="".join(parts))',
        'subprocess.run(["python", "-c", "".join(parts)])',
        'exec("".join(parts))',
        'eval("".join(parts))',
    ],
)
def test_joined_source_reports_deferred_limit_only_at_execution(tmp_path: Path, launch: str) -> None:
    source = (
        'parts = ["#!/usr/bin/env python3\\n"]\nselected = ' + "[] if flag else " * 64 + 'parts\nselected.append(code)\nprogram.write_text("".join(parts))\n'
    )
    path = tmp_path / "driver.py"
    assert inspect_source(source.encode(), path) == []
    path.write_text(source + launch, encoding="utf-8")
    result = subprocess.run([sys.executable, "-I", str(CHECK), str(path)], text=True, capture_output=True, check=False, timeout=10)  # noqa: S603
    assert result.returncode == 2
    assert result.stderr.strip() == f"{path}:5: incomplete review (conditional argument alternatives, limit 64)"


@pytest.mark.parametrize(("interpreter", "count"), [("python3", 1), ("sh", 0)])
def test_literal_join_builds_an_executable_shebang(interpreter: str, count: int) -> None:
    source = f'parts = ["#!/usr/bin/env ", "{interpreter}", "\\npass"]\nprogram.write_text("".join(parts))\nsubprocess.run([program])'
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(2, 3, "generated executable", dynamic=False)] * count


def test_joined_executable_bytes_capture_content_before_mutation() -> None:
    source = b'parts = (b"#!/usr/bin/env python3", b"pass")\nprogram.write_bytes(b"\\n".join(parts))\nparts = ()\nsubprocess.run([program])'
    assert inspect_source(source, Path("driver.py")) == [Finding(2, 4, "generated executable", dynamic=False)]


def test_generated_source_budget_requires_manual_review() -> None:
    writes = "".join(f'if flag{i}: program.write_text("value = {i}")\n' for i in range(65))
    with pytest.raises(ValueError, match="conditional"):
        inspect_source(f'{writes}subprocess.run(["python", program])'.encode(), Path("driver.py"))


@pytest.mark.parametrize(("call", "expected"), [("prepare(path)", [Finding(3, 6, "generated script", dynamic=False)]), ("", [])])
def test_only_called_wrapper_writes_reach_caller(call: str, expected: list[Finding]) -> None:
    source = f"""\
path = Path("generated.py")
def prepare(script):
    script.write_text("print(1)")
    subprocess.run(["echo", "ready"])
{call}
subprocess.run([sys.executable, path])
"""
    assert inspect_source(source.encode(), Path("driver.py")) == expected


def test_aliases_scope_and_reassigned_argv() -> None:
    data = b"""
from subprocess import run as launch
def first():
    args = [sys.executable, "-c", "print(1)"]
    launch(args)
def second():
    args = ["git", "-c", "color.ui=false"]
    args = ["env", *args]
    launch(args)
    launch(["python", "-c", "print({})".format(value)])
"""
    assert inspect_source(data, Path("controller.py")) == [Finding(4, 5, "python -c", dynamic=False), Finding(10, 10, "python -c", dynamic=True)]


def test_method_defaults_are_evaluated_in_the_class_body() -> None:
    source = b"""\
class C:
    from subprocess import run as launch
    def method(self, value=launch(["python", "-c", code])):
        launch(["python", "-c", code])
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(3, 3, "python -c", dynamic=True)]


@pytest.mark.parametrize(
    ("call", "expected"), [('launch(["python", "-c", "print(1)"])', [Finding(7, 1, "python -c", dynamic=False)]), ('launch(["python", "-m", "tool"])', [])]
)
def test_wrapper_local_class_does_not_hide_callers_function(call: str, expected: list[Finding]) -> None:
    source = f"""\
def launch(argv): subprocess.run(argv)
def prepare():
    class launch: pass
    subprocess.run(["echo", "ready"])
prepare()

{call}
"""
    assert inspect_source(source.encode(), Path("driver.py")) == expected


def test_wrapper_mutation_reaches_other_wrappers_default() -> None:
    source = b"""\
argv = ["python", "-m", "print(1)"]
def launch(command=argv): subprocess.run(command)
def prepare(command):
    command[1] = "-c"
    subprocess.run(["echo", "ready"])
prepare(argv)
launch()
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(1, 2, "python -c", dynamic=False)]


def test_same_named_wrappers_keep_their_defining_scope() -> None:
    source = b"""\
import sys, subprocess
def first():
    def invoke(argv): subprocess.run(argv)
    invoke([sys.executable, '-c', code])
def second():
    def invoke(argv): subprocess.run(['echo', 'hello'])
    invoke([sys.executable, '-c', code])
def third():
    invoke([sys.executable, '-c', code])
def invoke(argv): subprocess.run(argv)
first()
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(4, 3, "python -c", dynamic=True), Finding(9, 10, "python -c", dynamic=True)]


@pytest.mark.parametrize("path", ["Path(root, name)", "root / name"])
def test_executable_basename_is_bound_when_constructed(path: str) -> None:
    source = f"""\
name = "python"
runner = {path}
name = "git"
interpreter = name
other = Path(root, interpreter)
interpreter = "python"
subprocess.run([runner, "-c", code])
subprocess.run([other, "-c", code])
subprocess.run([root / name, "-c", code])
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(7, 7, "python -c", dynamic=True)]


def test_attached_options_remain_one_argument_across_rebinding() -> None:
    source = b"""\
flag = "-c"
argv = [sys.executable, flag + code]
flag = "-m"
module = [sys.executable, flag + name, "-c", code]
subprocess.run(argv)
flag = "-c"
subprocess.run(module)
code = "print(1)"
subprocess.run([sys.executable, flag + code])
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(2, 5, "python -c", dynamic=True), Finding(9, 9, "python -c", dynamic=False)]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        pytest.param("#!{sys.executable}", [Finding(1, 3, "generated executable", dynamic=True)], id="interpreter"),
        pytest.param("#! {sys.executable} -I", [Finding(1, 3, "generated executable", dynamic=True)], id="interpreter-options"),
        pytest.param("#!/bin/sh {sys.executable}", [], id="shell-argument"),
        pytest.param("#!/bin/sh python", [], id="literal-shell-argument"),
        pytest.param("#!{other.executable}", [], id="unknown-tool"),
        pytest.param("#!{sys.executable}-wrapper", [], id="suffix"),
    ],
)
def test_generated_executable_shebang(header: str, expected: list[Finding]) -> None:
    source = f'tool.write_text(f"{header}\\nprint(1)\\n")\ntool.chmod(0o700)\nsubprocess.run([tool])\n'
    source += 'unused.write_text(f"#!{sys.executable}\\nprint(2)\\n")\n'
    assert inspect_source(source.encode(), Path("driver.py")) == expected


def test_selected_interpreter_and_input_channels() -> None:
    data = b"""
python = venv / "bin" / "python"
fixed = "print(" + "1)"
subprocess.run([str(python), "-Ic", fixed])
subprocess.run([sys.executable, "-"], input=f"print({value})", text=True)
helper = tmp / "tool"
helper.write_text("#!/bin/sh\\necho example")
subprocess.run([str(helper)])
helper.write_text("#!/usr/bin/env python3\\nprint(1)")
subprocess.run([str(helper)])
"""
    assert inspect_source(data, Path("support.py")) == [
        Finding(3, 4, "python -c", dynamic=False),
        Finding(5, 5, "python stdin", dynamic=True),
        Finding(9, 10, "generated executable", dynamic=False),
    ]


def test_cross_platform_runner_forwards_positional_arguments() -> None:
    data = b"""
python = bin_dir / ("python.exe" if is_windows else "python")
def invoke(*options):
    return subprocess.run([str(python), *options])
source = "import fixture_dependency"
invoke("-I", "-c", source)
"""
    assert inspect_source(data, Path("probe.py")) == [Finding(5, 4, "python -c", dynamic=False)]


def test_varargs_source_does_not_abort_later_files(tmp_path: Path) -> None:
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_bytes(b'def invoke(*parts):\n    subprocess.run([sys.executable, "-c", str(parts)])\ninvoke("print(1)")\n')
    later = tmp_path / "later.py"
    later.write_bytes(b'exec("print(2)")\n')
    result = subprocess.run(  # noqa: S603 - inspect both files without running them.
        [sys.executable, "-I", str(CHECK), str(wrapper), str(later)], text=True, capture_output=True, check=False, timeout=10
    )
    assert result.returncode == 1
    assert result.stderr == ""
    assert f"{wrapper}:3 -> {wrapper}:2 (python -c)" in result.stdout
    assert f"{later}:1 -> {later}:1 (exec)" in result.stdout


def test_implicit_stdin_and_option_operands() -> None:
    data = b"""\
code = "print(1)"
subprocess.run([sys.executable], input=code)
subprocess.run(["python", "-I"], input=code)
subprocess.run(["python", "-X", "dev", "-c", code])
subprocess.run(["python", "-W", "error", "--check-hash-based-pycs", "always"], input=code)
subprocess.run(["python", "-X", "dev", "named.py"], input=code)
subprocess.run(["python", "-m", "package"], input=code)
subprocess.run(["python", "--version"], input=code)
subprocess.run(["python", "--", "named.py", "-c", code], input=code)
"""
    assert inspect_source(data, Path("driver.py")) == [
        Finding(1, 2, "python stdin", dynamic=False),
        Finding(1, 3, "python stdin", dynamic=False),
        Finding(1, 4, "python -c", dynamic=False),
        Finding(1, 5, "python stdin", dynamic=False),
    ]


def test_rewrapped_argv_keeps_prior_values() -> None:
    data = b"""\
args = [sys.executable, "-c", "print(1)"]
args = ["env", *args]
subprocess.run(args)
other = ["python", "-c", dynamic]
other: list[str] = ["env"] + other
subprocess.run(other)
"""
    assert inspect_source(data, Path("driver.py")) == [Finding(1, 3, "python -c", dynamic=False), Finding(4, 6, "python -c", dynamic=True)]


def test_multipart_paths_keep_interpreter_and_script_names() -> None:
    data = b"""\
program = Path(root, "scripts", "run.py")
program.write_text("print(1)")
subprocess.run([sys.executable, Path(root, "scripts", "other.py")])
subprocess.run([sys.executable, str(program)])
subprocess.run([Path(root, "bin", "python"), "-c", "print(2)"])
"""
    assert inspect_source(data, Path("driver.py")) == [Finding(2, 4, "generated script", dynamic=False), Finding(5, 5, "python -c", dynamic=False)]


def test_literal_script_path_matches_multipart_write() -> None:
    data = b'Path("src", "main.py").write_text(code)\nsubprocess.run(["python", "other/main.py"])\nsubprocess.run(["python", "src/main.py"])\n'
    assert inspect_source(data, Path("driver.py")) == [Finding(1, 3, "generated script", dynamic=True)]


def test_multipart_path_matches_division_at_launch() -> None:
    data = b'Path(root, "scripts", "run.py").write_text(code)\nsubprocess.run([sys.executable, root / "scripts" / "run.py"])\n'
    assert inspect_source(data, Path("driver.py")) == [Finding(1, 2, "generated script", dynamic=True)]


@pytest.mark.parametrize("path", [b'directory / f"{name}.py"', b'Path(directory, f"{name}.py")'])
def test_generated_interpreter_launchers(path: bytes) -> None:
    source = rb"""
def install(directory, name, source):
    script = directory / f"{name}.py"
    script.write_text(source)
    interpreter = shlex.quote(sys.executable)
    launcher = directory / name
    launcher.write_text(f'#!/bin/sh\nexec {interpreter} {shlex.quote(str(script))} "$@"\n')
    launcher.chmod(0o755)
    (directory / f"{name}.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n')
def test_cli(tmp_path, value):
    install(tmp_path, "one", "import sys\nprint(sys.argv)")
    install(tmp_path, "two", source=f"print({value})")
    install(tmp_path, "three", Path("fixture.py").read_text())
    subprocess.run(["one", value])
    subprocess.run(["two"])
"""
    assert inspect_source(source.replace(b'directory / f"{name}.py"', path), Path("driver.py")) == [
        Finding(line, wrapper, "generated launcher", dynamic=dynamic) for line, dynamic in [(11, False), (12, True)] for wrapper in (7, 9)
    ]


def test_parameter_hides_module_launcher() -> None:
    source = rb"""def install(directory, source):
    script = directory / "tool.py"
    script.write_text(source)
    (directory / "tool.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n')
def collect(install):
    install(None, "ordinary data")
collect(lambda *_: None)
install(directory, "print(42)")
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(8, 4, "generated launcher", dynamic=False)]


@pytest.mark.parametrize(("signature", "callback"), [("install=install", "install"), ("*, launch=install", "launch")])
def test_parameter_captures_launcher_default(signature: str, callback: str) -> None:
    source = rb"""def install(directory, source):
    script = directory / "tool.py"
    script.write_text(source)
    (directory / "tool.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n')
def collect(SIGNATURE):
    CALLBACK(directory, "print(42)")
collect()
"""
    driver = source.replace(b"SIGNATURE", signature.encode()).replace(b"CALLBACK", callback.encode())
    assert inspect_source(driver, Path("driver.py")) == [Finding(6, 4, "generated launcher", dynamic=False)]


def test_local_function_replaces_launcher_default() -> None:
    source = rb"""def install(directory, source):
    script = directory / "tool.py"
    script.write_text(source)
    (directory / "tool.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n')
def collect(launch=install):
    def launch(directory, data):
        pass
    launch(directory, "ordinary data")
def build(launch=install):
    def launch(directory, source):
        script = directory / "local.py"
        script.write_text(source)
        (directory / "local.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n')
    launch(directory, "print(42)")
collect()
build()
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(14, 13, "generated launcher", dynamic=False)]


@pytest.mark.parametrize("caller_first", [False, True])
def test_launcher_redefined_before_caller_runs(*, caller_first: bool) -> None:
    original = b"def install(directory, data): pass\n"
    caller = b'def collect():\n    install(directory, "print(42)")\n'
    launcher = rb"""def install(directory, source):
    script = directory / "tool.py"
    script.write_text(source)
    (directory / "tool.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n')
"""
    source = original + (caller + launcher if caller_first else launcher + caller) + b"collect()\n"
    assert inspect_source(source, Path("driver.py")) == [Finding(3 if caller_first else 7, 7 if caller_first else 5, "generated launcher", dynamic=False)]


@pytest.mark.parametrize("replacement", [b"install = None\n", b"def install(directory, data): pass\n"])
def test_launcher_call_precedes_final_module_replacement(replacement: bytes) -> None:
    source = rb"""def caller(directory):
    install(directory, "print(42)")
def install(directory, source):
    script = directory / "tool.py"
    script.write_text(source)
    (directory / "tool.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n')
caller(directory)
"""
    assert inspect_source(source + replacement, Path("driver.py")) == [Finding(2, 6, "generated launcher", dynamic=False)]


@pytest.mark.parametrize("local", [b"", b"def install_tool(directory, data): pass\n"])
def test_conftest_launcher_is_visible_without_console_script_classification(tmp_path: Path, local: bytes) -> None:
    helper = tmp_path / "conftest.py"
    helper.write_bytes(rb"""@pytest.fixture
def install_tool():
    def install(directory, source):
        script = directory / "tool.py"
        script.write_text(source)
        (directory / "tool.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n')
    return install
""")
    driver = tmp_path / "test_driver.py"
    driver.write_bytes(local + b'def test_tool(tmp_path, install_tool):\n    install_tool(tmp_path, "print(42)")\n')
    result = subprocess.run(  # noqa: S603 - the scanner parses both fixtures without executing them.
        [sys.executable, "-I", str(CHECK), "--", str(driver), str(helper)], capture_output=True, text=True, check=False, timeout=30
    )
    assert result.returncode == 1, result.stderr
    assert f"{driver}:{3 if local else 2} -> {helper}:6" in result.stdout
    assert "generated launcher" in result.stdout
    assert "console_scripts" not in result.stdout


@pytest.mark.parametrize(("relative_driver", "relative_helper"), [(False, True), (True, False), (True, True), (False, False)])
def test_ancestor_fixture_preserves_supplied_paths(tmp_path: Path, *, relative_driver: bool, relative_helper: bool) -> None:
    helper = tmp_path / "conftest.py"
    helper.write_bytes(rb"""@pytest.fixture
def install_tool():
    def install(directory, source):
        script = directory / "tool.py"
        script.write_text(source)
        (directory / "tool.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n')
    return install
""")
    driver = tmp_path / "suite/test_driver.py"
    driver.parent.mkdir()
    driver.write_bytes(b'def test_tool(tmp_path, install_tool):\n    install_tool(tmp_path, "print(42)")\n')
    caller = driver.relative_to(tmp_path) if relative_driver else driver
    provider = helper.relative_to(tmp_path) if relative_helper else helper
    result = subprocess.run(  # noqa: S603 - only parse the supplied driver and ancestor.
        [sys.executable, "-I", str(CHECK), "--", str(caller), str(provider)], cwd=tmp_path, capture_output=True, text=True, check=False, timeout=30
    )
    assert result.returncode == 1, result.stderr
    assert result.stdout.startswith(f"{caller}:2 -> {provider}:6 (generated launcher)")


@pytest.mark.parametrize("override", ["module", "nearer-conftest"])
def test_nearer_inert_fixture_shadows_launcher(tmp_path: Path, override: str) -> None:
    ancestor = tmp_path / "conftest.py"
    ancestor.write_bytes(rb"""@pytest.fixture
def install_tool():
    def install(directory, source):
        script = directory / "tool.py"
        script.write_text(source)
        (directory / "tool.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n')
    return install
""")
    nested = tmp_path / "suite"
    nested.mkdir()
    harmless = b"@pytest.fixture\ndef install_tool():\n    return lambda directory, source: None\n"
    nearer = nested / "conftest.py"
    nearer.write_bytes(harmless if override == "nearer-conftest" else b"")
    driver = nested / "test_driver.py"
    driver.write_bytes((harmless if override == "module" else b"") + b'def test_tool(tmp_path, install_tool):\n    install_tool(tmp_path, "print(42)")\n')
    result = subprocess.run(  # noqa: S603 - only parse supplied modules.
        [sys.executable, "-I", str(CHECK), "--", str(driver), str(ancestor), str(nearer)], capture_output=True, text=True, check=False, timeout=30
    )
    assert result.returncode == 0, result.stderr
    assert not result.stdout


@pytest.mark.parametrize(
    ("prefix", "expected"),
    [
        (b"@pytest.fixture\ndef install_tool(): pass\nfrom helpers import install_tool\n", True),
        (b"from helpers import install_tool\n@pytest.fixture\ndef install_tool(): pass\n", False),
        (b'@pytest.fixture(name="other")\ndef install_tool(): pass\n', True),
        (b'@pytest.fixture(name="install_tool")\ndef other(): pass\n', False),
        (b"@pytest.fixture\ndef install_tool(install_tool):\n    return install_tool\n", True),
        (b"@pytest.fixture\ndef install_tool(install_tool=lambda directory, source: None):\n    return install_tool\n", False),
        (b"@pytest.fixture\ndef install_tool(*, install_tool=lambda directory, source: None):\n    return install_tool\n", False),
    ],
)
def test_registered_fixture_binding(tmp_path: Path, prefix: bytes, *, expected: bool) -> None:
    helper = tmp_path / ("helpers.py" if b"from helpers" in prefix else "conftest.py")
    helper.write_bytes(rb"""@pytest.fixture
def install_tool():
    def install(directory, source):
        script = directory / "tool.py"
        script.write_text(source)
        (directory / "tool.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n')
    return install
""")
    driver = tmp_path / "test_driver.py"
    driver.write_bytes(prefix + b'def test_tool(tmp_path, install_tool):\n    install_tool(tmp_path, "print(42)")\n')
    result = subprocess.run(  # noqa: S603 - only parse supplied modules.
        [sys.executable, "-I", str(CHECK), "--", str(driver), str(helper)], capture_output=True, text=True, check=False, timeout=30
    )
    assert result.returncode == int(expected), result.stderr
    location = f"{driver}:{len(prefix.splitlines()) + 2} -> {helper}:6"
    assert (location in result.stdout) is expected


def test_indirect_parent_fixture_delegation_is_incomplete(tmp_path: Path) -> None:
    helper = tmp_path / "helpers.py"
    helper.write_bytes(rb"""@pytest.fixture(name="install_tool")
def factory():
    def install(directory, source):
        script = directory / "tool.py"
        script.write_text(source)
        (directory / "tool.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n')
    return install
""")
    parent = tmp_path / "conftest.py"
    parent.write_bytes(b"from helpers import factory as builder\n")
    driver = tmp_path / "test_driver.py"
    driver.write_bytes(b"""@pytest.fixture
def install_tool(install_tool):
    return adapt(install_tool)
def test_tool(tmp_path, install_tool):
    install_tool(tmp_path, "print(42)")
""")
    result = subprocess.run(  # noqa: S603 - only parse supplied modules.
        [sys.executable, "-I", str(CHECK), "--", str(driver), str(parent), str(helper)], capture_output=True, text=True, check=False, timeout=30
    )
    assert result.returncode == 2
    assert f"{driver}: incomplete review" in result.stderr
    assert not result.stdout


def test_offline_console_fixture_is_a_manual_lead(tmp_path: Path) -> None:
    helper = tmp_path / "conftest.py"
    helper.write_bytes(rb"""@pytest.fixture
def install_tool():
    def install(name, source):
        with ZipFile(wheel, "w") as archive:
            archive.writestr(f"{name}.py", source.encode())
            archive.writestr("tool.dist-info/entry_points.txt", f"[console_scripts]\n{name} = {name}:main\n")
    return install
""")
    driver = tmp_path / "test_driver.py"
    driver.write_bytes(rb"""PROGRAM = "def main():\n    print('private literal')"
def test_tool(install_tool):
    install_tool("demo", PROGRAM)
    subprocess.run(["demo"])
""")
    result = subprocess.run(  # noqa: S603 - fixed isolated scanner, fixture files are only parsed.
        [sys.executable, "-I", str(CHECK), "--", str(driver), str(helper)], capture_output=True, text=True, check=False, timeout=30
    )
    assert result.returncode == 1, result.stderr
    assert f"{driver}:1 -> {helper}:5" in result.stdout
    assert "manual" in result.stdout
    assert "console_scripts" in result.stdout
    assert "fixed source" in result.stdout
    assert "private literal" not in result.stdout


def test_inert_python_writes_have_no_launcher() -> None:
    source = rb"""
def save(folder, name, source):
    script = folder / f"{name}.py"
    script.write_text(source)
    (folder / "example.md").write_text(f'Example: python {script}')
    archive.writestr(f"{name}.py", source.encode())
    subprocess.run([sys.executable, "fixture.py", script, source])
save(tmp_path, "sample", "print(1)")
"""
    assert inspect_source(source, Path("driver.py")) == []


@pytest.mark.parametrize("member", [b"tool.py", b"tool/__init__.py"])
@pytest.mark.parametrize(("entry", "expected"), [("tool", True), ("other", False)])
def test_fixture_wheel_member_table_matches_only_console_module(member: bytes, entry: str, *, expected: bool) -> None:
    source = rb"""@pytest.fixture
def installer():
    def install(package, source):
        members = {
            "tool.py": source.encode("utf-8"),
            f"{package}.dist-info/entry_points.txt": b"[console_scripts]\ndemo = MODULE:main\n",
        }
        with ZipFile(path, "w") as wheel:
            for name, payload in members.items():
                wheel.writestr(name, payload)
    return install
def test_console(installer, arg):
    installer("demo", f"def main():\n    print({arg})")
"""
    findings = inspect_source(source.replace(b"MODULE", entry.encode()).replace(b"tool.py", member), Path("test_tools.py"))
    assert findings == ([Finding(13, 10, "manual review of console_scripts", dynamic=True)] if expected else [])


@pytest.mark.parametrize("import_first", [False, True])
def test_launcher_import_tracks_source_order(tmp_path: Path, *, import_first: bool) -> None:
    helper = tmp_path / "helpers.py"
    helper.write_bytes(rb"""def launch(directory, source):
    script = directory / "tool.py"
    script.write_text(source)
    (directory / "tool.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n')
""")
    driver = tmp_path / "driver.py"
    local = b"def launch(directory, data): pass\n"
    imported = b"from helpers import launch\n"
    driver.write_bytes((imported + local if import_first else local + imported) + b'launch(folder, "print(1)")\n')
    result = subprocess.run(  # noqa: S603 - the scanner parses both files without executing them.
        [sys.executable, "-I", str(CHECK), "--", str(driver), str(helper)], capture_output=True, text=True, check=False, timeout=30
    )
    assert result.returncode == (0 if import_first else 1), result.stderr
    assert (f"{driver}:3 -> {helper}:4" in result.stdout) is not import_first


def test_wrapper_replay_keeps_local_launcher_import(tmp_path: Path) -> None:
    helper = tmp_path / "helpers.py"
    helper.write_bytes(rb"""def launch(directory, source):
    script = directory / "tool.py"
    script.write_text(source)
    (directory / "tool.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n')
""")
    driver = tmp_path / "driver.py"
    driver.write_bytes(b"""def forward(directory, source):
    from helpers import launch
    launch(directory, source)
forward(folder, "print(1)")
""")
    result = subprocess.run(  # noqa: S603 - only parse the supplied helper and wrapper.
        [sys.executable, "-I", str(CHECK), "--", str(driver), str(helper)], capture_output=True, text=True, check=False, timeout=30
    )
    assert result.returncode == 1, result.stderr
    assert f"{driver}:4 -> {helper}:4" in result.stdout


@pytest.mark.parametrize(
    ("module", "replacement", "status"),
    [
        ("helpers.py", b"launch = lambda directory, source: None\n", 0),
        ("helpers.py", b"launch = None\n", 0),
        ("helpers.py", b"launch = launch\n", 1),
        ("helpers.py", b"saved = launch\nlaunch = None\nlaunch: Callable = saved\n", 1),
        ("helpers.py", b"launch: Callable = lambda directory, source: None\n", 0),
        ("helpers.py", b"launch: Callable\n", 1),
        ("helpers.py", b"slots = {}\nslots[tuple(launch for launch in range(1))] = None\n", 1),
        ("helpers.py", b"(prefix, [launch, *rest]) = (0, [lambda directory, source: None])\n", 0),
        ("helpers/__init__.py", b"", 1),
        ("helpers/__init__.py", b"launch: Callable = lambda directory, source: None\n", 0),
    ],
)
def test_imported_launcher_uses_final_export(tmp_path: Path, module: str, replacement: bytes, status: int) -> None:
    helper = tmp_path / module
    helper.parent.mkdir(exist_ok=True)
    helper.write_bytes(
        rb"""def launch(directory, source):
    script = directory / "tool.py"
    script.write_text(source)
    (directory / "tool.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n')
"""
        + replacement
    )
    driver = tmp_path / "driver.py"
    driver.write_bytes(b'from helpers import launch\nlaunch(folder, "print(1)")\n')
    result = subprocess.run(  # noqa: S603 - only parse the supplied modules.
        [sys.executable, "-I", str(CHECK), "--", str(driver), str(helper)], capture_output=True, text=True, check=False, timeout=30
    )
    assert result.returncode == status, result.stderr
    assert (f"{driver}:2 -> {helper}:4" in result.stdout) == bool(status)


@pytest.mark.parametrize(
    ("caller", "module", "local", "expected"),
    [
        ("a/driver.py", ".helpers", "a/helpers.py", False),
        ("a/driver.py", ".helpers", "a/helpers/__init__.py", True),
        ("a/sub/driver.py", "..helpers", "a/helpers.py", True),
        ("a/driver.py", ".", "a/__init__.py", True),
    ],
)
def test_relative_launcher_import_is_package_local(tmp_path: Path, caller: str, module: str, local: str, *, expected: bool) -> None:
    launcher = rb"""def install(directory, source):
    script = directory / "tool.py"
    script.write_text(source)
    (directory / "tool.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n')
"""
    driver, helper, other = tmp_path / caller, tmp_path / local, tmp_path / "b/helpers/__init__.py"
    for path in (driver, helper, other):
        path.parent.mkdir(parents=True, exist_ok=True)
    other.write_bytes(launcher)
    helper.write_bytes(launcher if expected else b"def install(directory, source): pass\n")
    driver.write_bytes(f'from {module} import install\ninstall(folder, "print(1)")\n'.encode())
    result = subprocess.run(  # noqa: S603 - only parse supplied modules.
        [sys.executable, "-I", str(CHECK), "--", str(driver), str(other), str(helper)], capture_output=True, text=True, check=False, timeout=30
    )
    assert result.returncode == int(expected), result.stderr
    assert (f"{driver}:2 -> {helper}:4" in result.stdout) is expected
    assert str(other) not in result.stdout


@pytest.mark.parametrize("second", ["other", "launcher", "noop", "package"])
def test_scoped_launcher_import_requires_one_matching_definition(tmp_path: Path, second: str) -> None:
    launcher = rb"""def install(directory, source):
    script = directory / "tool.py"
    script.write_text(source)
    (directory / "tool.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n')
"""
    modules = [tmp_path / "one/helpers.py", tmp_path / ("two/helpers/__init__.py" if second == "package" else "two/helpers.py")]
    for path in modules:
        path.parent.mkdir(parents=True)
    modules[0].write_bytes(launcher)
    modules[1].write_bytes({"other": launcher.replace(b"install(", b"other("), "noop": b"def install(directory, source): pass\n"}.get(second, launcher))
    driver = tmp_path / "driver.py"
    driver.write_bytes(b'from helpers import install as build\nbuild(folder, "print(1)")\n')
    result = subprocess.run(  # noqa: S603 - fixed scanner parses only these supplied files.
        [sys.executable, "-I", str(CHECK), "--", str(driver), *map(str, modules)], capture_output=True, text=True, check=False, timeout=30
    )
    if second != "other":
        assert result.returncode == 2
        assert f"{driver}: incomplete review" in result.stderr
        assert not result.stdout
    else:
        assert result.returncode == 1, result.stderr
        assert f"{driver}:2 -> {modules[0]}:4" in result.stdout
