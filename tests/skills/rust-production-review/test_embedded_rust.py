"""Inspect source as data without compiling the supplied programs."""

import subprocess
import sys
from pathlib import Path

import embedded_rust
import pytest
from embedded_rust import Finding, inspect_source

CHECK = Path(embedded_rust.__file__)


@pytest.mark.parametrize("driver", ["driver.py", "driver.rs"])
@pytest.mark.parametrize(("target", "count"), [("generated.rs", 1), ("./generated.rs", 1), ("sub/../generated.rs", 0), ("other.rs", 0)])
def test_compiler_matches_equivalent_literal_paths(driver: str, target: str, count: int) -> None:
    if driver.endswith(".py"):
        source = f'Path("./generated.rs").write_text(code)\nsubprocess.run(["rustc", "{target}"])'
    else:
        source = f'fs::write("./generated.rs", code)?;\nCommand::new("rustc").arg("{target}").status()?;'
    assert inspect_source(source.encode(), Path(driver)) == [Finding(1, 2, "rustc", dynamic=True)] * count


def test_equivalent_include_and_read_paths_keep_the_source_origin() -> None:
    source = b"""\
fs::write("./src/./generated.rs", code)?;
fs::write("copy.rs", fs::read("src/generated.rs")?)?;
include!("src/generated.rs");
Command::new("rustc").arg("./copy.rs").status()?;
"""
    assert inspect_source(source, Path("driver.rs")) == [Finding(1, 3, "include!", dynamic=True), Finding(1, 4, "rustc", dynamic=True)]


@pytest.mark.parametrize(
    ("command", "count"),
    [
        ('["rustc", path]', 1),
        ('["rustc", path if flag else "fixture.rs"]', 1),
        ('["rustc", path] if flag else ["helper"]', 1),
        ('["rustc", path] if False else ["echo"]', 0),
        ('["rustc", "fixture.rs" if True else path]', 0),
        ('["rustc", path] if True else ["echo"]', 1),
        ('["rustc"] + ["generated.rs"]', 1),
        ('("rustc",) + (path,)', 1),
        ('["echo"] + [path]', 0),
    ],
)
def test_concatenated_compiler_arguments(command: str, count: int) -> None:
    source = f'path = Path("generated.rs")\npath.write_text(code)\nsubprocess.run({command})'
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(2, 3, "rustc", dynamic=True)] * count


@pytest.mark.parametrize(
    "assignment",
    [
        'argv = ["rustc", path]',
        'argv = ["rustc", path] if flag else ["helper"]',
        'argv = ["rustc", "fixture.rs" if flag else path]',
        'argv: tuple = ("rustc", str(path))',
    ],
)
def test_saved_argv_keeps_generated_input_after_path_rebinding(assignment: str) -> None:
    source = f"""\
path = Path("generated.rs")
path.write_text(code)
{assignment}
path = Path("other.rs")
subprocess.run(argv)
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(2, 5, "rustc", dynamic=True)]


@pytest.mark.parametrize("assignment", ['argv = ("rustc", path)', 'argv = ["rustc", path if flag else "fixture.rs"]', 'argv: list = ["rustc", str(path)]'])
def test_saved_argv_does_not_pick_up_rebound_generated_input(assignment: str) -> None:
    source = f"""\
Path("generated.rs").write_text(code)
path = Path("other.rs")
{assignment}
path = Path("generated.rs")
subprocess.run(args=argv)
"""
    assert inspect_source(source.encode(), Path("driver.py")) == []


def test_saved_argv_uses_file_contents_at_each_launch() -> None:
    source = b"""\
path = Path("generated.rs")
argv = ["rustc", path]
path = Path("other.rs")
saved = argv
Path("generated.rs").write_text(code)
subprocess.run(saved)
Path("generated.rs").write_text(fixture.read_text())
subprocess.run(saved)
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(5, 6, "rustc", dynamic=True)]


def test_local_run_wrapper_keeps_its_own_argument_position() -> None:
    source = b"""\
subprocess.run(["rustc", "-"], input=code)
def run(cwd, argv):
    subprocess.run(argv, cwd=cwd)
Path("generated.rs").write_text(code)
run(root, ["rustc", "generated.rs"])
subprocess.run(args=["rustc", "generated.rs"])
"""
    assert inspect_source(source, Path("driver.py")) == [
        Finding(1, 1, "rustc stdin", dynamic=True),
        Finding(4, 5, "rustc", dynamic=True),
        Finding(4, 6, "rustc", dynamic=True),
    ]


def test_same_named_methods_and_local_wrappers_do_not_mask_imported_run() -> None:
    source = b"""\
from subprocess import run
class Driver:
    def run(self, argv):
        subprocess.run(argv)
    def compile(self):
        run(["rustc", "-"], input=code)
def other():
    def run(context, argv, **options):
        subprocess.run(argv, **options)
    run(["rustc", "-"], ["helper"], input=code)
    run(root, ["rustc", "-"], input=code)
run(["rustc", "-"], input=code)
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(line, line, "rustc stdin", dynamic=True) for line in (6, 11, 12)]


@pytest.mark.parametrize(
    ("driver", "source"),
    [
        (
            "driver.py",
            b"""\
Path("program.tmp").write_text("fn main() {}")
subprocess.run(["rustc", "--crate-name", "program", "program.tmp"])
subprocess.run(["rustc", "named.rs", "-o", "program.tmp"])
subprocess.run(["rustc", "--out-dir", "program.tmp", "named.rs"])
subprocess.run(["cargo", "check"])
""",
        ),
        (
            "driver.rs",
            b"""\
fs::write("program.tmp", "fn main() {}")?;
Command::new("rustc").args(["--crate-name", "program", "program.tmp"]).status()?;
Command::new("rustc").arg("named.rs").arg("-o").arg("program.tmp").status()?;
Command::new("rustc").args(["--out-dir", "program.tmp", "named.rs"]).status()?;
Command::new("cargo").arg("check").status()?;
""",
        ),
    ],
    ids=["python", "rust"],
)
def test_direct_compiler_input_is_distinct_from_option_values(driver: str, source: bytes) -> None:
    assert inspect_source(source, Path(driver)) == [Finding(1, 2, "rustc", dynamic=False)]


def test_compiler_option_values_are_not_input_even_with_a_module_suffix() -> None:
    source = b"""\
Path("output.rs").write_bytes(code)
subprocess.run(["rustc", "--edition=2024", "-o", "output.rs", "fixture.rs"])
subprocess.run(["rustc", "fixture.rs", "-o", "-"], input=code)
subprocess.run(["rustc", "--crate-name=demo", "--", "output.rs"])
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(1, 4, "rustc", dynamic=True)]


def test_only_rust_command_arguments_feed_the_compiler() -> None:
    source = b"""\
fs::write("program.tmp", generated)?;
Command::new("rustc").env("MODE", "dev").arg("program.tmp").status()?;
Command::new("rustc").current_dir("program.tmp").arg("named.rs").status()?;
Command::new("rustc").arg("named.rs").arg("-o").arg("program.tmp").status()?;
"""
    assert inspect_source(source, Path("driver.rs")) == [Finding(1, 2, "rustc", dynamic=True)]


@pytest.mark.parametrize(
    "arguments",
    ['arg("--out-dir").arg(std::env::temp_dir()).arg("demo.rs")', 'args(["--out-dir", output(), "demo.rs"])', 'args(["--out-dir", output(), "demo.rs"],)'],
)
def test_unresolved_option_operand_retains_its_position(arguments: str) -> None:
    source = f"""\
fs::write("demo.rs", "fn main() {{}}")?;
Command::new("rustc").{arguments}.status()?;
Command::new("rustc").arg("named.rs").arg("-o").arg("demo.rs").status()?;
"""
    assert inspect_source(source.encode(), Path("driver.rs")) == [Finding(1, 2, "rustc", dynamic=False)]


def test_python_class_does_not_change_the_method_or_module_path() -> None:
    source = b"""\
path = Path("generated.rs")
path.write_text(code)
class Options:
    path = Path("other.rs")
    subprocess.run(["rustc", path])
    Path("class.rs").write_text(code)
    def compile(self):
        subprocess.run(["rustc", path])
subprocess.run(["rustc", path])
subprocess.run(["rustc", "class.rs"])
"""
    assert inspect_source(source, Path("driver.py")) == [
        Finding(2, 8, "rustc", dynamic=True),
        Finding(2, 9, "rustc", dynamic=True),
        Finding(6, 10, "rustc", dynamic=True),
    ]


def test_formatted_options_and_equivalent_paths() -> None:
    source = b"""\
Path("demo.rs").write_text(code)
subprocess.run(["rustc", f"--edition={edition}", "demo.rs"])
subprocess.run(["rustc", "named.rs", f"--emit={output}", "-o", "demo.rs"])
Path("src", "main.rs").write_text(code)
subprocess.run(["rustc", "other/main.rs"])
subprocess.run(["rustc", "src/main.rs"])
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(1, 2, "rustc", dynamic=True), Finding(4, 6, "rustc", dynamic=True)]


def test_local_import_shadows_only_the_enclosing_wrapper() -> None:
    source = b"""\
def run(label, argv, **kwargs):
    subprocess.run(argv, **kwargs)
def compile_here():
    from subprocess import run
    run(["rustc", "-"], input=code)
run(["rustc", "-"], ["other"], input=code)
run("check", ["rustc", "-"], input=code)
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(line, line, "rustc stdin", dynamic=True) for line in (5, 7)]


def test_keyword_calls_and_last_file_contents() -> None:
    source = b"""\
path = Path("demo.rs")
path.write_bytes(data=b"fn main() {}")
subprocess.run(args=["rustc", path])
path.write_text(code)
path.write_text(fixture.read_text())
subprocess.run(["rustc", path])
subprocess.run(args=["rustc", "-"], input=b"fn main() {}")
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(2, 3, "rustc", dynamic=False), Finding(7, 7, "rustc stdin", dynamic=False)]


def test_constructed_tools_match_only_the_executable_basename() -> None:
    data = b"""\
subprocess.run([Path(root, "bin", "rustc"), "-"], input=b"fn main() {}")
path = root / "src" / "generated.rs"
path.write_text(code)
compiler = root / "bin" / "rustc.exe"
subprocess.run([str(compiler), path])
subprocess.run([root / "bin" / "cargo", "check"])
"""
    assert inspect_source(data, Path("driver.py")) == [
        Finding(1, 1, "rustc stdin", dynamic=False),
        Finding(3, 5, "rustc", dynamic=True),
        Finding(3, 6, "cargo check", dynamic=True),
    ]


def test_constructed_tools_keep_directories_and_arguments_distinct() -> None:
    data = b"""\
Path(root, "src", "demo.rs").write_text(code)
subprocess.run([Path(root, "rustc", "other"), "-"], input=code)
subprocess.run(["helper", root / "bin" / "rustc", "-"], input=code)
subprocess.run([root / "bin" / "rustc", root / "tests" / "demo.rs"])
"""
    assert inspect_source(data, Path("driver.py")) == []


def test_constructed_tools_bind_the_name_when_the_path_is_built() -> None:
    data = b"""\
name = "rustc"
compiler = root / "bin" / name
name = "other"
helper = Path(root, "bin", name)
subprocess.run([compiler, "-"], input=code)
name = "rustc"
subprocess.run([helper, "-"], input=code)
"""
    assert inspect_source(data, Path("driver.py")) == [Finding(5, 5, "rustc stdin", dynamic=True)]


def test_saved_replacement_keeps_dynamic_parameter_after_rebinding() -> None:
    data = b"""\
def launch(expr):
    generated = fixture.read_text().replace("TOKEN", expr)
    expr = "fixed"
    subprocess.run(["rustc", "-"], input=generated.encode())
"""
    assert inspect_source(data, Path("driver.py")) == [Finding(2, 4, "rustc stdin", dynamic=True)]


def test_saved_replacement_does_not_pick_up_later_dynamic_values() -> None:
    data = b"""\
text = fixture.read_text()
patch = "fixed"
generated: str = text.replace("TOKEN", patch)
text = dynamic
patch = dynamic
Path("out.rs").write_text(generated.replace("a", "b"))
subprocess.run(["rustc", "out.rs"])
"""
    assert inspect_source(data, Path("driver.py")) == [Finding(2, 7, "rustc", dynamic=False)]


@pytest.mark.parametrize(
    ("arguments", "dynamic"),
    [
        ('token, ""', True),
        ('"x", "", count', True),
        ('"x", "", count=limit', True),
        ('"x", "", -limit', True),
        ('"x", "", 1', False),
        ('"x", "", -1', False),
        ('"x", "", count=+2', False),
    ],
)
def test_replacement_inputs_control_the_generated_source(arguments: str, *, dynamic: bool) -> None:
    source = f'text = template.read_text().replace({arguments})\nsubprocess.run(["rustc", "-"], input=text)\n'
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(1, 2, "rustc stdin", dynamic=dynamic)]


def test_literal_replacements_preserve_dynamic_origin() -> None:
    source = b"""code = f"fn main() {{ {expr} }}\\r\\n"
subprocess.run(["rustc", "-"], input=code.replace("\\r\\n", "\\n").encode())
subprocess.run(["rustc", "-"], input=base.read_text().replace("TOKEN", value).replace("a", "b"))
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(1, 2, "rustc stdin", dynamic=True), Finding(3, 3, "rustc stdin", dynamic=True)]


def test_block_shadowing_restores_names_but_keeps_writes_and_assignments() -> None:
    source = b"""\
fn compile() {
    let file = "generated.rs";
    let mut alias = "other.rs";
    fs::write(file, generated)?;
    {
        let file = "other.rs";
        Command::new("rustc").arg(file).status()?;
        alias = "inside.rs";
        fs::write(alias, generated)?;
    }
    Command::new("rustc").arg(file).status()?;
    Command::new("rustc").arg(alias).status()?;
}
"""
    assert inspect_source(source, Path("driver.rs")) == [Finding(4, 11, "rustc", dynamic=True), Finding(9, 12, "rustc", dynamic=True)]


def test_rust_literal_path_aliases_and_overwritten_sources() -> None:
    source = b"""\
let file = "demo.rs";
std::fs::write(file, "fn main() {}")?;
Command::new("rustc").arg("demo.rs").status()?;
fs::write("demo.rs", generated)?;
Command::new("rustc").arg(file).status()?;
fs::write(file, fs::read("fixture.rs")?)?;
Command::new("rustc").arg(file).status()?;
"""
    assert inspect_source(source, Path("driver.rs")) == [Finding(2, 3, "rustc", dynamic=False), Finding(4, 5, "rustc", dynamic=True)]


@pytest.mark.parametrize("read", ["read", "read_to_string"])
@pytest.mark.parametrize("stage", ["tmp.rs", "program.tmp"])
def test_rust_file_copies_keep_the_origin_at_read_time(read: str, stage: str) -> None:
    source = f"""\
fs::write("{stage}", generated)?;
fs::write("main.rs", fs::{read}("{stage}")?)?;
Command::new("rustc").arg("main.rs").status()?;
let input = PathBuf::from("{stage}");
let saved = std::fs::{read}(&input).unwrap();
fs::write(&input, include_bytes!("{stage}"))?;
fs::write("main.rs", fs::{read}("{stage}")?)?;
Command::new("rustc").arg("main.rs").status()?;
fs::write("main.rs", saved)?;
Command::new("rustc").arg("main.rs").status()?;
"""
    assert inspect_source(source.encode(), Path("driver.rs")) == [Finding(1, 3, "rustc", dynamic=True), Finding(1, 10, "rustc", dynamic=True)]


@pytest.mark.parametrize("read", ["read", "read_to_string"])
def test_rust_parameter_paths_are_local_to_the_driver(read: str) -> None:
    source = f"""\
fn run(stage: &Path, other: &Path, generated: &[u8]) {{
    fs::write(stage, generated)?;
    fs::write("main.rs", fs::{read}(stage)?)?;
    Command::new("rustc").arg("main.rs").status()?;
    fs::write("main.rs", fs::{read}(other)?)?;
    Command::new("rustc").arg("main.rs").status()?;
}}
fn copy(stage: &Path) {{
    fs::write("main.rs", fs::{read}(stage)?)?;
    Command::new("rustc").arg("main.rs").status()?;
}}
"""
    assert inspect_source(source.encode(), Path("driver.rs")) == [Finding(2, 4, "rustc", dynamic=True)]


def test_rust_copy_uses_the_entire_read_path() -> None:
    source = b"""\
let file = "input.rs";
fs::write(left.join(file), "fn main() {}")?;
fs::write("main.rs", fs::read(right.join(file))?)?;
Command::new("rustc").arg("main.rs").status()?;
fs::write("main.rs", fs::read(left.join(file))?)?;
Command::new("rustc").arg("main.rs").status()?;
"""
    assert inspect_source(source, Path("driver.rs")) == [Finding(2, 6, "rustc", dynamic=False)]


@pytest.mark.parametrize("read", ["read_bytes()", "read_text().encode()"])
@pytest.mark.parametrize("stage", ["source.rs", "program.tmp"])
def test_compiler_stdin_uses_contents_at_read_time(read: str, stage: str) -> None:
    source = f"""\
src = Path("{stage}")
original = src.{read}
src.write_bytes(code)
subprocess.run(["rustc", "-"], input=src.{read})
saved = src.{read}
src.write_bytes(template.read_bytes())
subprocess.run(["rustc", "-"], input=saved)
subprocess.run(["rustc", "-"], input=src.{read})
subprocess.run(["rustc", "-"], input=original)
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(3, 4, "rustc stdin", dynamic=True), Finding(3, 7, "rustc stdin", dynamic=True)]


@pytest.mark.parametrize("driver", ["driver.py", "build.rs"])
def test_only_rust_sources_imply_cargo_generation(driver: str) -> None:
    source = (
        b'Path("build.log").write_text(log)\nsubprocess.run(["cargo", "build"])\n'
        if driver == "driver.py"
        else b'fs::write("build.log", log)?;\nCommand::new("cargo").arg("build").status()?;'
    )
    assert inspect_source(source, Path(driver)) == []


@pytest.mark.parametrize("invoke_early", [False, True])
def test_helper_reads_current_input_at_each_call(*, invoke_early: bool) -> None:
    source = b"""\
src = Path("main.rs")
src.write_bytes(code)
def compile_now():
    subprocess.run(["rustc", "-"], input=src.read_bytes())
"""
    if invoke_early:
        source += b"compile_now()\n"
    source += b"src.write_bytes(template.read_bytes())\ncompile_now()\n"
    assert inspect_source(source, Path("driver.py")) == ([Finding(2, 4, "rustc stdin", dynamic=True)] if invoke_early else [])


def test_function_definition_preserves_outer_writes_and_pending_cargo() -> None:
    source = b"""\
Path("main.rs").write_text(code)
def restore():
    Path("main.rs").write_text(template.read_text())
    Path("other.rs").write_text(other)
subprocess.run(["rustc", "main.rs"])
subprocess.run(["cargo", "check"])
Path("main.rs").write_text(template.read_text())
subprocess.run(["rustc", "main.rs"])
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(1, 5, "rustc", dynamic=True), Finding(1, 6, "cargo check", dynamic=True)]


def test_called_helpers_update_the_outer_file_at_each_call() -> None:
    source = b"""\
def generate():
    Path("main.rs").write_text(code)
def restore():
    Path("main.rs").write_text(template.read_text())
generate()
subprocess.run(["rustc", "main.rs"])
restore()
subprocess.run(["rustc", "main.rs"])
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(2, 6, "rustc", dynamic=True)]


def test_rust_reassignment_updates_source_and_destination() -> None:
    source = b"""\
let mut src = include_str!("base.rs");
src = "fn main() {}";
fs::write("out.rs", src)?;
Command::new("rustc").arg("out.rs").status()?;
src = include_str!("base.rs");
fs::write("out.rs", src)?;
Command::new("rustc").arg("out.rs").status()?;
let mut file = "old.rs";
file = "new.rs";
fs::write(file, generated)?;
Command::new("rustc").arg("old.rs").status()?;
Command::new("rustc").arg("new.rs").status()?;
"""
    assert inspect_source(source, Path("driver.rs")) == [Finding(2, 4, "rustc", dynamic=False), Finding(10, 12, "rustc", dynamic=True)]


def test_compiler_stdin_uses_executable_basename() -> None:
    source = b"""\
let mut child = Command::new("/opt/bin/rustc").arg("-").stdin(Stdio::piped()).spawn()?;
let mut stdin = child.stdin.take().unwrap();
stdin.write_all(b"fn main() {}")?;
let mut other = Command::new("other").arg("rustc").arg("-").stdin(Stdio::piped()).spawn()?;
let mut stdin = other.stdin.take().unwrap();
stdin.write_all(b"data")?;
"""
    assert inspect_source(source, Path("driver.rs")) == [Finding(3, 3, "rustc stdin", dynamic=False)]


def test_rustc_stdin_belongs_to_the_child_across_other_commands() -> None:
    source = b"""\
let mut child = Command::new("rustc").arg("-").stdin(Stdio::piped()).spawn()?;
log.write_all(b"log text")?;
Command::new("helper").status()?;
child.stdin.take().unwrap().write_all(b"fn main() {}")?;
child = Command::new("helper").stdin(Stdio::piped()).spawn()?;
child.stdin.take().unwrap().write_all(b"data")?;
"""
    assert inspect_source(source, Path("driver.rs")) == [Finding(4, 4, "rustc stdin", dynamic=False)]


def test_separate_output_directories_do_not_overwrite_one_another() -> None:
    source = b"""\
fs::write(left.join("main.rs"), generated)?;
fs::write(right.join("main.rs"), include_bytes!("fixture.rs"))?;
Command::new("rustc").arg(right.join("main.rs")).status()?;
Command::new("rustc").arg(left.join("main.rs")).status()?;
let file = left.join("main.rs");
Command::new("rustc").arg(file).status()?;
"""
    assert inspect_source(source, Path("driver.rs")) == [Finding(1, 4, "rustc", dynamic=True), Finding(1, 6, "rustc", dynamic=True)]


def test_raw_and_quoted_components_resolve_to_the_same_path() -> None:
    source = b"""\
let file = root.join("src").join(r#"main.rs"#);
fs::write(file, generated)?;
Command::new("rustc").arg(root.join("src").join("main.rs")).status()?;
"""
    assert inspect_source(source, Path("driver.rs")) == [Finding(2, 3, "rustc", dynamic=True)]


@pytest.mark.parametrize(
    ("quoted", "raw"), [(r"out\\demo.rs", r"out\demo.rs"), (r"mod\x2e\u{72}s", "mod.rs"), (r"out\"demo.rs", 'out"demo.rs'), (r"dir\\n.rs", r"dir\n.rs")]
)
def test_rust_quoted_path_preserves_literal_identity(quoted: str, raw: str) -> None:
    source = f"""fs::write(r#"{raw}"#, generated)?;
Command::new("rustc").arg(r#"{quoted}"#).status()?;
Command::new("rustc").arg("{quoted}").status()?;
"""
    assert inspect_source(source.encode(), Path("driver.rs")) == [Finding(1, 3, "rustc", dynamic=True)]


def test_rust_constant_sources_and_function_parameters() -> None:
    source = b"""\
const TEMPLATE: &str = include_str!("fixture.rs");
const INLINE: &str = "fn main() {}";
fn copy() {
    fs::write("out.rs", TEMPLATE)?;
    Command::new("rustc").arg("out.rs").status()?;
    fs::write("out.rs", INLINE)?;
    Command::new("rustc").arg("out.rs").status()?;
}
fn compile(TEMPLATE: &str) {
    fs::write("out.rs", TEMPLATE)?;
    Command::new("rustc").arg("out.rs").status()?;
}
"""
    assert inspect_source(source, Path("driver.rs")) == [Finding(2, 7, "rustc", dynamic=False), Finding(10, 11, "rustc", dynamic=True)]


def test_rust_join_resolves_constant_at_write_and_launch() -> None:
    source = b"""\
const FILE: &str = "demo.rs";
fs::write(out.join(FILE), generated)?;
Command::new("rustc").arg(out.join("demo.rs")).status()?;
Command::new("rustc").arg(out.join(FILE)).status()?;
"""
    assert inspect_source(source, Path("build.rs")) == [
        Finding(2, 2, "build.rs generation", dynamic=True),
        Finding(2, 3, "rustc", dynamic=True),
        Finding(2, 4, "rustc", dynamic=True),
    ]


def test_rust_pathbuf_constructor_preserves_compiler_input() -> None:
    source = b"""\
let file = std::path::PathBuf::from("demo.rs");
std::fs::write(&file, "fn main() {}")?;
Command::new("rustc").arg(&file).status()?;
"""
    assert inspect_source(source, Path("driver.rs")) == [Finding(2, 3, "rustc", dynamic=False)]


def test_cargo_lead_does_not_consume_the_compiler_input() -> None:
    source = b"""\
Path("demo.rs").write_text(source)
subprocess.run(["cargo", "check"])
subprocess.run(["cargo", "test"])
subprocess.run(["rustc", "demo.rs"])
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(1, 2, "cargo check", dynamic=True), Finding(1, 4, "rustc", dynamic=True)]


@pytest.mark.parametrize("method", ["status", "output", "spawn"])
def test_only_launched_commands_consume_pending_sources(method: str) -> None:
    source = f"""\
fs::write("generated.rs", "pub fn generated() {{}}")?;
Command::new("cargo").arg("check");
Command::new("rustc").arg("generated.rs").env("result", other.output()?);
Command::new("cargo").arg("test").{method}()?;
"""
    assert inspect_source(source.encode(), Path("driver.rs")) == [Finding(1, 4, "cargo test", dynamic=False)]


@pytest.mark.parametrize(("argument", "expected"), [("args", True), ("&alias", True), ("other", False), ("options", False)])
def test_saved_rust_argument_arrays_capture_elements(argument: str, *, expected: bool) -> None:
    source = f"""\
fs::write("demo.rs", "fn main() {{}}")?;
let file = "demo.rs";
let args = [file];
let alias = args;
let file = "other.rs";
let other = [file];
let options = ["-o", "demo.rs", file];
Command::new("rustc").args({argument}).status()?;
"""
    assert inspect_source(source.encode(), Path("driver.rs")) == ([Finding(1, 8, "rustc", dynamic=False)] if expected else [])


@pytest.mark.parametrize("driver", ["driver.py", "driver.rs"])
@pytest.mark.parametrize("overwrite", ["conditional", "unconditional", "both", "different", "partial", "multiple"])
def test_compiler_sees_all_possible_file_origins(driver: str, overwrite: str) -> None:
    if driver == "driver.py":
        write = "path.write_text(fixture.read_text())"
        start = 'path = Path("out.rs")\npath.write_text("fn main() {}")'
        end = 'subprocess.run(["rustc", path])'
        branch = f"if use_fixture: {write}"
        alternative = "else: path.write_text(program)"
        other_copy = f"else: {write}"
        partial = f"elif other: {write}"
        multiple = "if edit: path.write_text(program)"
    else:
        write = 'fs::write(path, include_bytes!("fixture.rs"))?;'
        start = 'let path = "out.rs";\nfs::write(path, "fn main() {}")?;'
        end = 'Command::new("rustc").arg(path).status()?;'
        branch = f"if use_fixture {{ {write} }}"
        alternative = "else { fs::write(path, program)?; }"
        other_copy = f"else {{ {write} }}"
        partial = f"else if other {{ {write} }}"
        multiple = "if edit { fs::write(path, program)?; }"
    body = {
        "conditional": branch,
        "unconditional": write,
        "both": branch + "\n" + other_copy,
        "different": branch + "\n" + alternative,
        "partial": branch + "\n" + partial,
        "multiple": multiple,
    }
    expected = {
        "conditional": [Finding(2, 4, "rustc", dynamic=False)],
        "different": [Finding(4, 5, "rustc", dynamic=True)],
        "partial": [Finding(2, 5, "rustc", dynamic=False)],
        "multiple": [Finding(2, 4, "rustc", dynamic=False), Finding(3, 4, "rustc", dynamic=True)],
    }
    assert inspect_source(f"{start}\n{body[overwrite]}\n{end}".encode(), Path(driver)) == expected.get(overwrite, [])


@pytest.mark.parametrize(
    ("branch", "expected"),
    [
        ('fs::write("out.rs", b"fn main() {}")?;', [Finding(1, 9, "rustc", dynamic=False)]),
        ('data = fs::read("out.rs")?;', []),
        ('data = fs::read("out.rs")?; fs::write("out.rs", b"fn main() {}")?;', []),
        ("data = build_program();", [Finding(4, 9, "rustc", dynamic=True)]),
    ],
)
def test_saved_rust_source_keeps_origins_from_each_arm(branch: str, expected: list[Finding]) -> None:
    source = f"""\
let mut data = b"fn main() {{}}".to_vec();
fs::write("out.rs", include_bytes!("fixture.rs"))?;
if flag {{
    {branch}
}} else {{
    data = fs::read("out.rs")?;
}}
fs::write("copy.rs", data)?;
Command::new("rustc").arg("copy.rs").status()?;
"""
    assert inspect_source(source.encode(), Path("driver.rs")) == expected


@pytest.mark.parametrize(("destination", "count"), [("unused.rs", 0), ("copy.rs", 1), ("independent", 1)])
def test_saved_rust_source_uses_reachable_destination(destination: str, count: int) -> None:
    separate = 'if other { output = "copy.rs"; }' if destination == "independent" else ""
    source = f"""\
let mut data = include_str!("fixture.rs");
let mut output = "unused.rs";
fs::write("copy.rs", include_str!("fixture.rs"))?;
if flag {{
    data = "fn main() {{}}";
    output = "{destination}";
}} else {{
    data = include_str!("fixture.rs");
    output = "copy.rs";
}}
{separate}
fs::write(output, data)?;
Command::new("rustc").arg("copy.rs").status()?;
"""
    assert inspect_source(source.encode(), Path("driver.rs")) == [Finding(5, 13, "rustc", dynamic=False)] * count


@pytest.mark.parametrize(
    ("initial", "updated", "use", "compiled"),
    [("demo.rs", "other.rs", "args", False), ("demo.rs", "other.rs", "copy", True), ("other.rs", "demo.rs", "args", True)],
)
def test_saved_array_slot_replacement(initial: str, updated: str, use: str, *, compiled: bool) -> None:
    source = f"""\
fs::write("demo.rs", "fn main() {{}}")?;
let mut args = ["{initial}"];
let copy = args;
args[0] = "{updated}";
Command::new("rustc").args({use}).status()?;
"""
    assert inspect_source(source.encode(), Path("driver.rs")) == ([Finding(1, 5, "rustc", dynamic=False)] if compiled else [])


def test_python_branch_reassignments_reach_compiler() -> None:
    source = b"""\
program = "fn main() {}"
if flag:
    program = supplied
Path("out.rs").write_text(program)
subprocess.run(["rustc", "out.rs"])
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(1, 5, "rustc", dynamic=False), Finding(3, 5, "rustc", dynamic=True)]


@pytest.mark.parametrize(
    ("target", "original", "changed", "command"),
    [("path", '"other.rs"', '"demo.rs"', '["rustc", path]'), ("args", '["rustc", "other.rs"]', '["rustc", "demo.rs"]', "args")],
)
def test_python_branch_selects_compiler_input(target: str, original: str, changed: str, command: str) -> None:
    source = f'Path("demo.rs").write_text(program)\n{target} = {original}\nif flag: {target} = {changed}\nsubprocess.run({command})'
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(1, 4, "rustc", dynamic=True)]


def test_python_conditional_path_components_at_write_read_and_launch() -> None:
    source = b"""\
root = Path("a")
if flag: root = Path("b")
(root / "demo.rs").write_text(program)
subprocess.run(["rustc", "a/demo.rs"])
subprocess.run(["rustc", "-"], input=Path(root, "demo.rs").read_text())
Path("a/next.rs").write_text(other)
subprocess.run(["rustc", root / "next.rs"])
"""
    assert inspect_source(source, Path("driver.py")) == [
        Finding(3, 4, "rustc", dynamic=True),
        Finding(3, 5, "rustc stdin", dynamic=True),
        Finding(6, 7, "rustc", dynamic=True),
    ]


@pytest.mark.parametrize("independent", [False, True])
def test_only_feasible_python_command_combinations_reach_cargo(*, independent: bool) -> None:
    branch = 'if other: action = "--version"' if independent else '    action = "--version"'
    source = f"""\
Path("demo.rs").write_text(program)
tool = "echo"
action = "check"
if flag:
    tool = "cargo"
{branch}
subprocess.run([tool, action])
"""
    assert inspect_source(source.encode(), Path("driver.py")) == ([Finding(1, 7, "cargo check", dynamic=True)] if independent else [])


@pytest.mark.parametrize("consumer", ["", 'Command::new("echo").args(counts).status()?;', 'Command::new("rustc").args(counts);'])
def test_unrelated_indexed_array_keeps_real_findings(consumer: str) -> None:
    source = f"""\
let mut counts = [0, 0];
counts[index] = 1;
{consumer}
fs::write("demo.rs", program)?;
Command::new("rustc").arg("demo.rs").status()?;
"""
    assert inspect_source(source.encode(), Path("driver.rs")) == [Finding(4, 5, "rustc", dynamic=True)]


def test_unresolved_array_at_compiler_launch_requires_manual_review() -> None:
    source = b'let mut args = ["demo.rs"]; args[index] = file; Command::new("rustc").args(args).status()?;'
    with pytest.raises(ValueError, match="Unresolved compiler argument"):
        inspect_source(source, Path("driver.rs"))


@pytest.mark.parametrize("otherwise", ["", 'else { args[0] = "last.rs"; }'])
def test_conditional_array_writes_preserve_only_reachable_inputs(otherwise: str) -> None:
    source = f"""\
fs::write("demo.rs", program)?;
let mut args = ["demo.rs"];
if flag {{ args[0] = "other.rs"; }} {otherwise}
Command::new("rustc").args(args).status()?;
"""
    assert inspect_source(source.encode(), Path("driver.rs")) == ([] if otherwise else [Finding(1, 4, "rustc", dynamic=True)])


@pytest.mark.parametrize("independent", [False, True])
def test_rust_builder_and_array_choices_share_one_branch(*, independent: bool) -> None:
    branch = '} if other { args = ["--version"];' if independent else '    args = ["--version"];'
    source = f"""\
fs::write("demo.rs", program)?;
let mut cmd = Command::new("echo");
let mut args = ["check"];
if flag {{
    cmd = Command::new("cargo");
{branch}
}}
cmd.args(args).status()?;
"""
    assert inspect_source(source.encode(), Path("driver.rs")) == ([Finding(1, 8, "cargo check", dynamic=True)] if independent else [])


@pytest.mark.parametrize("compile_source", [False, True])
def test_irrelevant_assignments_leave_branch_budget_for_compiler(*, compile_source: bool) -> None:
    initial = "".join(f"let mut value{i} = 0;\n" for i in range(7))
    updates = "".join(f"if flag{i} {{ value{i} = 1; }}\n" for i in range(7))
    source = initial + updates + 'println!("{value0}");\n'
    if compile_source:
        source += 'fs::write("main.rs", source)?;\nCommand::new("rustc").arg("main.rs").status()?;'
    assert inspect_source(source.encode(), Path("driver.rs")) == ([Finding(16, 17, "rustc", dynamic=True)] if compile_source else [])


@pytest.mark.parametrize("compiler_first", [False, True])
def test_branch_budget_cannot_discard_a_compiler_launch(*, compiler_first: bool) -> None:
    alternatives = "\n".join(f'if flag{i} {{ cmd.arg("arg{i}"); }}' for i in range(6))
    echo = f'cmd = Command::new("echo");\n{alternatives}'
    compiler = 'cmd = Command::new("rustc"); cmd.arg("demo.rs");'
    first, second = (compiler, echo) if compiler_first else (echo, compiler)
    source = f"let mut cmd;\nif flag {{ {first} }} else {{ {second} }}\ncmd.status()?;"
    with pytest.raises(ValueError, match="Unresolved compiler argument"):
        inspect_source(source.encode(), Path("driver.rs"))


@pytest.mark.parametrize(
    ("inner", "count"),
    [
        ('let cmd = cmd.arg("out.rs");', 1),
        ('let cmd = cmd.arg("--verbose"); cmd.arg("out.rs");', 1),
        ('let mut cmd = Command::new("rustc"); cmd.arg("out.rs");', 0),
    ],
)
def test_shadowing_builder_only_updates_shared_command(inner: str, count: int) -> None:
    source = f"""\
fs::write("out.rs", "fn main() {{}}")?;
let mut cmd = Command::new("rustc");
{{
    {inner}
}}
cmd.status()?;
"""
    assert inspect_source(source.encode(), Path("driver.rs")) == [Finding(1, 6, "rustc", dynamic=False)] * count


def test_saved_builder_consumes_at_launch_and_keeps_its_arguments() -> None:
    source = b"""\
let mut compiler = Command::new("rustc");
compiler.arg("demo.rs");
fs::write("demo.rs", source)?;
compiler.status()?;
let mut check = Command::new("cargo");
check.arg("test");
check.output()?;
"""
    assert inspect_source(source, Path("driver.rs")) == [Finding(3, 4, "rustc", dynamic=True), Finding(3, 7, "cargo test", dynamic=True)]


def test_python_driver_tracks_module_and_patch_through_real_launch_sites() -> None:
    source = b'''
def invoke(args):
    subprocess.run(args, check=True)
module = repo / "src/helper.rs"
code = b"""pub fn answer() -> u8 {
    42
}"""
module.write_bytes(code)
clippy = [cargo, "clippy", "--offline"]
invoke(clippy)
adaptive = source / "src/adaptive.rs"
adaptive.write_bytes(adaptive.read_bytes().replace(b"old()", b"new()"))
subprocess.run(["cargo", "test"])
'''
    assert inspect_source(source, Path("driver.py")) == [Finding(5, 10, "cargo clippy", dynamic=False), Finding(12, 13, "cargo test", dynamic=False)]


def test_compiler_stdin_and_generated_path(tmp_path: Path) -> None:
    driver = tmp_path / "test compiler.py"
    driver.write_bytes(
        b'code = f"fn main() {{ {value} }}".encode()\n'
        b'subprocess.run(["rustc", "-"], input=code)\n'
        b'path = root / "generated.rs"\n'
        b'path.write_text("fn main() { " + expression + " }")\n'
        b'run(["rustc", str(path)])\n'
    )
    result = subprocess.run([sys.executable, "-I", str(CHECK), "--", str(driver)], capture_output=True, text=True, check=False, timeout=10)  # noqa: S603
    assert result.returncode == 1
    assert result.stderr == ""
    assert f"{driver}:1 -> {driver}:2 (rustc stdin)" in result.stdout
    assert f"{driver}:4 -> {driver}:5 (rustc)" in result.stdout
    assert result.stdout.count("data can become Rust syntax") == 2
    assert result.stdout.count(".rs fixture") == 2
    assert "expression" not in result.stdout


def test_rust_raw_strings_formatting_and_generated_includes() -> None:
    source = b"""
let code = r#"fn main() {
    println!("hello");
}"#;
let file = dir.join("demo.rs");
std::fs::write(&file, code)?;
Command::new("rustc").arg(&file).status()?;
let derived = format!("pub const COUNT: usize = {};", input);
fs::write("generated.rs", derived)?;
include!("generated.rs");
"""
    assert inspect_source(source, Path("tests/driver.rs")) == [Finding(2, 7, "rustc", dynamic=False), Finding(8, 10, "include!", dynamic=True)]


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("build.rs", b'let generated = format!("pub fn {}() {{}}", value);\nfs::write(out.join("gen.rs"), generated)?;'),
        ("probe.rs", b'let child = Command::new("rustc").arg("-").spawn()?;\nchild.stdin.take()?.write_all(format!("fn {}() {{}}", value).as_bytes())?;'),
    ],
)
def test_rust_dynamic_programs_have_actionable_diagnostics(name: str, source: bytes) -> None:
    [finding] = inspect_source(source, Path(name))
    assert finding.dynamic
    assert finding.execution == 2
    assert "data can become Rust syntax" in finding.diagnostic(Path(name))


def test_named_sources_parser_inputs_and_unrelated_literals_are_data() -> None:
    driver = b"""
sample = "fn main() {}"
parser.parse(sample)
notebook = {"cells": [{"source": sample}]}
subprocess.run(["git", "-c", "example.key=fn main() {}"])
path = tmp / "copied.rs"
path.write_bytes((fixtures / "probe.rs").read_bytes())
subprocess.run(["rustc", str(path)])
subprocess.run(["cargo", "metadata"])
"""
    rust = b"""
// fs::write("example.rs", "fn main() {}")?;
/* outer /* nested */ fs::write("example.rs", "fn wrong() {}")?; */
let text = r#"fn main() {}"#;
syn::parse_file(text)?;
std::fs::write("log.txt", text)?;
Command::new("rustc").arg("tests/fixtures/probe.rs").status()?;
"""
    assert inspect_source(driver, Path("test_tools.py")) == []
    assert inspect_source(rust, Path("src/lib.rs")) == []


def test_incomplete_scope_has_distinct_status(tmp_path: Path) -> None:
    missing = tmp_path / "missing.rs"
    result = subprocess.run([sys.executable, "-I", str(CHECK), str(missing)], capture_output=True, text=True, check=False, timeout=10)  # noqa: S603
    assert result.returncode == 2
    assert str(missing) in result.stderr


def test_build_script_resolves_joined_output_and_ignores_named_inputs() -> None:
    source = b"""
fn main() {
    let out = PathBuf::from(env::var_os("OUT_DIR").unwrap());
    let template = include_str!("fixtures/example.rs");
    fs::write(out.join("copy.rs"), template).unwrap();
    let source = r#"pub const VALUE: u32 = 1;"#;
    fs::write(out.join("settings.rs"), source).unwrap();
}
"""
    assert inspect_source(source, Path("build.rs")) == [Finding(6, 7, "build.rs generation", dynamic=False)]


def test_transformed_templates_are_generated_sources() -> None:
    source = b"""\
let template = include_str!("base.rs");
fs::write(out.join("a.rs"), include_str!("base.rs").replace("TOKEN", input))?;
fs::write(out.join("b.rs"), template.replace("TOKEN", input))?;
let modified = fs::read_to_string(path)?.replace("TOKEN", input);
fs::write(out.join("c.rs"), modified)?;
fs::write(out.join("d.rs"), format!("{}{}", include_str!("base.rs"), input))?;
fs::write(out.join("copy.rs"), fs::read_to_string(path)?)?;
fs::write(out.join("unchanged.rs"), template.as_bytes())?;
fs::write(out.join("bytes.rs"), include_bytes!("base.rs"))?;
"""
    assert inspect_source(source, Path("build.rs")) == [
        Finding(2, 2, "build.rs generation", dynamic=True),
        Finding(3, 3, "build.rs generation", dynamic=True),
        Finding(4, 5, "build.rs generation", dynamic=True),
        Finding(6, 6, "build.rs generation", dynamic=True),
    ]


@pytest.mark.parametrize("literal", [b"""'"'""", b"""b'"'"""])
def test_quote_character_does_not_hide_following_write(literal: bytes) -> None:
    source = b"let quote = " + literal + b';\nfs::write("gen.rs", "pub fn f() {}")?;'
    assert inspect_source(source, Path("build.rs")) == [Finding(2, 2, "build.rs generation", dynamic=False)]


def test_multipart_paths_keep_rust_filename_and_siblings_distinct() -> None:
    source = b"""\
output = Path(root, "generated.rs")
output.write_text("fn main() {}")
subprocess.run(["rustc", Path(root, "other.rs")])
subprocess.run(["rustc", str(output)])
Path(root, "src", "module.rs").write_text(code)
subprocess.run(["cargo", "check"])
"""
    assert inspect_source(source, Path("driver.py")) == [
        Finding(2, 4, "rustc", dynamic=False),
        Finding(2, 6, "cargo check", dynamic=False),
        Finding(5, 6, "cargo check", dynamic=True),
    ]


def test_multipart_path_matches_division_at_launch() -> None:
    source = b'Path(root, "src", "main.rs").write_text(code)\nsubprocess.run(["rustc", root / "src" / "main.rs"])\n'
    assert inspect_source(source, Path("driver.py")) == [Finding(1, 2, "rustc", dynamic=True)]


@pytest.mark.parametrize("driver", ["rust-style-hygiene/file_conventions_fixture.py", "rust-review-orchestrator/review_fixture.py"])
def test_compiled_dotfiles_fixtures_remain_external(driver: str) -> None:
    path = Path(__file__).resolve().parents[1] / driver
    assert inspect_source(path.read_bytes(), path) == []


@pytest.mark.parametrize(("args", "count"), [('str(unit), "--edition", "2024", "-o", str(root / "sample")', 1), ('"--version"', 0), ('"fixture.rs"', 0)])
def test_split_compiler_launch_keeps_bound_driver(args: str, count: int) -> None:
    source = f"""\
from processes import run_safe_command
def exercise(root, helper, enabled):
    unit = root / "sample.rs"
    unit.write_text(f'#[path = "{{helper.as_posix()}}"] mod helper;\\nfn main() {{{{}}}}\\n', encoding="utf-8")
    args = [{args}]
    if enabled:
        args.extend(["--cfg", 'feature="log"'])
    run_safe_command("rustc", args, timeout=60)
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(4, 8, "rustc", dynamic=True)] * count


@pytest.mark.parametrize("alias", [b"launch", b"run", b"check_call"])
def test_split_compiler_alias_and_conditional_source_extension(alias: bytes) -> None:
    source = b"""\
from processes import run_safe_command as launch
unit = root / "sample.rs"
unit.write_text("fn main() {}")
args = ["--edition", "2024"]
if enabled:
    args.extend([str(unit)])
launch("rustc", args)
"""
    assert inspect_source(source.replace(b"launch", alias), Path("driver.py")) == [Finding(3, 7, "rustc", dynamic=False)]


def test_local_import_shadows_split_launcher_alias() -> None:
    source = b"""from processes import run_safe_command as run
def build(unit):
    from subprocess import run
    unit = root / "main.rs"
    unit.write_text("fn main() {}")
    run(["rustc", str(unit)])
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(5, 6, "rustc", dynamic=False)]


@pytest.mark.parametrize(("saved", "count"), [(b"args", 1), (b"[]", 0)])
def test_split_compiler_alias_after_optional_flags(saved: bytes, count: int) -> None:
    source = b"""unit = root / "main.rs"
unit.write_text("fn main() {}")
args = []
saved = SAVED
if enabled:
    args.extend(["--cfg", "debug"])
args.extend([str(unit)])
run_safe_command("rustc", saved)
"""
    assert inspect_source(source.replace(b"SAVED", saved), Path("driver.py")) == [Finding(2, 8, "rustc", dynamic=False)] * count


@pytest.mark.parametrize("tail", ['["--edition", "2024"] + [str(unit)]', "[str(unit)] if enabled else []", '("--edition", "2024") + (str(unit),)'])
def test_split_compiler_extends_with_sequence_expression(tail: str) -> None:
    source = f"""unit = root / "main.rs"
unit.write_text("fn main() {{}}")
args = []
args.extend({tail})
run_safe_command("rustc", args)
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(2, 5, "rustc", dynamic=False)]


@pytest.mark.parametrize(
    ("receiver", "used", "initial", "count"), [("args", "saved", "args", 1), ("saved", "args", "args", 1), ("args", "saved", "args + []", 0)]
)
def test_split_compiler_alias_in_one_branch(receiver: str, used: str, initial: str, count: int) -> None:
    source = f"""unit = root / "main.rs"
unit.write_text("fn main() {{}}")
args = []
saved = {initial}
if enabled:
    saved = []
{receiver}.extend([str(unit)])
run_safe_command("rustc", {used})
"""
    assert inspect_source(source.encode(), Path("driver.py")) == [Finding(2, 8, "rustc", dynamic=False)] * count


def test_split_compiler_appends_source_after_optional_flags() -> None:
    source = b"""\
unit = root / "main.rs"
unit.write_text("fn main() {}")
args = []
if enabled:
    args.extend(["--cfg", "debug"])
args.extend([str(unit)])
run_safe_command("rustc", args)
"""
    assert inspect_source(source, Path("driver.py")) == [Finding(2, 7, "rustc", dynamic=False)]
