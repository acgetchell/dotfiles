"""Conservative parsing of bounded readers; never execute or rewrite a ledger."""

import json
import re
import shlex
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING, assert_never

from review_graph_handoffs import literal_command_words

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

PACKET_COMPLETENESS_QUERY = ".excerpts[] | {path, complete}"
PACKET_EXCERPTS_QUERY = ".excerpts[]"


def excerpt_query(path: str) -> str:
    """Quote the whole path as one jq string literal."""
    return f"{PACKET_EXCERPTS_QUERY} | select(.path=={json.dumps(path)})"


_RG_FLAGS = frozenset(
    {
        "-n",
        "--line-number",
        "-i",
        "--ignore-case",
        "-s",
        "--case-sensitive",
        "-S",
        "--smart-case",
        "-F",
        "--fixed-strings",
        "-w",
        "--word-regexp",
        "-x",
        "--line-regexp",
        "-o",
        "--only-matching",
        "-l",
        "--files-with-matches",
        "-c",
        "--count",
        "--count-matches",
        "--heading",
        "--no-heading",
        "--with-filename",
        "--no-filename",
        "-H",
        "-I",
        "--no-messages",
        "--hidden",
        "--no-ignore",
        "--no-config",
    }
)
_RG_COUNTS = frozenset({"-A", "-B", "-C", "-m", "-M", "--max-columns", "--after-context", "--before-context", "--context", "--max-count"})
_SED_RANGE = r"[1-9][0-9]*(?:,[1-9][0-9]*)?p"
_SED_PRINT = re.compile(rf"(?:{_SED_RANGE};)*(?:{_SED_RANGE}|(?:[1-9][0-9]*,)?\$p)")


def ledger_commands(entry: str) -> list[str]:
    """Split independent commands at unquoted newlines, preserving the original shell text."""
    if "\n" not in entry:
        return [entry] if entry.strip() else []
    commands = []
    start = 0
    quote = ""
    escaped = False
    for index, char in enumerate(entry):
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = ""
        elif char in {"'", '"'}:
            quote = char
        elif char == "\n":
            commands.append(entry[start:index])
            start = index + 1
    commands.append(entry[start:])
    return [command for command in commands if command.strip()]


def shell_words(command: str) -> list[str] | None:
    """Reject substitution, compounds, redirects and ambiguous shell syntax."""
    if "\n" in command or "\r" in command:
        return None
    try:
        # shlex strips quoting, so check expansion syntax while the quotes are still available.
        if "$" in command or "`" in command:
            return literal_command_words(command)
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>()")
        lexer.whitespace_split = True
        lexer.commenters = ""  # An in-word hash is a filename character in the shell.
        words = list(lexer)
    except ValueError:
        return None
    return None if any(word and set(word) <= set(";&|<>()") for word in words) else words


def path_only_inventory(command: str) -> bool:
    """Recognize standalone filename discovery, never content readers or pipelines."""
    words = shell_words(command)
    if words is None or not words:
        return False
    name, args = Path(words[0]).name, words[1:]
    if name == "ls":
        return all(not arg.startswith("-") or arg == "--" or re.fullmatch(r"-[1aAdfFhilnopqstTuU]+", arg) for arg in args)
    if name != "rg":
        return False
    files = False
    options = True
    index = 0
    while index < len(args):
        arg = args[index]
        if options and arg == "--":
            options = False
        elif options and arg == "--files":
            files = True
        elif options and arg in {"-g", "--glob", "--iglob", "-t", "--type", "-T", "--type-not"}:
            index += 1
            if index == len(args):
                return False
        elif (
            options
            and arg.startswith("-")
            and arg not in {"--hidden", "--no-ignore", "--no-config", "--null", "-0", "--sort=path", "--sortr=path"}
            and not arg.startswith(("--glob=", "--iglob=", "--type=", "--type-not="))
        ):
            return False
        index += 1
    return files


def _flag_cluster(word: str, flags: set[str] | frozenset[str]) -> bool:
    """Only group short switches whose individual forms take no argument."""
    return word.startswith("-") and len(word) > 2 and all(f"-{flag}" in flags for flag in word[1:])


def _rg_count(value: str) -> bool:
    """Validate unsigned 64-bit counts without converting unbounded integers."""
    digits = value.lstrip("0")
    limit = str(2**64 - 1)
    return value.isascii() and value.isdecimal() and (len(digits), digits) <= (len(limit), limit)


class _RgOption(Enum):
    MODIFIER = auto()
    PATTERN = auto()
    UNSUPPORTED = auto()


def _rg_option(word: str, remaining: Iterator[str]) -> _RgOption:
    """Consume one supported option and only the value it owns."""
    if word in _RG_FLAGS or _flag_cluster(word, _RG_FLAGS):
        return _RgOption.MODIFIER
    if word in {"-e", "--regexp"}:
        return _RgOption.PATTERN if next(remaining, None) is not None else _RgOption.UNSUPPORTED
    if word in _RG_COUNTS:
        return _RgOption.MODIFIER if _rg_count(next(remaining, "")) else _RgOption.UNSUPPORTED
    if word == "--color":
        return _RgOption.MODIFIER if next(remaining, None) in {"never", "always", "auto", "ansi"} else _RgOption.UNSUPPORTED
    count = re.fullmatch(r"(?:-[ABCmM]|--(?:after-context|before-context|context|max-count|max-columns)=)([0-9]+)", word)
    if (count and _rg_count(count[1])) or re.fullmatch(r"--color=(?:never|always|auto|ansi)", word):
        return _RgOption.MODIFIER
    return _RgOption.UNSUPPORTED


def _rg_arguments(args: list[str]) -> list[str] | None:
    """Separate options before deciding whether the first positional is a pattern or a path."""
    remaining = iter(args)
    positional: list[str] = []
    explicit_pattern = False
    for word in remaining:
        if word == "--":
            positional.extend(remaining)
            break
        if not word.startswith("-"):
            positional.append(word)
            continue
        match _rg_option(word, remaining):
            case _RgOption.MODIFIER:
                continue
            case _RgOption.PATTERN:
                explicit_pattern = True
            case _RgOption.UNSUPPORTED:
                return None
            case unexpected:
                assert_never(unexpected)
    return positional if explicit_pattern else positional[1:]


def source_read_operands(command: str) -> tuple[str, ...] | None:
    """Classify an exact execution, including newline-separated independent reads.

    Each physical line must independently parse as a supported reader. Quoted
    newlines, continuations, shell control flow and mixed protocol commands fail
    closed. The original execution remains one immutable ledger entry.
    """
    lines = ledger_commands(command)
    if not lines:
        return None
    operands = [_single_source_read_operands(line) for line in lines]
    if any(item is None for item in operands):
        return None
    return tuple(path for item in operands if item is not None for path in item)


def scanner_argv(command: str) -> list[str] | None:
    """Parse literal scanner syntax only. The compiler must still authenticate every input."""
    if "embedded_" not in command or "\n" in command or "\r" in command:
        return None
    try:
        words = literal_command_words(command)
    except ValueError:
        return None
    if len(words) < 5 or words[1:4:2] != ["-I", "--"] or Path(words[2]).name not in {"embedded_python.py", "embedded_rust.py"}:
        return None
    return words


def bound_read_operands(command: str, protocol_commands: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """Retain reader dependencies inside an entirely compiler-classified execution."""
    if command not in protocol_commands:
        return source_read_operands(command) or ()
    if (argv := scanner_argv(command)) is not None:
        return tuple(argv[4:])
    return tuple(path for line in ledger_commands(command) for path in _single_source_read_operands(line) or ())


def command_read_paths(commands: Iterable[str], protocol_commands: tuple[str, ...] | list[str]) -> set[str]:
    """Collect the source operands recognized by the compiler for a command ledger."""
    return {path for command in commands for path in bound_read_operands(command, protocol_commands)}


def _single_source_read_operands(command: str) -> tuple[str, ...] | None:  # noqa: C901, PLR0912, PLR0911 - finite command grammars fail closed.
    """Return explicit operands only for supported, read-only command forms."""
    words = shell_words(command)
    if words is None or len(words) < 2:
        return None
    name, args = words[0], words[1:]
    if name == "rg":
        operands = _rg_arguments(args)
    elif name == "sed":
        if args[:1] != ["-n"]:
            return None
        args = args[1:]
        if args[:1] == ["-e"]:
            args = args[1:]
        if not args or _SED_PRINT.fullmatch(args[0]) is None:
            return None
        operands = args[1:]
    elif name == "jq":
        if args[:1] in (["-c"], ["-r"]):
            args = args[1:]
        if not args or re.fullmatch(r"\.[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)*", args[0]) is None:
            return None
        operands = args[1:]
    elif name in {"cat", "head", "tail", "wc"}:
        flags = {"cat": {"-n", "-b", "-s"}, "head": set(), "tail": set(), "wc": {"-l", "-c", "-w", "-m"}}[name]
        while args and args[0].startswith("-") and args[0] != "--":
            word = args.pop(0)
            if word in flags or (name == "wc" and _flag_cluster(word, flags)):
                continue
            if name in {"head", "tail"} and word == "-n" and args and args[0].isdecimal():
                args.pop(0)
                continue
            if name in {"head", "tail"} and re.fullmatch(r"-\d+", word):
                continue
            return None
        operands = args
    else:
        return None
    if operands is None:
        return None
    if name != "rg" and operands and operands[0] == "--":
        operands = operands[1:]
    if not operands or any(not path or path.startswith("-") or any(char in path for char in "*?[") for path in operands):
        return None
    return tuple(operands)
