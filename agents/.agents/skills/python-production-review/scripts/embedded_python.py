"""Trace embedded Python to execution sites in explicitly supplied Python files."""

import argparse
import ast
import copy
import re
import shlex
import sys
from collections import deque
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal, override

PROCESS = {"run", "call", "check_call", "check_output", "Popen", "create_subprocess_exec", "create_subprocess_shell", "system"}
PYTHON = re.compile(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?(?:\.exe)?$", re.IGNORECASE)
SHORT_OPTION = re.compile(r"-[bBdEiIOPqRsSuvx]*([cmVhWX?])")
# From `uv run --help`. Only options with a separate operand consume another argument.
UV_VALUE_OPTIONS = {
    "--allow-insecure-host",
    "--cache-dir",
    "--color",
    "--config-file",
    "--config-setting",
    "--config-settings-package",
    "--default-index",
    "--directory",
    "--env-file",
    "--exclude-newer",
    "--exclude-newer-package",
    "--extra",
    "--extra-index-url",
    "--find-links",
    "--fork-strategy",
    "--group",
    "--index",
    "--index-strategy",
    "--index-url",
    "--keyring-provider",
    "--link-mode",
    "--no-binary-package",
    "--no-build-isolation-package",
    "--no-build-package",
    "--no-editable-package",
    "--no-extra",
    "--no-group",
    "--no-sources-package",
    "--only-group",
    "--package",
    "--prerelease",
    "--prerelease-package",
    "--project",
    "--python",
    "--python-platform",
    "--refresh-package",
    "--reinstall-package",
    "--resolution",
    "--tls-ca-store",
    "--upgrade-group",
    "--upgrade-package",
    "--with",
    "--with-editable",
    "--with-requirements",
    "-C",
    "-P",
    "-f",
    "-i",
    "-p",
    "-w",
}


@dataclass(frozen=True, order=True)
class Finding:
    """A candidate source and its consumer, without disclosing the literal text."""

    source: int
    execution: int
    sink: str
    dynamic: bool

    def diagnostic(self, path: Path) -> str:
        """Give the reviewer both locations and a concrete replacement."""
        risk = "dynamic data can become code" if self.dynamic else "fixed source escapes ordinary module checks"
        return f"{path}:{self.source} -> {path}:{self.execution} ({self.sink}): {risk}. Reuse a named script or module and pass data via argv or JSON."


def _name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else ""


def _literal(node: ast.expr) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _option_prefix(node: ast.expr) -> tuple[str, bool]:
    """Return the known prefix and whether more text follows at runtime."""
    if isinstance(node, ast.JoinedStr):
        parts = node.values
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        parts = [node.left, node.right]
    else:
        value = _literal(node)
        return value or "", value is None
    prefix = ""
    for part in parts:
        text, dynamic = _option_prefix(part)
        prefix += text
        if dynamic:
            return prefix, True
    return prefix, False


def _python(node: ast.expr) -> bool:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        node = node.right
    if isinstance(node, ast.IfExp):
        return _python(node.body) and _python(node.orelse)
    if isinstance(node, ast.Attribute) and node.attr == "executable":
        return True
    stem = (_literal(node) or _name(node)).replace("\\", "/").split("/")[-1]
    return bool(PYTHON.fullmatch(stem)) or stem.endswith(("_python", "interpreter"))


def _after_options(args: list[ast.expr], *, poetry: bool = False) -> list[ast.expr]:
    """Skip global or run options without treating their operands as the command."""
    operands = {"-C", "--directory", "-P", "--project"} if poetry else UV_VALUE_OPTIONS
    options = enumerate(args)
    for index, arg in options:
        option = _literal(arg)
        if option == "--":
            return args[index + 1 :]
        if option in {"-m", "--module", "-s", "--script", "--gui-script"}:
            return []
        if option in operands:
            next(options, None)
        elif option is None or option == "-" or not option.startswith("-"):
            return args[index:]
    return []


def _uv_run_command(args: list[ast.expr]) -> list[ast.expr]:
    """uv runs a .py file or stdin as Python even when the interpreter is implicit."""
    command = _after_options(args)
    if command:
        script = command[0]
        name = _literal(script.right if isinstance(script, ast.BinOp) and isinstance(script.op, ast.Div) else script)
        if name is not None and (name == "-" or name.endswith(".py")):
            return [ast.copy_location(ast.Constant("python"), script), *command]
    return command


def _env_command(args: list[ast.expr]) -> list[ast.expr]:
    """Consume env's options and assignments, leaving the utility and its arguments intact."""
    words = deque(args)
    while words and (option := _literal(words[0]) or "").startswith("-"):
        source = words.popleft()
        if option in {"-", "--"}:
            break
        if option in {"-u", "--unset", "-C", "--chdir", "-P", "-a", "--argv0"} and words:
            words.popleft()
            continue
        if option in {"-S", "--split-string"}:
            if not words:
                return []
            source = words.popleft()
            value = _literal(source)
        elif option.startswith(("-S", "--split-string=")):
            value = option[2:] if option.startswith("-S") else option.partition("=")[2]
        else:
            continue
        if value is None:
            return []
        try:
            parts = shlex.split(value)
        except ValueError:
            return []
        words.extendleft(ast.copy_location(ast.Constant(part), source) for part in reversed(parts))
    while words and "=" in _option_prefix(words[0])[0]:
        words.popleft()
    return list(words)


def _launcher_command(argv: list[ast.expr]) -> list[ast.expr]:
    """Identify the command before examining any arguments passed to it."""
    while argv:
        launcher = (_literal(argv[0]) or "").replace("\\", "/").split("/")[-1].removesuffix(".exe")
        if launcher == "env":
            argv = _env_command(argv[1:])
            continue
        if launcher in {"uv", "poetry"}:
            action = _after_options(argv[1:], poetry=launcher == "poetry")
            if not action or _literal(action[0]) != "run":
                return []
            argv = _uv_run_command(action[1:]) if launcher == "uv" else _after_options(action[1:], poetry=True)
            continue
        break
    return argv


def _fixed(node: ast.expr) -> bool:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _fixed(node.left) and _fixed(node.right)
    if isinstance(node, ast.JoinedStr):
        return all(isinstance(part, ast.Constant) for part in node.values)
    return isinstance(node, ast.Constant)


def _path_join(left: ast.expr, right: ast.expr, site: ast.expr) -> ast.expr:
    """Match literal path components to a single filename without consulting the host."""
    base, name = _literal(left), _literal(right)
    if base is not None and name is not None:
        return ast.copy_location(ast.Constant(str(PurePosixPath(base, name))), site)
    return ast.copy_location(ast.BinOp(left=left, op=ast.Div(), right=right), site)


def _signed_integer(node: ast.expr) -> int | None:
    """Resolve a signed integer literal without evaluating an expression."""
    sign = 1
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub | ast.UAdd):
        sign = -1 if isinstance(node.op, ast.USub) else 1
        node = node.operand
    if not isinstance(node, ast.Constant) or not isinstance(node.value, int):
        return None
    return sign * node.value


def _list_index(node: ast.expr, items: list[ast.expr]) -> int | None:
    """Resolve a position only when counting from its end crosses no unknown unpacking."""
    slot = _signed_integer(node)
    if slot is None or not -len(items) <= slot < len(items):
        return None
    span = items[slot:] if slot < 0 else items[: slot + 1]
    return None if any(isinstance(item, ast.Starred) for item in span) else slot


def _remove_literal(items: list[ast.expr], target: str) -> bool:
    """An unknown earlier value might be the first match."""
    for position, item in enumerate(items):
        if (literal := _literal(item)) is None:
            return False
        if literal == target:
            items.pop(position)
            return True
    return False


def _match_slots(items: list[ast.expr], target: str, offset: int) -> list[int]:
    """Bound possible first matches of a literal before a fixed-position write."""
    slots: list[int] = []
    for position, item in enumerate(items):
        if isinstance(item, ast.Starred) or position + offset >= len(items):
            break
        literal = _literal(item)
        if literal is None or literal == target:
            slots.append(position + offset)
        if literal == target or len(slots) > MAX_ALTERNATIVES:
            if any(isinstance(part, ast.Starred) for part in items[position : position + offset + 1]):
                break
            return slots
    return []


def _edit_list(items: list[ast.expr], operation: str, value: ast.expr, index: ast.expr | None) -> bool:
    """Apply only deterministic position changes. Other mutations invalidate a later launch."""
    if operation == "clear":
        items.clear()
    elif operation == "reverse":
        if any(isinstance(item, ast.Starred) for item in items):
            return False
        items.reverse()
    elif operation == "insert" and index is not None and (position := _signed_integer(index)) is not None:
        if any(isinstance(item, ast.Starred) for item in items):
            return False
        items.insert(max(-len(items), min(len(items), position)), value)
    elif operation == "remove" and (target := _literal(value)) is not None:
        return _remove_literal(items, target)
    elif index is not None and (slot := _list_index(index, items)) is not None:
        if operation == "pop":
            items.pop(slot)
        else:
            items[slot] = value
    else:
        return False
    return True


def _starts_with_sequence(node: ast.expr) -> bool:
    """The left operand identifies an argv sequence even when its tail is dynamic."""
    while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        node = node.left
    return isinstance(node, ast.List | ast.Tuple)


def _shebang_part(part: ast.expr) -> str:
    """Keep unknown interpolation inside its token without evaluating it."""
    match part:
        case ast.FormattedValue(value=ast.Attribute(value=ast.Name(id="sys"), attr="executable"), conversion=-1, format_spec=None):
            return "python"
        case _:
            return _literal(part) or "?"


def _python_shebang(node: ast.expr) -> bool:
    if isinstance(node, ast.JoinedStr):
        source = "".join(map(_shebang_part, node.values))
    elif isinstance(node, ast.Constant) and isinstance(node.value, str | bytes):
        source = node.value.decode(errors="replace") if isinstance(node.value, bytes) else node.value
    else:
        return False
    if not source.startswith("#!"):
        return False
    words = iter(source.partition("\n")[0][2:].split())
    interpreter = next(words, "")
    if interpreter.rsplit("/", 1)[-1] == "env":
        interpreter = next((word for word in words if not word.startswith("-") and "=" not in word), "")
    return PYTHON.fullmatch(interpreter.rsplit("/", 1)[-1]) is not None


def _command_words(line: str) -> list[str]:
    """Preserve Windows path separators in unquoted drive, UNC and relative commands."""
    # A backslash before whitespace can instead quote a space in a POSIX command.
    if not re.match(r"""\s*[^/\s"'\\]*\\\S""", line):
        return shlex.split(line)
    lexer = shlex.shlex(line, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = lexer.escape = ""
    return list(lexer)


type ShellPlatform = Literal["posix", "windows", "both"]
type Function = ast.FunctionDef | ast.AsyncFunctionDef
type Wrapper = tuple[Function, Scope, dict[str, ast.expr]]
type Scope = tuple[dict[str, ast.expr], dict[str, Wrapper]]
type ListUncertainty = Literal["mutation", "alternatives", "elements", "literal"]
type UncertainLists = dict[ast.List, ListUncertainty]
MAX_ALTERNATIVES = 64
MAX_SEQUENCE_ELEMENTS = 4096
MAX_LITERAL_LENGTH = 1024 * 1024


class _AnalysisLimitError(ValueError):
    """Report only a scanner-defined limit and its location, never the inspected expression."""

    def __init__(self, limit: str, line: int, maximum: int = MAX_ALTERNATIVES) -> None:
        """Attach the one-based line of the operation that exhausted the budget."""
        self.line = line
        super().__init__(f"{limit}, limit {maximum}")


def _deferred(node: ast.AST, uncertain: UncertainLists, reason: ListUncertainty) -> ast.List:
    """Keep only the diagnostic until an execution site needs this value."""
    marker = ast.copy_location(ast.List(elts=[], ctx=ast.Load()), node)
    uncertain[marker] = reason
    return marker


def _copy_source(node: ast.expr) -> ast.expr | None:
    """Recognize shallow sequence copies without treating indexing as a copy."""
    match node:
        case ast.Call(func=ast.Attribute(value=value, attr="copy"), args=[], keywords=[]):
            return value
        case ast.Call(func=ast.Name(id="list"), args=[value], keywords=[]):
            return value
        case ast.Subscript(value=value, slice=ast.Slice(lower=None, upper=None, step=None)):
            return value
        case _:
            return None


def _concatenate(raw: ast.BinOp, left: ast.expr, right: ast.expr, uncertain: UncertainLists) -> ast.expr:
    """Bound expansion before allocating repeated strings or sequences."""
    for operand in (left, right):
        if isinstance(operand, ast.List) and operand in uncertain:
            return _deferred(raw, uncertain, uncertain[operand])
    if (prefix := _literal(left)) is not None and (suffix := _literal(right)) is not None:
        if len(prefix) + len(suffix) > MAX_LITERAL_LENGTH:
            return _deferred(raw, uncertain, "literal")
        return ast.copy_location(ast.Constant(prefix + suffix), raw)
    if isinstance(left, ast.List | ast.Tuple) and isinstance(right, type(left)):
        if len(left.elts) + len(right.elts) > MAX_SEQUENCE_ELEMENTS:
            return _deferred(raw, uncertain, "elements")
        return ast.copy_location(type(left)(elts=[*left.elts, *right.elts], ctx=ast.Load()), raw)
    return ast.copy_location(ast.BinOp(left=left, op=raw.op, right=right), raw)


def _literal_join(call: ast.Call, separator: str | bytes, sequence: ast.List | ast.Tuple, uncertain: UncertainLists) -> ast.expr | None:
    """Compute the exact size before folding a text or bytes join."""
    texts: list[str] = []
    chunks: list[bytes] = []
    size = max(0, len(sequence.elts) - 1) * len(separator)
    for item in sequence.elts:
        if isinstance(item, ast.List) and item in uncertain:
            return _deferred(call, uncertain, uncertain[item])
        if not isinstance(item, ast.Constant):
            return None
        if isinstance(separator, str) and isinstance(item.value, str):
            texts.append(item.value)
        elif isinstance(separator, bytes) and isinstance(item.value, bytes):
            chunks.append(item.value)
        else:
            return None
        size += len(item.value)
    if size > MAX_LITERAL_LENGTH:
        return _deferred(call, uncertain, "literal")
    result = separator.join(texts) if isinstance(separator, str) else separator.join(chunks)
    return ast.copy_location(ast.Constant(result), call)


def _joined_source(call: ast.Call, sequence: ast.expr, uncertain: UncertainLists) -> ast.expr:
    """Fold literal text or bytes joins without consuming a deferred list marker."""
    if (
        isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Constant)
        and isinstance(call.func.value.value, str | bytes)
        and isinstance(sequence, ast.List | ast.Tuple)
        and sequence not in uncertain
        and len(call.args) == 1
        and not call.keywords
    ):
        folded = _literal_join(call, call.func.value.value, sequence, uncertain)
        if folded is not None:
            return folded
    return ast.copy_location(ast.Call(func=call.func, args=[sequence, *call.args[1:]], keywords=call.keywords), call)


@dataclass
class _CallPath:
    """Apply one set of branch choices to the callable and its captured arguments."""

    decisions: dict[ast.expr, bool]
    pending: list[dict[ast.expr, bool]]
    uncertain: UncertainLists

    def select(self, value: ast.expr) -> ast.expr:
        """Queue the other arm only when a new test is reachable on this path."""
        while isinstance(value, ast.IfExp):
            if value.test not in self.decisions:
                self.pending.append(self.decisions | {value.test: False})
                self.decisions[value.test] = True
            value = value.body if self.decisions[value.test] else value.orelse
        if isinstance(value, ast.List | ast.Tuple) and value not in self.uncertain:
            return ast.copy_location(type(value)(elts=[self.select(item) for item in value.elts], ctx=value.ctx), value)
        if isinstance(value, ast.Starred):
            return ast.copy_location(ast.Starred(value=self.select(value.value), ctx=value.ctx), value)
        if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add):
            return _concatenate(value, self.select(value.left), self.select(value.right), self.uncertain)
        if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Div):
            return _path_join(self.select(value.left), self.select(value.right), value)
        if isinstance(value, ast.Call) and _name(value.func) == "join" and value.args:
            return _joined_source(value, self.select(value.args[0]), self.uncertain)
        return value


def _guarded(decisions: dict[ast.expr, bool], updated: ast.expr, original: ast.expr) -> ast.expr:
    """Keep the old value outside the path that performed the mutation or write."""
    for test, taken in reversed(decisions.items()):
        left, right = (updated, original) if taken else (original, updated)
        updated = ast.copy_location(ast.IfExp(test=test, body=left, orelse=right), test)
    return updated


def _list_changes(original: ast.expr, updated: ast.expr) -> dict[ast.expr, ast.expr]:
    """Update each aliased list only on the paths that selected that object."""
    changes = {original: updated}
    pending: list[tuple[ast.expr, ast.expr, dict[ast.expr, bool]]] = [(original, updated, {})]
    while pending:
        before, after, decisions = pending.pop()
        if not isinstance(before, ast.IfExp) or not isinstance(after, ast.IfExp):
            continue
        for taken, old, new in ((True, before.body, after.body), (False, before.orelse, after.orelse)):
            if old is new or decisions.get(before.test, taken) != taken:
                continue
            branch = decisions | {before.test: taken}
            changes[old] = _guarded(branch, new, changes.get(old, old))
            pending.append((old, new, branch))
    return changes


def _over_budget(*choices: ast.expr) -> bool:
    """Bound each set of alternatives before copying a list or joining branches."""
    remaining = MAX_ALTERNATIVES
    pending = list(choices)
    while pending:
        value = pending.pop()
        if isinstance(value, ast.IfExp):
            pending.extend((value.body, value.orelse))
        else:
            remaining -= 1
            if remaining < 0:
                return True
    return False


def _replace_aliases(scope: Scope, replacements: dict[ast.expr, ast.expr], shared: dict[str, ast.expr] | None = None) -> None:
    """Follow shared list identities through names and captured defaults in this scope."""
    if not replacements:
        return

    def replace(value: ast.expr) -> ast.expr:
        if isinstance(value, ast.IfExp) and value not in replacements:
            left, right = replace(value.body), replace(value.orelse)
            replacements[value] = (
                value if left is value.body and right is value.orelse else ast.copy_location(ast.IfExp(test=value.test, body=left, orelse=right), value)
            )
        return replacements.get(value, value)

    bindings, wrappers = scope
    bindings.update({name: replace(bound) for name, bound in bindings.items()})
    if shared is not None:
        shared.update({name: replace(bound) for name, bound in shared.items()})
    for name, (function, owner, defaults) in wrappers.items():
        wrappers[name] = (function, owner, {param: replace(bound) for param, bound in defaults.items()})


def _can_return(body: list[ast.stmt]) -> bool:
    """Look for early returns through conditionals without entering nested functions."""
    return any(isinstance(node, ast.Return) or (isinstance(node, ast.If) and (_can_return(node.body) or _can_return(node.orelse))) for node in body)


class Review(ast.NodeVisitor):
    """Follow local bindings and calls without importing or executing inspected code."""

    def __init__(self, tree: ast.Module, shell_platform: ShellPlatform) -> None:
        """Collect local process wrappers, including definitions below their callers."""
        self.shell_platform = shell_platform
        self.bindings: dict[str, ast.expr] = {}
        self.uncertain: UncertainLists = {}
        self.writes: dict[str, ast.expr] = {}
        self.findings: set[Finding] = set()
        # Imports only nominate wrappers here. Resolve the call in its own scope.
        self.candidates = PROCESS | {
            alias.asname for alias in ast.walk(tree) if isinstance(alias, ast.alias) and alias.name in PROCESS and alias.asname is not None
        }
        self.wrappers: dict[str, Wrapper] = {}
        self.class_parent: Scope | None = None
        self.declare_wrappers(tree.body)
        self.shared: dict[str, ast.expr] | None = None
        self.mutated: set[str] = set()
        self.decisions: dict[ast.expr, bool] = {}
        self.literal_arguments: dict[str, ast.Constant] = {}
        self.active: frozenset[int] = frozenset()
        self.remaining_calls = MAX_ALTERNATIVES
        self.return_paths = 1

    def declare_wrappers(self, body: list[ast.stmt]) -> None:
        """Support forward calls without importing helpers from unrelated scopes."""
        functions = {node.name: node for node in body if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}
        callers: dict[str, set[str]] = {}
        for name, node in functions.items():
            self.wrappers.pop(name, None)
            defaults = [*node.args.defaults, *node.args.kw_defaults]
            calls = [call.func for call in ast.walk(node) if isinstance(call, ast.Call)]
            for target in [*defaults, *calls]:
                if target is not None and (isinstance(target, ast.Name) or _name(target) in self.candidates):
                    callers.setdefault(_name(target), set()).add(name)
        pending = list(self.candidates | self.wrappers.keys())
        while pending:
            for name in callers.pop(pending.pop(), ()):
                self.wrappers[name] = (functions[name], (self.bindings, self.wrappers), {})
                pending.append(name)

    def resolve(self, node: ast.expr) -> ast.expr:
        """Unwrap conversions and retrieve the value captured at assignment."""
        while isinstance(node, ast.Call) and node.args and _name(node.func) in {"str", "fspath", "Path", "dedent", "compile"}:
            if _name(node.func) == "Path" and len(node.args) > 1:
                # Compare Path(root, name) with root / name without touching disk.
                path = self.resolve(node.args[0])
                for part in node.args[1:]:
                    path = _path_join(path, self.resolve(part), node)
                return path
            node = node.args[0]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return _path_join(self.resolve(node.left), self.resolve(node.right), node)
        # An unresolved name in a saved value belongs to its original scope and time.
        return self.bindings.get(node.id, node) if isinstance(node, ast.Name) else node

    @override
    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        """Keep imports in the same lexical scope as assignments and parameters."""
        for alias in node.names:
            self.bindings[alias.asname or alias.name] = ast.copy_location(ast.Name(id=alias.name, ctx=ast.Load()), alias)

    def _condition(self, test: ast.expr) -> ast.expr:
        """Command normalization and definition-time globals do not prove truthiness."""
        if isinstance(test, ast.Name) and self.shared is not None:
            literal = self.literal_arguments.get(test.id)
            if literal is not None and self.bindings.get(test.id) is literal:
                return literal
        return test

    def _copy_or_resolve(self, raw: ast.expr) -> ast.expr:
        """Give a shallow copy its own identity, preserving any deferred diagnostic."""
        source = _copy_source(raw)
        if source is None:
            return self.resolve(raw)
        sequence = self._assignment(source)
        if _over_budget(sequence):
            return self._limited_list(raw)
        return self._copy_sequence(raw, sequence)

    def _copy_sequence(self, raw: ast.expr, sequence: ast.expr) -> ast.expr:
        """Copy each bounded branch before a later edit changes element positions."""
        if isinstance(sequence, ast.IfExp):
            left = self._copy_sequence(raw, sequence.body)
            right = self._copy_sequence(raw, sequence.orelse)
            return ast.copy_location(ast.IfExp(test=sequence.test, body=left, orelse=right), raw)
        if isinstance(sequence, ast.Tuple) and isinstance(raw, ast.Subscript):
            return sequence
        if isinstance(sequence, ast.List | ast.Tuple):
            copied = ast.copy_location(ast.List(elts=sequence.elts.copy(), ctx=ast.Load()), raw)
            if isinstance(sequence, ast.List) and sequence in self.uncertain:
                self.uncertain[copied] = self.uncertain[sequence]
            return copied
        if isinstance(sequence, ast.BinOp):
            unpacked = ast.copy_location(ast.Starred(value=sequence, ctx=ast.Load()), raw)
            return ast.copy_location(ast.List(elts=[unpacked], ctx=ast.Load()), raw)
        return self.resolve(raw)

    def _sequence(self, raw: ast.List | ast.Tuple) -> ast.expr:
        """Bound unpacking and preserve unknown widths for positional analysis."""
        items: list[ast.expr] = []
        for item in raw.elts:
            if not isinstance(item, ast.Starred):
                if len(items) >= MAX_SEQUENCE_ELEMENTS:
                    return _deferred(raw, self.uncertain, "elements")
                items.append(self._assignment(item))
                continue
            sequence = self._assignment(item.value)
            if isinstance(sequence, ast.List) and sequence in self.uncertain:
                return _deferred(raw, self.uncertain, self.uncertain[sequence])
            if isinstance(sequence, ast.List | ast.Tuple):
                if len(items) + len(sequence.elts) > MAX_SEQUENCE_ELEMENTS:
                    return _deferred(raw, self.uncertain, "elements")
                items.extend(sequence.elts)
            else:
                if len(items) >= MAX_SEQUENCE_ELEMENTS:
                    return _deferred(raw, self.uncertain, "elements")
                items.append(ast.copy_location(ast.Starred(value=sequence, ctx=item.ctx), item))
        return ast.copy_location(type(raw)(elts=items, ctx=raw.ctx), raw)

    def _assignment(self, raw: ast.expr) -> ast.expr:
        """Capture unpacking and concatenation before rebinding the old argv."""
        # Recurse only into the current expression. Bound sequences already captured their elements.
        if isinstance(raw, ast.IfExp):
            test = self._condition(raw.test)
            if isinstance(test, ast.Constant):
                return self._assignment(raw.body if bool(test.value) else raw.orelse)
            return ast.copy_location(ast.IfExp(test=raw.test, body=self._assignment(raw.body), orelse=self._assignment(raw.orelse)), raw)
        if isinstance(raw, ast.List | ast.Tuple):
            return self._sequence(raw)
        if isinstance(raw, ast.BinOp) and isinstance(raw.op, ast.Add):
            return _concatenate(raw, self._assignment(raw.left), self._assignment(raw.right), self.uncertain)
        if isinstance(raw, ast.Call) and _name(raw.func) == "join" and raw.args:
            return _joined_source(raw, self._assignment(raw.args[0]), self.uncertain)
        return self._copy_or_resolve(raw)

    def _mutate(self, target: ast.expr, operation: str, value: ast.expr, index: ast.expr | None = None) -> None:
        """Update aliases together while keeping earlier copies and shlex.join snapshots intact."""
        original = self.resolve(target)
        if _over_budget(original):
            # Any selected list may also be bound independently. Invalidate each
            # identity once without enumerating paths or copying list contents.
            unknown = self._limited_list(target)
            changes: dict[ast.expr, ast.expr] = {}
            pending = [original]
            while pending:
                current = pending.pop()
                if current in changes or not isinstance(current, ast.IfExp | ast.List):
                    continue
                changes[current] = unknown
                if isinstance(current, ast.IfExp):
                    pending.extend((current.body, current.orelse))
            self._publish(changes)
            return
        updated = self._changed_list(original, operation, value, index)
        if updated is original:
            return
        self._publish(_list_changes(original, updated))

    def _publish(self, changes: dict[ast.expr, ast.expr]) -> None:
        # Keep nested aliases synchronized but guard only directly mutated
        # objects at return. Guarding every alias would split their identities.
        if self.shared is not None:
            self.mutated.update(name for name, bound in self.shared.items() if bound in changes)
        _replace_aliases((self.bindings, self.wrappers), changes, self.shared)

    def _indexed_write(self, original: ast.List, index: ast.expr, value: ast.expr) -> ast.expr | None:
        """Track argv[argv.index(flag) + offset] even when earlier values may match."""
        lookup, offset = index, 0
        if isinstance(index, ast.BinOp) and isinstance(index.op, ast.Add):
            lookup, offset = index.left, _signed_integer(index.right)
        match lookup:
            case ast.Call(func=ast.Attribute(value=owner, attr="index"), args=[key], keywords=[]):
                if self.resolve(owner) is not original or offset is None or offset < 0 or (target := _literal(key)) is None:
                    return None
            case _:
                return None
        slots = _match_slots(original.elts, target, offset)
        if len(slots) > MAX_ALTERNATIVES:
            return self._limited_list(index)
        result: ast.expr | None = None
        for slot in reversed(slots):
            items = original.elts.copy()
            items[slot] = value
            updated = ast.copy_location(ast.List(elts=items, ctx=ast.Load()), original)
            if result is None:
                result = updated
            else:
                test = ast.copy_location(ast.Compare(left=original.elts[slot - offset], ops=[ast.Eq()], comparators=[key]), index)
                result = ast.copy_location(ast.IfExp(test=test, body=updated, orelse=result), index)
        return result

    def _changed_list(self, original: ast.expr, operation: str, value: ast.expr, index: ast.expr | None) -> ast.expr:
        if isinstance(original, ast.IfExp):
            left = self._changed_list(original.body, operation, value, index)
            right = self._changed_list(original.orelse, operation, value, index)
            return ast.copy_location(ast.IfExp(test=original.test, body=left, orelse=right), original)
        if not isinstance(original, ast.List):
            return original
        if original in self.uncertain:
            # Clearing a concrete list resets its size and contents. A collapsed
            # choice may stand for several distinct objects, so keep it unknown.
            if operation == "clear" and self.uncertain[original] in {"elements", "mutation"}:
                return ast.copy_location(ast.List(elts=[], ctx=ast.Load()), original)
            return original
        if operation == "extend" and isinstance(value, ast.List | ast.Tuple):
            return self._extended(original, value)
        return self._edited_list(original, operation, value, index)

    def _edited_list(self, original: ast.List, operation: str, value: ast.expr, index: ast.expr | None) -> ast.expr:
        """Apply a positional change to a materialized list."""
        if operation in {"append", "insert"} and len(original.elts) >= MAX_SEQUENCE_ELEMENTS:
            return _deferred(original, self.uncertain, "elements")
        items = original.elts.copy()
        updated = ast.copy_location(ast.List(elts=items, ctx=ast.Load()), original)
        if operation == "append":
            items.append(value)
        elif not _edit_list(items, operation, value, index):
            if operation == "set" and index is not None and (choice := self._indexed_write(original, index, value)) is not None:
                return choice
            self.uncertain[updated] = "mutation"
        return updated

    def _extended(self, original: ast.List, value: ast.List | ast.Tuple) -> ast.List:
        """Bound in-place extensions, including repeated self-extension."""
        if isinstance(value, ast.List) and value in self.uncertain:
            return _deferred(original, self.uncertain, self.uncertain[value])
        if len(original.elts) + len(value.elts) > MAX_SEQUENCE_ELEMENTS:
            return _deferred(original, self.uncertain, "elements")
        return ast.copy_location(ast.List(elts=[*original.elts, *value.elts], ctx=ast.Load()), original)

    def _rebind_addition(self, node: ast.AugAssign, current: ast.expr, value: ast.expr) -> ast.expr:
        """Rebind immutable branches after list branches have updated their aliases."""
        if isinstance(current, ast.IfExp):
            left = self._rebind_addition(node, current.body, value)
            right = self._rebind_addition(node, current.orelse, value)
            if left is current.body and right is current.orelse:
                return current
            return ast.copy_location(ast.IfExp(test=current.test, body=left, orelse=right), current)
        if isinstance(current, ast.List):
            return current
        addition = ast.copy_location(ast.BinOp(left=current, op=node.op, right=value), node)
        return _concatenate(addition, current, value, self.uncertain)

    @override
    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        """List addition mutates aliases. Tuple and string addition rebind only the target."""
        self.generic_visit(node)
        if isinstance(node.op, ast.Add):
            value = self._assignment(node.value)
            if isinstance(self.resolve(node.target), ast.List | ast.IfExp):
                self._mutate(node.target, "extend", value)
            if isinstance(node.target, ast.Name):
                self.bindings[node.target.id] = self._rebind_addition(node, self.resolve(node.target), value)

    @override
    def visit_Delete(self, node: ast.Delete) -> None:
        """Account for removal through a subscript or an alias."""
        self.generic_visit(node)
        for target in node.targets:
            if isinstance(target, ast.Subscript):
                self._mutate(target.value, "pop", target, self.resolve(target.slice))
            elif isinstance(target, ast.Name):
                self.bindings.pop(target.id, None)

    @override
    def visit_If(self, node: ast.If) -> None:
        """Keep alternatives until a command consumer is known."""
        self._branch(node, [])

    def visit_block(self, body: list[ast.stmt]) -> None:
        """Visit return values, then stop. Only continuing arms can run the remaining statements."""
        for index, statement in enumerate(body):
            if isinstance(statement, ast.If) and (_can_return(statement.body) or _can_return(statement.orelse)):
                self._branch(statement, body[index + 1 :])
                return
            self.visit(statement)
            if isinstance(statement, ast.Return):
                return

    def _branch(self, node: ast.If, rest: list[ast.stmt]) -> None:
        self.visit(node.test)
        test = self._condition(node.test)
        if isinstance(test, ast.Constant):
            self.visit_block((node.body if bool(test.value) else node.orelse) + rest)
            return
        if rest:
            self.return_paths += 1
            if self.return_paths > MAX_ALTERNATIVES:
                msg = "conditional returns in process wrapper"
                raise _AnalysisLimitError(msg, node.lineno)
        # A shared list and its local aliases must receive the same merged node.
        scopes = [self.bindings] if self.shared is None else [self.bindings, self.shared]
        before = [scope.copy() for scope in scopes]
        # _replace_aliases replaces default mappings, so a shallow snapshot
        # preserves their entry identities as well as each wrapper's owner.
        wrappers = self.wrappers.copy()
        parent = self.decisions
        self.decisions = parent | {node.test: True}
        self.visit_block(node.body + rest)
        taken = [scope.copy() for scope in scopes]
        taken_wrappers = self.wrappers.copy()
        self.wrappers.clear()
        self.wrappers.update(wrappers)
        for scope, previous in zip(scopes, before, strict=True):
            scope.clear()
            scope.update(previous)
        self.decisions = parent | {node.test: False}
        self.visit_block(node.orelse + rest)
        self.decisions = parent
        pairs = list(zip(scopes, taken, strict=True))
        for name, (function, owner, defaults) in self.wrappers.items():
            other = taken_wrappers.get(name)
            if other is not None and other[0] is function and other[2] is not defaults and defaults:
                # Join captured defaults with the same cache as local aliases.
                local = defaults.copy()
                self.wrappers[name] = (function, owner, local)
                pairs.append((local, other[2]))
        self._merge_scopes(node, pairs)

    def _merge_scopes(self, node: ast.If, pairs: list[tuple[dict[str, ast.expr], dict[str, ast.expr]]]) -> None:
        """Preserve references shared by bindings, arguments and default values."""
        merged: dict[tuple[ast.expr, ast.expr], ast.expr] = {}
        for scope, branch in pairs:
            for name, left in branch.items():
                right = scope.setdefault(name, left)
                if left is not right:
                    pair = left, right
                    if pair not in merged:
                        merged[pair] = self._merge_choice(node, left, right)
                    scope[name] = merged[pair]

    def _limited_list(self, node: ast.AST) -> ast.List:
        """Defer a collapsed choice until a launch needs its arguments."""
        return _deferred(node, self.uncertain, "alternatives")

    def _merge_choice(self, node: ast.If, left: ast.expr, right: ast.expr) -> ast.expr:
        """Collapse excess alternatives now, but diagnose them only if used as a command."""
        if _over_budget(left, right):
            return self._limited_list(node)
        return ast.copy_location(ast.IfExp(test=node.test, body=left, orelse=right), node)

    @override
    def visit_Assign(self, node: ast.Assign) -> None:
        """Record values after evaluating their input calls."""
        self.generic_visit(node)
        value = self._assignment(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name):
                self.bindings[target.id] = value
            elif isinstance(target, ast.Subscript):
                self._mutate(target.value, "set", value, self.resolve(target.slice))

    @override
    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        """Track annotated local assignments."""
        self.generic_visit(node)
        if isinstance(node.target, ast.Name) and node.value:
            self.bindings[node.target.id] = self._assignment(node.value)

    @override
    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        """Class locals are visible to defaults and decorators, but not method bodies."""
        outer, wrappers, parent = self.bindings, self.wrappers, self.class_parent
        self.class_parent = parent or (outer, wrappers)
        bindings, inherited = self.class_parent
        self.bindings, self.wrappers = bindings.copy(), inherited.copy()
        self.declare_wrappers(node.body)
        self.generic_visit(node)
        self.bindings, self.wrappers, self.class_parent = outer, wrappers, parent
        self.bindings.pop(node.name, None)
        self.wrappers.pop(node.name, None)

    @override
    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        """Keep function-local assignments separate."""
        outer, wrappers, parent = self.bindings, self.wrappers, self.class_parent
        bindings, inherited = parent or (outer, wrappers)
        self.visit(node.args)
        for decorator in node.decorator_list:
            self.visit(decorator)
        if (wrapper := self.wrappers.get(node.name)) is not None and wrapper[0] is node:
            # Defaults capture their values at definition time. Other names stay live.
            args = node.args
            positional = args.posonlyargs + args.args
            pairs = zip(reversed(positional), reversed(args.defaults), strict=False)
            defaults = {param.arg: self._assignment(value) for param, value in pairs}
            defaults.update({param.arg: self._assignment(value) for param, value in zip(args.kwonlyargs, args.kw_defaults, strict=True) if value is not None})
            self.wrappers[node.name] = (wrapper[0], (bindings, inherited), defaults)
        self.bindings.pop(node.name, None)
        # Only calls can reach a sink. Skip path splitting in call-free bodies
        # after processing the definition and its defaults in the outer scope.
        if not any(isinstance(part, ast.Call) for statement in node.body for part in ast.walk(statement)):
            return
        writes, shared = self.writes, self.shared
        self.bindings, self.wrappers, self.class_parent = bindings.copy(), inherited.copy(), None
        self.writes = writes.copy()
        self.shared = None if shared is None else {}
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            self.bindings.pop(arg.arg, None)
            self.wrappers.pop(arg.arg, None)
        self.declare_wrappers(node.body)
        enclosing_paths, self.return_paths = self.return_paths, 1
        self.visit_block(node.body)
        self.return_paths = enclosing_paths
        self.writes, self.shared = writes, shared
        self.bindings, self.wrappers, self.class_parent = outer, wrappers, parent

    @override
    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        """Apply the same lexical boundary to coroutines."""
        self.visit_FunctionDef(node)

    def _record(self, source: ast.expr, site: ast.Call, sink: str) -> None:
        """Record an already bound source without consulting later assignments."""
        if self.uncertain:
            for node in ast.walk(source):
                if isinstance(node, ast.List):
                    self._require_resolved(node, site)
        if sink == "generated executable" and not _python_shebang(source):
            return
        if isinstance(source, ast.Call) and _name(source.func) in {"read_bytes", "read_text"} and sink.startswith("generated"):
            return
        if isinstance(source, ast.Constant) and not isinstance(source.value, str | bytes):
            return
        self.findings.add(Finding(source.lineno, site.lineno, sink, not _fixed(source)))

    def _require_resolved(self, value: ast.List, site: ast.Call) -> None:
        if value in self.uncertain:
            if self.uncertain[value] == "elements":
                msg = "expanded sequence elements"
                raise _AnalysisLimitError(msg, site.lineno, MAX_SEQUENCE_ELEMENTS)
            if self.uncertain[value] == "literal":
                msg = "expanded literal length"
                raise _AnalysisLimitError(msg, site.lineno, MAX_LITERAL_LENGTH)
            if self.uncertain[value] == "alternatives":
                msg = "conditional argument alternatives"
                raise _AnalysisLimitError(msg, site.lineno)
            msg = "Cannot resolve a conditional or mutated argument list"
            raise ValueError(msg)

    def _argv(self, value: ast.expr, site: ast.Call) -> list[ast.expr]:
        """Flatten captured sequences without resolving their elements again."""
        if isinstance(value, ast.List):
            self._require_resolved(value, site)
        if isinstance(value, ast.List | ast.Tuple):
            return [part for item in value.elts for part in (self._argv(item.value, site) if isinstance(item, ast.Starred) else [item])]
        if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add) and _starts_with_sequence(value):
            return self._argv(value.left, site) + self._argv(value.right, site)
        if isinstance(value, ast.Call) and _name(value.func) == "join" and value.args:
            return self._argv(value.args[0], site)
        return [value]

    def _process(self, value: ast.expr, site: ast.Call, path: _CallPath, *, shell: bool) -> None:
        argv: list[ast.expr] = self._argv(value, site)
        if shell and argv and _starts_with_sequence(value):
            # Windows serializes the entire sequence. POSIX passes the tail as shell parameters.
            if self.shell_platform != "posix":
                self._launch(argv, site, path)
            if self.shell_platform == "windows":
                return
            value = argv[0]
            argv = self._argv(value, site)
        if (line := _literal(value)) is not None and (shell or not (_python(value) or ast.unparse(value) in self.writes)):
            # A direct executable path can contain spaces. Other scalar commands
            # can still carry arguments, including command lines on Windows.
            try:
                argv = [ast.copy_location(ast.Constant(word), value) for word in _command_words(line)]
            except ValueError:
                return
        self._launch(argv, site, path)

    def _launch(self, argv: list[ast.expr], site: ast.Call, path: _CallPath) -> None:
        if not argv:
            return
        argv = _launcher_command(argv)
        if argv and _python(argv[0]):
            self._interpreter(argv[1:], site, path)
        elif argv and (written := self.writes.get(ast.unparse(argv[0]))):
            self._record(path.select(written), site, "generated executable")

    def _interpreter(self, args: list[ast.expr], site: ast.Call, path: _CallPath) -> None:
        """Stop at the first program, module or script, including attached option values."""
        remaining = iter(args)
        script = None
        for arg in remaining:
            flag, dynamic = _option_prefix(arg)
            match = SHORT_OPTION.match(flag)
            option = f"-{match[1]}" if match else flag
            attached = match is not None and (dynamic or match.end() < len(flag))
            if option in {"-W", "-X", "--check-hash-based-pycs"}:
                if not attached and next(remaining, None) is None:
                    return
                continue
            if option == "-c":
                code = arg if attached else next(remaining, None)
                if code is not None:
                    self._record(code, site, "python -c")
                return
            if option in {"-m", "-V", "-h", "--version", "--help", "--help-env", "--help-xoptions", "--help-all", "-?"}:
                return
            if flag == "--":
                script = next(remaining, None)
                break
            if flag == "-" or not flag.startswith("-"):
                script = arg
                break
        self._script_or_stdin(script, site, path)

    def _script_or_stdin(self, script: ast.expr | None, site: ast.Call, path: _CallPath) -> None:
        if script is None or _literal(script) == "-":
            for keyword in site.keywords:
                if keyword.arg == "input":
                    self._record(path.select(self._assignment(keyword.value)), site, "python stdin")
        elif source := self.writes.get(ast.unparse(script)):
            self._record(path.select(source), site, "generated script")

    def _wrapper(self, call: ast.Call, path: _CallPath, function: Function, scope: Scope, defaults: dict[str, ast.expr]) -> None:
        if function.lineno in self.active:
            return
        if not self.remaining_calls:
            msg = "nested process wrapper calls"
            raise _AnalysisLimitError(msg, call.lineno)
        params = [*function.args.posonlyargs, *function.args.args]
        arguments = {param.arg: arg for param, arg in zip(params, call.args, strict=False)}
        if function.args.vararg:
            rest = ast.copy_location(ast.Tuple(elts=call.args[len(params) :], ctx=ast.Load()), call)
            arguments[function.args.vararg.arg] = rest
        arguments.update({kw.arg: kw.value for kw in call.keywords if kw.arg is not None})
        values = {name: self._assignment(arg) for name, arg in arguments.items()}
        rebound = {node.id for node in ast.walk(function) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store | ast.Del)}
        # Share writes, findings and uncertain lists. Each call owns its lexical
        # bindings, branch decisions and list mutations until it returns.
        child = copy.copy(self)
        child.active = self.active | {function.lineno}
        child.remaining_calls = self.remaining_calls - 1
        child.return_paths = 1
        child.decisions = path.decisions
        child.literal_arguments = {name: arg for name, arg in arguments.items() if isinstance(arg, ast.Constant) and name not in rebound}
        bindings, wrappers = scope
        child.bindings = bindings | defaults | values
        child.wrappers = {name: wrapper for name, wrapper in wrappers.items() if name not in defaults and name not in values}
        child.mutated = set()
        # Track entry objects independently of local rebinding. Publish mutations
        # once after all branches, restricted to paths that called this wrapper.
        entry: dict[str, ast.expr] = {name: bound for name, bound in child.bindings.items() if isinstance(bound, ast.List | ast.IfExp)}
        child.shared = entry.copy()
        # Decisions use AST identity. Each invocation has fresh tests while
        # captured arguments and writes retain their original choices.
        body = copy.deepcopy(function.body)
        child.declare_wrappers(body)
        child.visit_block(body)
        if self.active:
            self.remaining_calls = child.remaining_calls
        self._publish({old: _guarded(path.decisions, child.shared[name], old) for name, old in entry.items() if name in child.mutated})

    def _list_call(self, target: ast.expr, operation: str, node: ast.Call) -> None:
        """Capture method arguments before editing the shared list."""
        args = [self._assignment(arg) for arg in node.args]
        if operation == "insert" and len(args) == 2:
            self._mutate(target, operation, args[1], args[0])
        elif operation == "pop":
            self._mutate(target, operation, node, args[0] if args else ast.Constant(-1))
        else:
            self._mutate(target, operation, args[0] if args else node)

    @override
    def visit_Call(self, node: ast.Call) -> None:
        """Only report strings connected to execution, never parser inputs alone."""
        self.generic_visit(node)
        binding = self.resolve(node.func) if isinstance(node.func, ast.Name) else node.func
        pending = [self.decisions.copy()]
        for _ in range(MAX_ALTERNATIVES):
            path = _CallPath(pending.pop(), pending, self.uncertain)
            self._dispatch(node, _name(path.select(binding)), path)
            if not pending:
                return
        msg = "conditional argument alternatives"
        raise _AnalysisLimitError(msg, node.lineno)

    def _dispatch(self, node: ast.Call, name: str, path: _CallPath) -> None:
        if isinstance(node.func, ast.Name) and name in self.wrappers:
            self._wrapper(node, path, *self.wrappers[name])
            return
        if isinstance(node.func, ast.Attribute) and name in {"append", "extend", "insert", "pop", "remove", "reverse", "clear", "sort"}:
            self._list_call(node.func.value, name, node)
            return
        parameter = "data" if name in {"write_text", "write_bytes"} else "args"
        first = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == parameter), None)
        if first is None:
            return
        if name in {"exec", "eval"}:
            self._record(path.select(self._assignment(first)), node, name)
        elif name in {"write_text", "write_bytes"} and isinstance(node.func, ast.Attribute):
            target = ast.unparse(path.select(self._assignment(node.func.value)))
            source = path.select(self._assignment(first))
            previous = self.writes.get(target, ast.copy_location(ast.Constant(None), node))
            self.writes[target] = _guarded(path.decisions, source, previous)
        elif name in PROCESS:
            shell = name in {"system", "create_subprocess_shell"} or any(
                kw.arg == "shell" and isinstance(option := path.select(self._assignment(kw.value)), ast.Constant) and option.value is True
                for kw in node.keywords
            )
            command = ast.List(elts=node.args, ctx=ast.Load()) if name == "create_subprocess_exec" else first
            self._process(path.select(self._assignment(command)), node, path, shell=shell)


def inspect_source(source: bytes, path: Path, *, shell_platform: ShellPlatform = "both") -> list[Finding]:
    """Return ordered execution candidates with one-based line numbers."""
    tree = ast.parse(source, filename=str(path))
    review = Review(tree, shell_platform)
    review.visit(tree)
    return sorted(review.findings)


def main() -> int:
    """Scan the caller's exact file list, reporting incomplete coverage separately."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--shell-platform", choices=("posix", "windows", "both"), default="both", help="interpret shell=True argument sequences for these targets"
    )
    parser.add_argument("paths", type=Path, nargs="+")
    args = parser.parse_args()
    status = 0
    for path in args.paths:
        try:
            for finding in inspect_source(path.read_bytes(), path, shell_platform=args.shell_platform):
                print(finding.diagnostic(path))
                status = max(status, 1)
        except _AnalysisLimitError as error:
            print(f"{path}:{error.line}: incomplete review ({error})", file=sys.stderr)
            status = 2
        except (OSError, SyntaxError, ValueError, RecursionError) as error:
            print(f"{path}: incomplete review ({type(error).__name__})", file=sys.stderr)
            status = 2
    return status


if __name__ == "__main__":
    sys.exit(main())
