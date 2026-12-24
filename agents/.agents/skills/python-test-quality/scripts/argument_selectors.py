"""Locate test double selectors that depended on a removed subprocess argument."""

import argparse
import ast
import re
import sys
from pathlib import Path

ARGUMENT_NAMES = {"argv", "args", "cmd", "command", "arguments"}


def _argument(node: ast.AST, names: set[str]) -> bool:
    return any((isinstance(part, ast.Name) and part.id in names) or (isinstance(part, ast.Attribute) and part.attr in names) for part in ast.walk(node))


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


def _local_nodes(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.AST]:
    """Attribute nested doubles to their own definitions."""
    result: list[ast.AST] = []
    pending: list[ast.AST] = list(reversed(function.body))
    while pending:
        part = pending.pop()
        if isinstance(part, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        result.append(part)
        # The first generator can supply names to each following iterator.
        pending.extend(reversed(list(ast.iter_child_nodes(part))))
    return result


def selectors(path: Path, removed: list[str]) -> list[tuple[str, int]]:
    """Find argv comparisons, including per-argument comprehensions, without running tests."""
    tree = ast.parse(path.read_bytes(), filename=str(path))
    hits = []
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        names = ARGUMENT_NAMES.copy()
        nodes = _local_nodes(function)
        for part in nodes:
            if isinstance(part, ast.comprehension | ast.For | ast.AsyncFor) and _argument(part.iter, names):
                names.update(target.id for target in ast.walk(part.target) if isinstance(target, ast.Name) and isinstance(target.ctx, ast.Store))
        hits.extend((function.name, part.lineno) for part in nodes if isinstance(part, ast.Compare) and _matches(part, names, removed))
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
