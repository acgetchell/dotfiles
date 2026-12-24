"""Locate test double selectors that depended on a removed subprocess argument."""

import argparse
import ast
import re
import sys
from pathlib import Path

ARGUMENT_NAMES = {"argv", "args", "cmd", "command", "arguments"}


def _argument(node: ast.AST, names: set[str]) -> bool:
    """Check the iterator before its target shadows names in the rest of the comprehension."""
    if isinstance(node, ast.Name):
        return isinstance(node.ctx, ast.Load) and node.id in names
    if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load) and node.attr in ARGUMENT_NAMES:
        return True
    if isinstance(node, ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp):
        for generator in node.generators:
            if _argument(generator.iter, names):
                return True
            names = names - _targets(generator.target)
            if any(_argument(condition, names) for condition in generator.ifs):
                return True
        return any(_argument(result, names) for result in _results(node))
    return any(_argument(child, names) for child in ast.iter_child_nodes(node))


def _results(node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp) -> list[ast.expr]:
    results = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
    return [result for result in results if result is not None]


def _selector(value: object, removed: list[str]) -> bool:
    """Match a literal fragment of the old argv or a complete module name in a longer comparison."""
    if not isinstance(value, str) or not value:
        return False
    return any(old and (value in old or re.search(rf"(?<!\w){re.escape(old)}(?!\w)", value)) for old in removed)


def _matches(comparison: ast.Compare, names: set[str], removed: list[str]) -> bool:
    for left, operation, right in zip([comparison.left, *comparison.comparators], comparison.ops, comparison.comparators, strict=False):
        if not isinstance(operation, ast.In | ast.NotIn | ast.Eq | ast.NotEq):
            continue
        for literal, argument in ((left, right), (right, left)):
            if not _argument(argument, names):
                continue
            literals = literal.elts if isinstance(literal, ast.List | ast.Tuple | ast.Set) else [literal]
            if any(isinstance(item, ast.Constant) and _selector(item.value, removed) for item in literals):
                return True
    return False


def _targets(target: ast.expr) -> set[str]:
    return {part.id for part in ast.walk(target) if isinstance(part, ast.Name) and isinstance(part.ctx, ast.Store)}


def _bind(bound: set[str], iterable: ast.expr, names: set[str]) -> set[str]:
    """The iterator is evaluated before its target shadows any outer names."""
    return names | bound if _argument(iterable, names) else names - bound


class _Selectors:
    """Visit statements in order. Only regular loops bind their targets in the enclosing scope."""

    def __init__(self, removed: list[str]) -> None:
        self.removed = removed
        self.hits: set[ast.Compare] = set()

    def comprehension(self, part: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp, names: set[str]) -> None:
        for generator in part.generators:
            self.visit(generator.iter, names)
            names = _bind(_targets(generator.target), generator.iter, names)
            for condition in generator.ifs:
                self.visit(condition, names)
        for result in _results(part):
            self.visit(result, names)

    def loop(self, part: ast.For | ast.AsyncFor, names: set[str]) -> None:
        """Carry new names between iterations, rebinding the loop target on entry."""
        self.visit(part.iter, names)
        targets = _targets(part.target)
        initial = _bind(targets, part.iter, names)
        while True:
            body = initial | (names - targets)
            for statement in part.body:
                self.visit(statement, body)
            gained = body - names
            # A zero-iteration loop preserves the incoming bindings, including in else.
            names.update(gained)
            if not gained - targets:
                break
        for statement in part.orelse:
            self.visit(statement, names)

    def visit(self, part: ast.AST, names: set[str]) -> None:
        if isinstance(part, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            return
        if isinstance(part, ast.Compare) and _matches(part, names, self.removed):
            self.hits.add(part)
        if isinstance(part, ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp):
            self.comprehension(part, names)
        elif isinstance(part, ast.For | ast.AsyncFor):
            self.loop(part, names)
        else:
            for child in ast.iter_child_nodes(part):
                self.visit(child, names)


def selectors(path: Path, removed: list[str]) -> list[tuple[str, int]]:
    """Find argv comparisons, including per-argument comprehensions, without running tests."""
    tree = ast.parse(path.read_bytes(), filename=str(path))
    hits = []
    for function in ast.walk(tree):
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            visitor = _Selectors(removed)
            names = ARGUMENT_NAMES.copy()
            for statement in function.body:
                visitor.visit(statement, names)
            hits.extend((function.name, comparison.lineno) for comparison in visitor.hits)
    return sorted(hits, key=lambda hit: hit[1])


def main() -> int:
    """Print candidate selectors for manual caller tracing and focused pytest selection."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--removed", action="append", required=True, help="removed argv value or distinctive module selector")
    parser.add_argument("paths", type=Path, nargs="+")
    args = parser.parse_args()
    status = 0
    for path in args.paths:
        try:
            matches = selectors(path, args.removed)
        except (OSError, SyntaxError, ValueError, RecursionError) as error:
            print(f"{path}: incomplete selection ({type(error).__name__})", file=sys.stderr)
            status = 2
            continue
        for function, line in matches:
            print(f"{path}:{line} {function}")
    return status


if __name__ == "__main__":
    sys.exit(main())
