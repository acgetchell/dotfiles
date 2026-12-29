"""Find embedded Rust reaching compilation in scoped Rust and Python sources."""

import argparse
import ast
import re
import sys
from dataclasses import dataclass, field
from functools import cache
from itertools import pairwise
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, override

if TYPE_CHECKING:
    from collections.abc import Iterator

CARGO_ACTIONS = {"build", "check", "clippy", "test", "bench", "run", "rustc", "doc"}
LAUNCHERS = {"run", "call", "check_call", "check_output", "Popen", "create_subprocess_exec"}
SPLIT_LAUNCHERS = {"run_safe_command", "run_command", "run_command_bytes"}
# Only a separate option operand consumes the following argument (rustc -v --help).
RUSTC_VALUE_OPTIONS = {
    "-A",
    "-C",
    "-D",
    "-F",
    "-L",
    "-W",
    "-Z",
    "-l",
    "-o",
    "--allow",
    "--cap-lints",
    "--cfg",
    "--check-cfg",
    "--codegen",
    "--color",
    "--crate-name",
    "--crate-type",
    "--deny",
    "--diagnostic-width",
    "--edition",
    "--emit",
    "--error-format",
    "--explain",
    "--extern",
    "--forbid",
    "--force-warn",
    "--json",
    "--out-dir",
    "--print",
    "--remap-path-prefix",
    "--remap-path-scope",
    "--sysroot",
    "--target",
    "--warn",
}


@dataclass(frozen=True, order=True)
class Finding:
    """A source and consumer to verify, without revealing the program text."""

    source: int
    execution: int
    sink: str
    dynamic: bool

    def diagnostic(self, path: Path) -> str:
        """Report both sites, risk and remediation."""
        risk = "data can become Rust syntax" if self.dynamic else "fixed source escapes ordinary Rust file checks"
        return f"{path}:{self.source} -> {path}:{self.execution} ({self.sink}): {risk}. Reuse a named .rs fixture and pass values as arguments or data."


@dataclass(frozen=True)
class Source:
    """Origin of a fixed or interpolated program fragment."""

    line: int
    dynamic: bool
    alternatives: frozenset[tuple[int, bool]] = frozenset()

    def with_alternative(self, other: Source) -> Source:
        """Retain both file origins without nesting the conditional history."""
        if self == other:
            return self
        return Source(self.line, self.dynamic, self.alternatives | other.alternatives | {(other.line, other.dynamic)})


def _executable(args: list[str]) -> str:
    """Use the same tool identity for file and stdin consumers on either platform."""
    return args[0].replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe") if args else ""


def _rust_module(path: str) -> bool:
    """Recognize a module name in a literal or a rendered Python path expression."""
    return re.search(r"\.rs(?:['\x22]\)?)?$", path) is not None


def _rustc_input(args: list[str]) -> str | None:
    """Find the positional source or stdin without treating output paths as source."""
    operands = iter(args[1:])
    for arg in operands:
        if arg == "--":
            return next(operands, None)
        if arg in RUSTC_VALUE_OPTIONS:
            next(operands, None)
        elif arg == "-" or not arg.startswith(("-", "+")):
            return arg
    return None


MAX_ALTERNATIVES = 64
MAX_ARGUMENTS = 4096
type Decisions = frozenset[tuple[object, bool]]
type Variant = tuple[tuple[str, ...], Decisions]


@dataclass(frozen=True)
class Arguments:
    """Values captured by a Rust argument array or a saved command builder."""

    variants: frozenset[Variant]
    builder: bool = False
    incomplete: bool = False

    @classmethod
    def fixed(cls, *words: str, builder: bool = False) -> Arguments:
        """A literal argument list is independent of any earlier branch choices."""
        return cls(frozenset({(words, frozenset())}), builder)

    def _may_compile(self) -> bool:
        """Arrays can feed any builder. Check executable names before discarding variants."""
        return not self.builder or any(_executable(list(words)) in {"cargo", "rustc"} for words, _ in self.variants)

    def extend(self, tail: Arguments) -> Arguments:
        """Defer a budget or index diagnostic until an actual compiler launch."""
        variants: set[Variant] = set()
        for prefix, left in self.variants:
            for suffix, right in tail.variants:
                if any((key, not side) in right for key, side in left):
                    continue
                variants.add((prefix + suffix, left | right))
                if len(variants) > MAX_ALTERNATIVES:
                    return Arguments(self.variants, builder=True, incomplete=self.incomplete or self._may_compile())
        incomplete = self.incomplete or (tail.incomplete and self._may_compile())
        return Arguments(frozenset(variants), builder=True, incomplete=incomplete)

    def union(self, other: Arguments, branch: object) -> Arguments:
        """Keep the state from each arm without constructing impossible mixed arrays."""
        if self == other:
            return self
        if len(self.variants) + len(other.variants) > MAX_ALTERNATIVES:
            incomplete = self.incomplete or other.incomplete or self._may_compile() or other._may_compile()
            return Arguments(self.variants, self.builder, incomplete)
        variants = frozenset((words, decisions | {(branch, side)}) for side, arm in ((True, self), (False, other)) for words, decisions in arm.variants)
        return Arguments(variants, self.builder, self.incomplete or other.incomplete)


type ProcessState = Arguments | str


def _file_key(path: str) -> str:
    """Normalize redundant separators and dot components only after option parsing."""
    return str(PurePosixPath(path)) if "/" in path else path


@dataclass
class Review:
    """Associate generated modules with subsequent compiler or workspace calls."""

    writes: dict[str, Source] = field(default_factory=dict)
    pending_cargo: set[str] = field(default_factory=set)
    streams: dict[str, ProcessState] = field(default_factory=dict, compare=False)
    findings: set[Finding] = field(default_factory=set, compare=False)

    def fork(self) -> Review:
        """Start another path with the file contents visible at the branch point."""
        return Review(self.writes.copy(), self.pending_cargo.copy(), self.streams.copy())

    def merge(self, branch: Review) -> None:
        """Keep every origin that can still reach a compiler after either path."""
        self.findings.update(branch.findings)
        self.pending_cargo.update(branch.pending_cargo)
        for path, source in branch.writes.items():
            self.writes[path] = self.writes.get(path, source).with_alternative(source)

    def report(self, source: Source, line: int, sink: str) -> None:
        """Retain one finding per distinct source and consumer."""
        self.findings.add(Finding(source.line, line, sink, source.dynamic))
        self.findings.update(Finding(origin, line, sink, dynamic) for origin, dynamic in source.alternatives)

    def write(self, path: str, source: Source | None) -> None:
        """A named fixture copy supersedes any earlier generated content at the same path."""
        path = _file_key(path)
        if source is None:
            self.writes.pop(path, None)
            self.pending_cargo.discard(path)
        else:
            self.writes[path] = source
            # Any file can feed a later read. Only a module implies input to a workspace build.
            if _rust_module(path):
                self.pending_cargo.add(path)

    def consume(self, args: list[str], line: int, stdin: Source | None = None) -> bool:
        """Match file consumers and tell the Rust driver whether to follow a stdin pipe."""
        executable = _executable(args)
        if executable == "rustc":
            source = _rustc_input(args)
            if source == "-":
                if stdin:
                    self.report(stdin, line, "rustc stdin")
                return True
            if source is not None and (written := self.writes.get(_file_key(source))) is not None:
                self.report(written, line, executable)
        if executable == "include!":
            for name in args[1:]:
                if (written := self.writes.get(_file_key(name))) is not None:
                    self.report(written, line, executable)
        if executable == "cargo" and (action := next((item for item in args[1:] if item in CARGO_ACTIONS), None)) is not None:
            for path in self.pending_cargo:
                self.report(self.writes[path], line, f"cargo {action}")
            self.pending_cargo.clear()
        return False


def _name(expr: ast.expr) -> str:
    if isinstance(expr, ast.Name):
        return expr.id
    return expr.attr if isinstance(expr, ast.Attribute) else ""


def _argument(call: ast.Call, position: int, keyword: str) -> ast.expr | None:
    if len(call.args) > position:
        return call.args[position]
    return next((item.value for item in call.keywords if item.arg == keyword), None)


def _literal_path(node: ast.expr) -> str | None:
    """Join only literal components. An unresolved variable is distinct from its spelling."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left, right = _literal_path(node.left), _literal_path(node.right)
        if left is not None and right is not None:
            return str(PurePosixPath(left, right))
    return None


def _argument_text(node: ast.expr, *, executable: bool = False) -> str:
    """Compare already bound paths without looking up names again at launch."""
    if executable and isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and isinstance(node.right, ast.Constant):
        node = node.right
    if (path := _literal_path(node)) is not None:
        return path
    if isinstance(node, ast.JoinedStr) and node.values and isinstance(node.values[0], ast.Constant) and str(node.values[0].value).startswith("-"):
        return str(node.values[0].value) + "{}"
    return ast.unparse(node)


def _local_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Walk control flow within one lexical scope without entering classes or nested functions."""
    for child in ast.iter_child_nodes(node):
        yield child
        if not isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda):
            yield from _local_nodes(child)


def _wrappers(tree: ast.AST, inherited: dict[str, tuple[int, str]]) -> dict[str, tuple[int, str]]:
    """Predeclare local forwarding positions so forward references stay visible."""
    wrappers = inherited.copy()
    for node in _local_nodes(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                wrappers.pop(alias.asname or alias.name, None)
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        wrappers.pop(node.name, None)
        params = [arg.arg for arg in (*node.args.posonlyargs, *node.args.args)]
        for call in _local_nodes(node):
            if isinstance(call, ast.Call) and _name(call.func) in LAUNCHERS:
                first = _argument(call, 0, "args")
                if isinstance(first, ast.Name) and first.id in params:
                    wrappers[node.name] = (params.index(first.id), first.id)
    return wrappers


def _selected_items(elements: list[ast.expr], decisions: dict[ast.expr, bool]) -> list[ast.expr]:
    """Unpack sequence tails after selecting their correlated alternatives."""
    items: list[ast.expr] = []
    for element in elements:
        if isinstance(element, ast.Starred) and isinstance(sequence := _selected(element.value, decisions), ast.List | ast.Tuple):
            items.extend(sequence.elts)
        else:
            items.append(_selected(element, decisions))
        if len(items) > MAX_ARGUMENTS:
            msg = "Too many combined compiler arguments"
            raise ValueError(msg)
    return items


def _selected(node: ast.expr, decisions: dict[ast.expr, bool]) -> ast.expr:
    """Apply the same branch decision throughout a command or a constructed path."""
    if isinstance(node, ast.IfExp):
        condition = bool(node.test.value) if isinstance(node.test, ast.Constant) else decisions[node.test]
        return _selected(node.body if condition else node.orelse, decisions)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div | ast.Add):
        left, right = _selected(node.left, decisions), _selected(node.right, decisions)
        if isinstance(node.op, ast.Add) and isinstance(left, ast.List | ast.Tuple) and isinstance(right, type(left)):
            if len(left.elts) + len(right.elts) > MAX_ARGUMENTS:
                msg = "Too many combined compiler arguments"
                raise ValueError(msg)
            return ast.copy_location(type(left)(elts=left.elts + right.elts, ctx=ast.Load()), node)
        return ast.copy_location(ast.BinOp(left=left, op=node.op, right=right), node)
    if isinstance(node, ast.List | ast.Tuple):
        return ast.copy_location(type(node)(elts=_selected_items(node.elts, decisions), ctx=node.ctx), node)
    return node


def _choices(value: ast.expr) -> Iterator[ast.expr]:
    """Split only reachable, undecided tests and bound the total number of paths."""
    pending: list[dict[ast.expr, bool]] = [{}]
    remaining = MAX_ALTERNATIVES
    while pending:
        decisions = pending.pop()
        try:
            selected = _selected(value, decisions)
        except KeyError as missing:
            (test,) = missing.args
            remaining -= 1
            if not remaining:
                msg = "Too many conditional compiler inputs"
                raise ValueError(msg) from missing
            pending.extend((decisions | {test: False}, decisions | {test: True}))
        else:
            yield selected


def _commands(value: ast.expr, executable: ast.expr | None = None) -> Iterator[list[str]]:
    """Keep correlated arguments together while allowing independent choices."""
    pair = ast.Tuple(elts=[executable, value], ctx=ast.Load()) if executable is not None else value
    for selected in _choices(pair):
        prefix: list[str] = []
        command = selected
        if executable is not None and isinstance(selected, ast.Tuple):
            program, command = selected.elts
            prefix = [_argument_text(program, executable=True)]
        if isinstance(command, ast.List | ast.Tuple):
            yield prefix + [_argument_text(item, executable=not prefix and index == 0) for index, item in enumerate(command.elts)]


class PythonDriver(ast.NodeVisitor):
    """Recognize local argument lists, compiler stdin, .rs writes and byte patches."""

    def __init__(self, tree: ast.Module, review: Review) -> None:
        """Collect local wrappers before following their callers."""
        self.review = review
        self.wrappers = _wrappers(tree, {})
        self.helpers: dict[str, ast.FunctionDef] = {}
        self.uncalled: dict[ast.FunctionDef, set[Finding]] = {}
        self.values: dict[str, ast.expr] = {}
        self.class_parent: tuple[dict[str, ast.expr], dict[str, tuple[int, str]]] | None = None
        self.origins: dict[ast.Call, Source | None] = {}

    def resolve(self, node: ast.expr) -> ast.expr:
        """Unwrap local bindings and common text/path conversions."""
        while isinstance(node, ast.Call):
            if node.args and _name(node.func) in {"Path", "str", "fspath", "dedent", "which"}:
                if _name(node.func) == "Path" and len(node.args) > 1:
                    # Compare Path(root, name) with root / name without touching disk.
                    path = self.resolve(node.args[0])
                    for part in node.args[1:]:
                        path = ast.copy_location(ast.BinOp(left=path, op=ast.Div(), right=self.resolve(part)), node)
                    return path
                node = node.args[0]
            elif isinstance(node.func, ast.Attribute) and node.func.attr == "encode":
                node = node.func.value
            else:
                break
        if isinstance(node, ast.IfExp):
            return ast.copy_location(ast.IfExp(test=node.test, body=self.resolve(node.body), orelse=self.resolve(node.orelse)), node)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div | ast.Add):
            return ast.copy_location(ast.BinOp(left=self.resolve(node.left), op=node.op, right=self.resolve(node.right)), node)
        return self.values.get(node.id, node) if isinstance(node, ast.Name) else node

    def _binding(self, node: ast.expr) -> ast.expr:
        """Capture elements when a sequence is built. An alias already has its original elements."""
        if isinstance(node, ast.IfExp):
            return ast.copy_location(ast.IfExp(test=node.test, body=self._binding(node.body), orelse=self._binding(node.orelse)), node)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return ast.copy_location(ast.BinOp(left=self._binding(node.left), op=node.op, right=self._binding(node.right)), node)
        if isinstance(node, ast.List | ast.Tuple):
            items = [self.resolve(item) for item in node.elts]
            return ast.copy_location(type(node)(elts=items, ctx=node.ctx), node)
        return self.resolve(node)

    def _fixed(self, node: ast.expr) -> bool:
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub | ast.UAdd):
            return isinstance(node.operand, ast.Constant) and isinstance(node.operand.value, int)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self._fixed(node.left) and self._fixed(node.right)
        return isinstance(node, ast.Constant)

    def source(self, raw: ast.expr) -> Source | None:
        """Keep dynamic origins through literal edits, including chains of replacements."""
        source = None
        for node in _choices(self.resolve(raw)):
            if (origin := self._origin(node)) is not None:
                source = origin if source is None else source.with_alternative(origin)
        return source

    def _origin(self, node: ast.expr) -> Source | None:
        if isinstance(node, ast.Call) and node in self.origins:
            return self.origins[node]
        if isinstance(node, ast.Constant) and not isinstance(node.value, str | bytes):
            return None
        return Source(node.lineno, not self._fixed(node))

    @override
    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        """Bind imported process helpers without importing driver dependencies."""
        for alias in node.names:
            local = alias.asname or alias.name
            self.values.pop(local, None)
            if alias.name in SPLIT_LAUNCHERS:
                self.values[local] = ast.copy_location(ast.Name(id=alias.name, ctx=ast.Load()), alias)

    @override
    def visit_Assign(self, node: ast.Assign) -> None:
        """Track simple variables after inspecting their input expressions."""
        self.generic_visit(node)
        value = self._binding(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name):
                self.helpers.pop(target.id, None)
                self.values[target.id] = value

    @override
    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        """Track annotated variables."""
        self.generic_visit(node)
        if isinstance(node.target, ast.Name) and node.value:
            self.helpers.pop(node.target.id, None)
            self.values[node.target.id] = self._binding(node.value)

    @override
    def visit_Module(self, node: ast.Module) -> None:
        """Keep standalone checks for entry points without a visible direct call."""
        self.generic_visit(node)
        for findings in self.uncalled.values():
            self.review.findings.update(findings)

    @override
    def visit_If(self, node: ast.If) -> None:
        """A fixture overwrite only supersedes the prior file on the path that executes it."""
        self.visit(node.test)
        if isinstance(node.test, ast.Constant):
            for statement in node.body if bool(node.test.value) else node.orelse:
                self.visit(statement)
            return
        outer, values = self.review, self.values
        self.review, self.values = outer.fork(), values.copy()
        for statement in node.body:
            self.visit(statement)
        branch, assigned = self.review, self.values
        self.review, self.values = outer, values
        for statement in node.orelse:
            self.visit(statement)
        self.review.merge(branch)
        # Names alias the same list after the join only if both arms agree.
        merged: dict[tuple[ast.expr, ast.expr], ast.expr] = {}
        for name, value in assigned.items():
            other = self.values.setdefault(name, value)
            if other is not value:
                pair = value, other
                if pair not in merged:
                    merged[pair] = ast.copy_location(ast.IfExp(test=node.test, body=value, orelse=other), node)
                self.values[name] = merged[pair]

    @override
    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        """Class bodies execute writes, but their local names do not enclose methods."""
        outer, helpers, wrappers, parent = self.values, self.helpers, self.wrappers, self.class_parent
        self.class_parent = parent or (outer, wrappers)
        values, inherited = self.class_parent
        self.values, self.helpers, self.wrappers = values.copy(), helpers.copy(), inherited.copy()
        self.generic_visit(node)
        self.values, self.helpers, self.wrappers, self.class_parent = outer, helpers, wrappers, parent

    @override
    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        """Inspect the function without executing its writes or builds in the caller."""
        self.visit(node.args)
        for decorator in node.decorator_list:
            self.visit(decorator)
        caller = self.review
        self.review = caller.fork()
        self._body(node)
        findings = self.review.findings
        self.review = caller
        self.helpers.pop(node.name, None)
        if isinstance(node, ast.FunctionDef) and not node.decorator_list and not (node.args.posonlyargs or node.args.args or node.args.kwonlyargs):
            self.helpers[node.name] = node
            self.uncalled[node] = findings
        else:
            caller.findings.update(findings)

    def _body(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        """Keep local names private and limit direct helper expansion to the defining scope."""
        outer, helpers, wrappers, parent = self.values, self.helpers, self.wrappers, self.class_parent
        values, inherited = parent or (outer, wrappers)
        self.values, self.helpers, self.class_parent = values.copy(), {}, None
        self.wrappers = _wrappers(node, inherited)
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            self.values.pop(arg.arg, None)
            self.wrappers.pop(arg.arg, None)
        for statement in node.body:
            self.visit(statement)
        self.values, self.helpers, self.wrappers, self.class_parent = outer, helpers, wrappers, parent

    @override
    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        """Use the same scope rules for async drivers."""
        self.visit_FunctionDef(node)

    def _read(self, value: ast.expr) -> Source | None:
        """A saved read observes only writes that can precede this call."""
        origin = None
        for path in _choices(self.resolve(value)):
            if (written := self.review.writes.get(_file_key(_argument_text(path)))) is not None:
                origin = written if origin is None else origin.with_alternative(written)
        return origin

    def _write(self, value: ast.expr, data: ast.expr | None) -> None:
        """A write to one of several destinations cannot replace all of them."""
        if data is None:
            return
        paths = {_file_key(_argument_text(path)) for path in _choices(self.resolve(value))}
        prior = self.review.fork() if len(paths) > 1 else None
        source = self.source(data)
        for target in paths:
            self.review.write(target, source)
        if prior is not None:
            self.review.merge(prior)

    def _extend(self, receiver: ast.expr, tail: ast.expr) -> None:
        """Copy on mutation so conditional arms keep distinct saved argument lists."""
        current, suffix = self.resolve(receiver), self._binding(tail)
        if not isinstance(current, ast.List | ast.IfExp | ast.BinOp) or not isinstance(suffix, ast.List | ast.Tuple | ast.IfExp | ast.BinOp):
            return
        # Model extend as adding [*suffix]. Concatenations capture a copy,
        # so only conditional expressions can still contain a live alias.
        unpack = ast.copy_location(ast.Starred(value=suffix, ctx=ast.Load()), suffix)
        tail_list = ast.copy_location(ast.List(elts=[unpack], ctx=ast.Load()), suffix)

        @cache
        def updated(value: ast.expr, target: ast.expr) -> ast.expr:
            if isinstance(value, ast.IfExp):
                shared = isinstance(target, ast.IfExp) and target.test is value.test
                left = updated(value.body, target.body if shared else target)
                right = updated(value.orelse, target.orelse if shared else target)
                if left is value.body and right is value.orelse:
                    return value
                return ast.copy_location(ast.IfExp(test=value.test, body=left, orelse=right), value)
            if isinstance(target, ast.IfExp):
                left, right = updated(value, target.body), updated(value, target.orelse)
                if left is right:
                    return left
                return ast.copy_location(ast.IfExp(test=target.test, body=left, orelse=right), target)
            if value is target and isinstance(value, ast.List | ast.BinOp):
                return ast.copy_location(ast.BinOp(left=value, op=ast.Add(), right=tail_list), value)
            return value

        for key, value in self.values.items():
            self.values[key] = updated(value, current)

    def _launch(self, node: ast.Call, name: str) -> None:
        """Keep the separately passed program outside the stored argument list."""
        executable = None
        if isinstance(node.func, ast.Name) and name in self.wrappers:
            argv = _argument(node, *self.wrappers[name])
        elif _name(self.resolve(node.func)) in SPLIT_LAUNCHERS and (program := _argument(node, 0, "executable")) is not None:
            executable = self.resolve(program)
            argv = _argument(node, 1, "args") or _argument(node, 1, "argv")
        elif name == "create_subprocess_exec":
            argv = ast.List(elts=node.args, ctx=ast.Load())
        elif name in LAUNCHERS:
            argv = _argument(node, 0, "args")
        else:
            return
        if argv is not None:
            stdin = next((self.source(item.value) for item in node.keywords if item.arg == "input"), None)
            for args in _commands(self._binding(argv), executable):
                self.review.consume(args, node.lineno, stdin)

    @override
    def visit_Call(self, node: ast.Call) -> None:
        """Pair file writes and forwarded argument lists with their consumers."""
        self.generic_visit(node)
        name = _name(node.func)
        if isinstance(node.func, ast.Name) and not node.args and not node.keywords and name in self.helpers:
            helper = self.helpers[name]
            self.uncalled.pop(helper, None)
            self._body(helper)
            return
        if name in {"read_text", "read_bytes"} and isinstance(node.func, ast.Attribute):
            self.origins[node] = self._read(node.func.value)
            return
        if name == "replace" and isinstance(node.func, ast.Attribute) and len(node.args) >= 2:
            # Search text, replacement and count all affect the compiled source.
            inputs = [self.resolve(arg) for arg in node.args]
            inputs.extend(self.resolve(kw.value) for kw in node.keywords)
            dynamic = next((arg for arg in inputs if not self._fixed(arg)), None)
            self.origins[node] = Source(dynamic.lineno, dynamic=True) if dynamic else self.source(node.func.value) or Source(inputs[1].lineno, dynamic=False)
            return
        if name in {"write_text", "write_bytes"} and isinstance(node.func, ast.Attribute):
            self._write(node.func.value, _argument(node, 0, "data"))
            return
        if name == "extend" and isinstance(node.func, ast.Attribute) and len(node.args) == 1:
            self._extend(node.func.value, node.args[0])
            return
        self._launch(node, name)


# Match one character or escape between apostrophes, leaving lifetimes alone.
TOKEN = re.compile(
    r"//[^\n]*|/\*|b?'(?:\\(?:x[\da-fA-F]{2}|u\{[\da-fA-F_]+\}|.)|[^'\\\n])'|"
    r'(?:br|r)(?P<hashes>#*)".*?"(?P=hashes)|b?"(?:\\.|[^"\\])*"|::|\w+|\S',
    re.DOTALL,
)
BLOCK = re.compile(r"/\*|\*/")


def _rust_tokens(text: str) -> Iterator[tuple[int, str]]:
    """Keep line positions while skipping line comments and nested block comments."""
    position = 0
    line = 1
    while match := TOKEN.search(text, position):
        word = match.group()
        line += text.count("\n", position, match.start())
        token_line = line
        line += word.count("\n")
        position = match.end()
        if word.startswith("//"):
            continue
        if word == "/*":
            comment_start = position
            depth = 1
            while depth and (delimiter := BLOCK.search(text, position)):
                depth += 1 if delimiter.group() == "/*" else -1
                position = delimiter.end()
            line += text.count("\n", comment_start, position)
            if depth:
                msg = "unterminated Rust comment"
                raise ValueError(msg)
            continue
        yield token_line, word


def _statements(text: str) -> Iterator[tuple[int, list[str]]]:
    """Keep ordinary blocks distinct from separate function bodies."""
    start = 0
    tokens: list[str] = []
    for token_line, word in _rust_tokens(text):
        if word in {";", "{", "}"}:
            function = word == "{" and "fn" in tokens and "(" in tokens
            if function:
                tokens.append("{")
            if tokens:
                yield start, tokens
            if word != ";" and not function:
                yield token_line, [word]
            tokens = []
        else:
            if not tokens:
                start = token_line
            tokens.append(word)
    if tokens:
        yield start, tokens


RUST_ESCAPE = re.compile(r"\\(x[\da-fA-F]{2}|u\{[\da-fA-F_]+\}|\r?\n[ \t\r\n]*|.)")


def _unescape(match: re.Match[str]) -> str:
    """Decode one Rust escape without interpreting its replacement a second time."""
    escape = match[1]
    if escape.startswith("u{"):
        digits = escape[2:-1].replace("_", "")
        if len(digits) > 6:
            msg = "overlong Rust Unicode escape"
            raise ValueError(msg)
        return chr(int(digits, 16))
    if escape.startswith("x") and len(escape) == 3:
        return chr(int(escape[1:], 16))
    if "\n" in escape:
        return ""
    return {"n": "\n", "r": "\r", "t": "\t", "0": "\0", "\\": "\\", '"': '"', "'": "'"}.get(escape, match[0])


def _value(token: str) -> str:
    prefix, quote, rest = token.partition('"')
    if not quote:
        return token
    value = rest.rsplit('"', 1)[0]
    return RUST_ESCAPE.sub(_unescape, value) if prefix in {"", "b"} else value


def _joined_path(tokens: list[str], index: int, paths: dict[str, str]) -> tuple[str, int]:
    """Resolve literal aliases in a path constructor and its consecutive single-component joins."""
    constructor = tokens[index : index + 4] in (["PathBuf", "::", "from", "("], ["Path", "::", "new", "("])
    if constructor and tokens[index + 5 : index + 6] == [")"]:
        token = tokens[index + 4]
        index += 6
    else:
        token = tokens[index]
        index += 1
    parts = [paths.get(token, _value(token))]
    while tokens[index : index + 3] == [".", "join", "("] and tokens[index + 4 : index + 5] == [")"]:
        part = tokens[index + 3]
        parts.append(paths.get(part, _value(part)))
        index += 5
    return "/".join(parts), index


def _rust_arguments(tokens: list[str], paths: dict[str, str]) -> Iterator[str]:
    """Use the same key for an inline path join and a binding to that expression."""
    index = 0
    while index < len(tokens):
        token = tokens[index]
        path, end = _joined_path(tokens, index, paths)
        if end > index + 1 or '"' in token or token in paths:
            yield path
        index = end


def _bind_path(name: str, tokens: list[str], paths: dict[str, str]) -> None:
    """Record the path at assignment so later shadowing cannot change an earlier join."""
    start = 1 if tokens[:1] == ["&"] else 0
    if tokens[start : start + 4] == ["std", "::", "path", "::"]:
        start += 4
    if start < len(tokens):
        path, end = _joined_path(tokens, start, paths)
        if end == len(tokens) and (end > start + 1 or '"' in tokens[start] or tokens[start] in paths):
            paths[name] = path
            return
    paths[name] = name


def _assignment(tokens: list[str]) -> tuple[str | None, list[str]]:
    """Separate a simple declaration or reassignment from its value."""
    if tokens[0] in {"let", "const", "static"} and len(tokens) >= 4 and "=" in tokens[:-1]:
        return tokens[2] if tokens[1] == "mut" else tokens[1], tokens[tokens.index("=") + 1 :]
    if len(tokens) >= 3 and tokens[0].isidentifier() and tokens[1] == "=" and tokens[2] not in {"=", ">"}:
        return tokens[0], tokens[2:]
    return None, tokens


def _closing_paren(tokens: list[str], start: int) -> int | None:
    """Bound a call argument list without consuming chained method arguments."""
    depth = 0
    for index in range(start, len(tokens)):
        if tokens[index] == "(":
            depth += 1
        elif tokens[index] == ")":
            depth -= 1
            if not depth:
                return index
    return None


def _array_elements(tokens: list[str]) -> Iterator[list[str]]:
    """Split a literal argv array without splitting expressions inside an element."""
    start = 1
    depth = 0
    for index, symbol in enumerate(tokens[1:-1], 1):
        if symbol in {"(", "["}:
            depth += 1
        elif symbol in {")", "]"}:
            depth -= 1
        elif symbol == "," and not depth:
            yield tokens[start:index]
            start = index + 1
    if start < len(tokens) - 1:
        yield tokens[start:-1]


def _argument_array(tokens: list[str], paths: dict[str, str], streams: dict[str, ProcessState]) -> Arguments | None:
    """Snapshot inline arrays and their aliases independently of path and builder bindings."""
    if tokens[:1] == ["&"]:
        tokens = tokens[1:]
    if tokens[:1] == ["["] and tokens[-1] == "]":
        return Arguments.fixed(*(_rust_path(element, paths) or "" for element in _array_elements(tokens)))
    saved = streams.get(tokens[0]) if len(tokens) == 1 else None
    return saved if isinstance(saved, Arguments) and not saved.builder else None


def _command_launch(tokens: list[str], index: int, paths: dict[str, str], args: Arguments, streams: dict[str, ProcessState]) -> tuple[Arguments, str | None]:
    """Collect arguments until a method on this builder actually launches the process."""
    while tokens[index : index + 1] in (["::"], ["."]) and tokens[index + 2 : index + 3] == ["("]:
        end = _closing_paren(tokens, index + 2)
        if end is None:
            return args, None
        method = tokens[index + 1]
        if method in {"status", "output", "spawn", "exec"}:
            return args, method
        argument = tokens[index + 3 : end]
        if argument[-1:] == [","]:
            argument.pop()
        if method == "args":
            array = _argument_array(argument, paths, streams)
            args = args.extend(array or Arguments.fixed(*_rust_arguments(argument, paths)))
        elif method in {"new", "arg"}:
            # One unknown expression still occupies one argument position.
            args = args.extend(Arguments.fixed(_rust_path(argument, paths) or ""))
        index = end + 1
    return args, None


def _consume_builder(command: Arguments, review: Review, line: int) -> bool:
    """Inspect each reachable launch, deferring uncertainty for noncompiler commands."""
    if command.incomplete:
        msg = "Unresolved compiler argument array assignment or excess alternatives"
        raise ValueError(msg)
    stdin = False
    for variant in sorted({words for words, _ in command.variants}):
        args = list(variant)
        stdin = review.consume(args, line) or stdin
    return stdin


def _rust_command(tokens: list[str], state: _RustState, line: int) -> ProcessState | None:
    """Retain the builder until launch, then follow a spawned compiler reading stdin."""
    paths, review = state.paths, state.review
    if "include" in tokens and "!" in tokens:
        review.consume(["include!", *(_value(item) for item in tokens if '"' in item)], line)
    streams = review.streams
    stream = streams.get(tokens[0])
    if isinstance(stream, Arguments) and stream.builder:
        args, index = stream, 1
    elif "Command" in tokens:
        index = tokens.index("Command") + 1
        if tokens[index : index + 3] != ["::", "new", "("]:
            return None
        args = Arguments.fixed(builder=True)
    else:
        return _argument_array(tokens, paths, streams)
    args, launch = _command_launch(tokens, index, paths, args, streams)
    if isinstance(stream, Arguments) and stream.builder:
        state.update_builder(stream, args)
    if launch is None:
        return args
    return "child" if _consume_builder(args, review, line) and launch == "spawn" else None


type Statements = Iterator[tuple[int, list[str]]]


def _driver_statements(statements: Statements) -> Statements:
    """Track only bindings that can feed a file, argument, or process operation."""
    operations = {"write", "write_all", "include", "Command", "arg", "args", "status", "output", "spawn", "exec", "stdin"}
    dependencies: dict[str, set[str]] = {}
    needed: set[str] = set()
    saved: list[tuple[int, list[str], str | None]] = []
    for line, tokens in statements:
        name, expression = _assignment(tokens)
        inputs = {word for word in expression if word.isidentifier()}
        if name is not None:
            dependencies.setdefault(name, set()).update(inputs)
        if tokens[1:2] == ["["] and "=" in tokens:
            dependencies.setdefault(tokens[0], set()).update(inputs)
        if operations & inputs:
            needed.update(inputs)
            name = None  # Keep the operation even if its return value is unused.
        saved.append((line, tokens, name))
    pending = list(needed)
    while pending:
        for dependency in dependencies.get(pending.pop(), ()):
            if dependency not in needed:
                needed.add(dependency)
                pending.append(dependency)
    for line, tokens, name in saved:
        if name is None or name in needed:
            yield line, tokens


type Shadow = tuple[str | None, Source | None, ProcessState | None]


@dataclass
class _RustState:
    """Keep paths, saved source and file contents together until they agree."""

    review: Review
    paths: dict[str, str]
    bindings: dict[str, Source | None]
    blocks: list[dict[str, Shadow]] = field(default_factory=list)

    def fork(self) -> _RustState:
        """Share diagnostics only. A write in one arm cannot change another."""
        branch = self.review.fork()
        branch.findings = self.review.findings
        return _RustState(branch, self.paths.copy(), self.bindings.copy(), [block.copy() for block in self.blocks])

    def join(self, other: _RustState) -> bool:
        """Only argument variants carry their own branch decisions."""
        if self != other or self.review.streams.keys() != other.review.streams.keys():
            return False
        decision = object()
        merged = self.review.streams.copy()
        for name, right in other.review.streams.items():
            left = merged[name]
            if isinstance(left, Arguments) and isinstance(right, Arguments) and left.builder == right.builder:
                merged[name] = left.union(right, decision)
            elif left != right:
                return False
        self.review.streams = merged
        return True

    def update_builder(self, previous: Arguments, updated: Arguments) -> None:
        """Rust builder methods mutate their receiver before returning a mutable reference."""
        for name, stream in self.review.streams.items():
            if stream is previous:
                self.review.streams[name] = updated
        for block in self.blocks:
            for name, (path, source, stream) in block.items():
                if stream is previous:
                    block[name] = path, source, updated

    def declare(self, name: str, keyword: str) -> None:
        """Save an outer binding once, even when a block shadows the name twice."""
        if self.blocks and keyword in {"let", "const", "static"}:
            self.blocks[-1].setdefault(name, (self.paths.get(name), self.bindings.get(name), self.review.streams.get(name)))

    def restore(self) -> None:
        """Restore only declarations, leaving assignments to outer variables visible."""
        for name, (path, source, stream) in self.blocks.pop().items():
            if path is None:
                self.paths.pop(name, None)
                self.bindings.pop(name, None)
            else:
                self.paths[name] = path
                self.bindings[name] = source
            if stream is not None:
                self.review.streams[name] = stream
            else:
                self.review.streams.pop(name, None)


def _join_states(states: list[_RustState], others: list[_RustState]) -> None:
    for branch in others:
        if not any(state.join(branch) for state in states):
            if len(states) >= MAX_ALTERNATIVES:
                msg = "Unresolved compiler argument or source across too many Rust branches"
                raise ValueError(msg)
            states.append(branch)


def _local_statements(statements: Statements, path: Path, states: list[_RustState]) -> Statements:
    """Analyze functions separately so arguments and writes cannot escape into a sibling."""
    constants = [states[0].bindings.copy()]
    for line, statement in statements:
        if statement == ["}"]:
            if len(constants) == 1:
                return
            constants.pop()
        elif statement == ["{"]:
            constants.append(constants[-1].copy())
        elif statement[-1] == "{":
            # A path parameter has a local identity distinct from a literal with the same spelling.
            parameters = {name: f"\0{name}" for name, separator in pairwise(statement) if separator == ":" and name.isidentifier()}
            inherited = {name: source for name, source in constants[-1].items() if name not in parameters}
            child = Review(findings=states[0].review.findings)
            _rust_scope(statements, path, _RustState(child, states[0].paths | parameters, inherited))
            continue
        yield line, statement
        if statement[0] in {"const", "static"}:
            name, _ = _assignment(statement)
            if name is not None:
                constants[-1][name] = states[0].bindings[name]


type Fork = tuple[list[_RustState], list[_RustState]]


def _conditional_writes(statements: Statements, states: list[_RustState]) -> Statements:
    """Keep the fallthrough and completed arms separate until an else is ruled out."""
    blocks: list[Fork | None] = []
    pending: Fork | None = None
    alternate: Fork | None = None
    for line, tokens in statements:
        if pending is not None:
            original, finished = pending
            if tokens[0] == "else":
                _join_states(finished, states)
                states[:] = original
                alternate = ([state.fork() for state in states] if tokens[1:2] == ["if"] else [], finished)
            else:
                _join_states(states, original + finished)
            pending = None
        if tokens[0] == "if":
            alternate = ([state.fork() for state in states], [])
        elif tokens == ["{"]:
            blocks.append(alternate)
            alternate = None
            for state in states:
                state.blocks.append({})
        elif tokens == ["}"]:
            pending = blocks.pop()
            for state in states:
                state.restore()
        else:
            yield line, tokens


def _update_array(tokens: list[str], paths: dict[str, str], streams: dict[str, ProcessState]) -> None:
    """Replace one literal slot without changing an earlier array copy."""
    array = streams.get(tokens[0])
    if not isinstance(array, Arguments) or array.builder or tokens[1:2] != ["["] or "=" not in tokens:
        return
    index = int(tokens[2]) if tokens[3:5] == ["]", "="] and tokens[2].isdecimal() else -1
    if index < 0 or any(index >= len(args) for args, _ in array.variants):
        streams[tokens[0]] = Arguments(array.variants, incomplete=True)
        return
    value = _rust_path(tokens[5:], paths) or ""
    variants = frozenset(((*args[:index], value, *args[index + 1 :]), decisions) for args, decisions in array.variants)
    streams[tokens[0]] = Arguments(variants, incomplete=array.incomplete)


def _rust_scope(statements: Statements, path: Path, initial: _RustState) -> None:
    """Keep branch outcomes separate when their sources or destinations differ."""
    states = [initial]
    local = _local_statements(statements, path, states)
    for line, statement in _conditional_writes(local, states):
        for state in states:
            _rust_statement(statement, path, state, line)


def _rust_statement(statement: list[str], path: Path, state: _RustState, line: int) -> None:
    review, paths, bindings = state.review, state.paths, state.bindings
    streams = review.streams
    name, tokens = _assignment(statement)
    if name is not None:
        state.declare(name, statement[0])
    _update_array(statement, paths, streams)
    stream = streams.get(tokens[0])
    stdin = stream == "pipe" or (stream == "child" and tokens[1:3] == [".", "stdin"])
    process = _rust_command(tokens, state, line)
    if name is not None:
        # Command builders have no source origin. Their alternatives live in streams.
        bindings[name] = None if isinstance(process, Arguments) and process.builder else _rust_source(line, tokens, bindings, paths, review.writes)
        _bind_path(name, tokens, paths)
        streams.pop(name, None)
        if process is not None:
            streams[name] = process
        elif stdin and "write_all" not in tokens:
            streams[name] = "pipe"
    if "write" in tokens and "," in tokens:
        split = tokens.index(",")
        target = _rust_path(tokens[tokens.index("write") + 2 : split], paths)
        source = _rust_source(line, tokens[split + 1 :], bindings, paths, review.writes)
        if target is not None:
            review.write(target, source)
            if source is not None and path.name == "build.rs" and _rust_module(target):
                review.report(source, line, "build.rs generation")
    if stdin and "write_all" in tokens:
        source = _rust_source(line, tokens[tokens.index("write_all") + 2 :], bindings, paths, review.writes)
        if source:
            review.report(source, line, "rustc stdin")


def _rust_path(tokens: list[str], paths: dict[str, str]) -> str | None:
    """Use the same file identity for direct writes and subsequent reads, including staging files."""
    arguments = list(_rust_arguments(tokens, paths))
    return arguments[-1] if arguments else None


def _unchanged_tail(tokens: list[str]) -> bool:
    """Allow result handling and byte views up to the end of the write argument."""
    index = 0
    while index < len(tokens):
        match tokens[index : index + 5]:
            case [")" | ",", *_]:
                return True
            case ["?", *_]:
                index += 1
            case [".", "expect", "(", _, ")"]:
                index += 5
            case [".", "as_bytes" | "into_bytes" | "as_ref" | "to_vec" | "unwrap", "(", ")", *_]:
                index += 4
            case _:
                return False
    return True


def _named_copy(tokens: list[str]) -> tuple[str, list[str]] | None:
    """Return the operation and its bounded argument for an unmodified read or include."""
    if "(" not in tokens:
        return None
    start = tokens.index("(")
    operation = "".join(tokens[:start])
    if not re.fullmatch(r"(?:::)?(?:\w+::)*(?:read|read_to_string|include_str!|include_bytes!)", operation):
        return None
    end = _closing_paren(tokens, start)
    if end is None or not _unchanged_tail(tokens[end + 1 :]):
        return None
    return operation.rsplit("::", 1)[-1], tokens[start + 1 : end]


def _rust_source(line: int, tokens: list[str], bindings: dict[str, Source | None], paths: dict[str, str], writes: dict[str, Source]) -> Source | None:
    expr = [part for part in tokens if part != "&"]
    if not expr:
        return None
    if expr[0] in bindings and _unchanged_tail(expr[1:]):
        return bindings[expr[0]]
    if copy := _named_copy(expr):
        operation, argument = copy
        # Include macros resolve before the driver runs. File reads see the last write at this statement.
        if operation in {"include_str!", "include_bytes!"}:
            return None
        path = _rust_path(argument, paths)
        return writes.get(_file_key(path)) if path is not None else None
    return Source(line, '"' not in expr[0] or not _unchanged_tail(expr[1:]))


def inspect_source(content: bytes, path: Path) -> list[Finding]:
    """Return ordered candidates without evaluating or compiling the input."""
    review = Review()
    if path.suffix == ".rs":
        _rust_scope(_driver_statements(_statements(content.decode("utf-8"))), path, _RustState(review, {}, {}))
    elif path.suffix == ".py":
        tree = ast.parse(content, filename=str(path))
        PythonDriver(tree, review).visit(tree)
    else:
        msg = "expected a .py or .rs file"
        raise ValueError(msg)
    return sorted(review.findings)


def main() -> int:
    """Scan only explicit inputs and distinguish incomplete inspection."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", type=Path, nargs="+")
    status = 0
    for path in parser.parse_args().paths:
        try:
            for finding in inspect_source(path.read_bytes(), path):
                print(finding.diagnostic(path))
                status = max(status, 1)
        except (OSError, SyntaxError, ValueError, RecursionError) as error:
            print(f"{path}: incomplete review ({type(error).__name__})", file=sys.stderr)
            status = 2
    return status


if __name__ == "__main__":
    sys.exit(main())
