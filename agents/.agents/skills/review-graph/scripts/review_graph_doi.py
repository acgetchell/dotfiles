"""Readiness reconciliation for immutable scholarly and software DOI reports."""

import base64
import getopt
import html
import os
import re
import runpy
import shlex
from datetime import date
from difflib import SequenceMatcher
from functools import cache
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, override

from review_graph_git_objects import GitPathIdentity
from review_graph_handoffs import literal_command_words, literal_stdout
from review_graph_integrity import SHA256_DIGEST_RE, digest_bytes
from review_graph_results import EvaluationBoundaryError, RejectionKind, parse_json_value
from review_graph_reuse import ReviewSourceSnapshot, regular_file_fingerprint, source_snapshot
from review_graph_schema import require_schema_definition

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from review_graph_plan import ValidationRequirement, ValidationUnit

    from bibliography_context import SoftwareCitation

SYNTHESIS_SCHEMA = Path(__file__).resolve().parents[1] / "references/schemas/synthesis-payload.schema.json"
_SOFTWARE_PREFIX = "software DOI reconciliation: "


class _UnusableReportError(ValueError):
    """A retained report has no usable DOI results; its bytes are still intact."""


def _reject(detail: str) -> ValueError:
    """Give DOI reconciliation failures a consistent diagnostic prefix."""
    return ValueError(_SOFTWARE_PREFIX + detail)


@cache
def _bibliography_parser() -> dict[str, Any]:
    """Load citation parsers from the same skills installation without path mutation."""
    path = Path(__file__).parents[2] / "scientific-citation-audit" / "scripts" / "bibliography_context.py"
    return runpy.run_path(str(path))


def _execution(record: dict[str, Any], index: int, result: str) -> dict[str, Any]:
    """Select an accepted execution by index and check that its outcome agrees with its exit code."""
    executions = record.get("executions", [])
    if type(index) is not int or not 0 <= index < len(executions):
        msg = "execution index is outside the accepted validator"
        raise _reject(msg)
    execution = executions[index]
    expected_code = 1 if result == "failed" else 0
    if execution["result"] != result or type(execution.get("exit_code")) is not int or execution["exit_code"] != expected_code:
        msg = "requires an exit-1 DOI check and an exit-0 canonical check"
        raise _reject(msg)
    return execution


def _uv_run(words: list[str], index: int, directory: Path) -> tuple[int, Path]:
    """Locate the executable and effective directory of uv run. --project only selects the project."""
    valued = {"--with", "--group", "--project", "--directory", "--python", "-p"}
    run = False
    while index < len(words):
        option = words[index]
        if option == "run" and not run:
            run = True
        elif option == "--":
            index += 1
            break
        elif not option.startswith("-"):
            break
        elif option in valued:
            index += 1
            if option == "--directory" and index < len(words):
                directory = Path(words[index])
        elif option.startswith("--directory="):
            directory = Path(option.removeprefix("--directory="))
        index += 1
    return (index if run else len(words)), directory


def _invoked_checker(words: list[str]) -> tuple[list[str], Path] | None:
    """Recognize the checker in executable or Python script position, including the documented uv launchers."""
    index = 1 if words and Path(words[0]).name in {"env", "env.exe"} else 0
    environment: dict[str, str] = {}
    while index < len(words) and re.match(r"[A-Za-z_]\w*=", words[index]):
        name, _, value = words[index].partition("=")
        environment[name] = value
        index += 1
    directory = Path()
    if index < len(words) and Path(words[index]).name in {"uv", "uv.exe"}:
        index, directory = _uv_run(words, index + 1, Path(environment.get("UV_WORKING_DIR", ".")))
    if index < len(words) and re.fullmatch(r"python(?:3(?:\.\d+)?)?(?:\.exe)?", Path(words[index]).name):
        # Stop at the Python script. Neither -c nor -m runs a script operand.
        try:
            _, tail = getopt.getopt(words[index + 1 :], "bBdEiIOPqRsSuvW:xX:", ["check-hash-based-pycs="])
        except getopt.GetoptError:
            return None
        index = len(words) - len(tail)
    if index < len(words) and Path(words[index]).name == "validate_reference_dois.py":
        return words[index + 1 :], directory
    return None


def _checker_arguments(command: str) -> tuple[list[str], Path]:
    """Extract arguments for a single DOI checker invocation, removing trailing report redirection."""
    words = literal_stdout(command)[0] if ">" in command else shlex.split(command)
    invocation = _invoked_checker(words)
    if invocation is None or any(Path(word).name == "validate_reference_dois.py" for word in invocation[0]):
        msg = "execution must invoke validate_reference_dois.py directly or through Python or uv run"
        raise _reject(msg)
    return invocation


def _command_inputs(execution: dict[str, Any]) -> tuple[Path, Path | None]:
    """Resolve the Markdown and optional CFF inputs against the checker's recorded working directory."""
    args, checker_directory = _checker_arguments(execution["command"])
    positional: list[str] = []
    cff = None
    has_json = False
    while args:
        word = args.pop(0)
        if word == "--json":
            has_json = True
        elif word in {"--citation-cff", "--timeout", "--min-title-score"} and args:
            value = args.pop(0)
            if word == "--citation-cff":
                cff = value
        elif word.startswith("-") or word in {";", "&&", "||", "|", ">", "2>"}:
            msg = "unsupported checker command; use explicit arguments and JSON output"
            raise _reject(msg)
        else:
            positional.append(word)
    if len(positional) != 1 or not has_json:
        msg = "checker command must name exactly one Markdown input and --json"
        raise _reject(msg)
    directory = Path(execution["working_directory"])
    if not directory.is_absolute():
        msg = "checker working directory must be absolute"
        raise _reject(msg)
    directory /= checker_directory
    return (directory / positional[0]).resolve(), (directory / cff).resolve() if cff is not None and cff else None


def _report_rows(document: Any, expected_source: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Resolve source references in the versioned DOI report."""
    if not isinstance(document, dict) or document.get("format") != "doi-report-v2":
        msg = "software DOI reconciliation: unknown report format"
        raise _UnusableReportError(msg)
    captures, rows = document.get("captures"), document.get("results")
    if not isinstance(captures, dict) or not isinstance(rows, list):
        msg = "software DOI reconciliation: compact report requires captures and results"
        raise _UnusableReportError(msg)
    _verify_captures(captures)
    for row in rows:
        if not isinstance(row, dict):
            msg = "software DOI reconciliation: invalid compact result"
            raise _UnusableReportError(msg)
        source = row.get("source")
        if expected_source is not None and source != expected_source:
            msg = "software DOI reconciliation: compact report differs from captured Markdown source"
            raise _UnusableReportError(msg)
        _resolve_capture(source, captures)
        if "canonical_software" in row:
            _resolve_capture(row["canonical_software"], captures)
    return rows


def _verify_captures(captures: dict[str, Any]) -> None:
    """Check every capture against its key, including any unused input."""
    for digest, encoded in captures.items():
        try:
            if isinstance(encoded, str) and digest == digest_bytes(base64.b64decode(encoded, validate=True)):
                continue
        except ValueError as exc:
            raise _UnusableReportError(f"software DOI reconciliation: invalid base64 for {digest}") from exc
        raise _UnusableReportError(f"software DOI reconciliation: capture digest mismatch for {digest}")


def _resolve_capture(reference: Any, captures: dict[str, str]) -> None:
    """Attach the shared encoded bytes only when the row names a verified capture."""
    if not isinstance(reference, dict) or not isinstance(reference.get("digest"), str) or reference["digest"] not in captures or "content_base64" in reference:
        msg = "software DOI reconciliation: missing or invalid compact capture reference"
        raise _UnusableReportError(msg)
    reference["content_base64"] = captures[reference["digest"]]


def _report_root(record: dict[str, Any]) -> Path | None:
    """Only the captured checkout can anchor a repository-relative artifact."""
    root = record.get("source_inputs", {}).get("repository_root")
    return Path(root) if isinstance(root, str) and Path(root).is_absolute() else None


def _artifact_location(path: str, root: Path | None) -> Path | None:
    """Keep the declared spelling for file checks, without falling back to the process directory."""
    candidate = Path(path)
    if candidate.is_absolute():
        return candidate
    if root is None or not (root / candidate).resolve().is_relative_to(root.resolve()):
        return None
    return root / candidate


def _report(record: dict[str, Any], execution: dict[str, Any], path: str, *, markdown: Path | None = None) -> dict[tuple[str, int], dict[str, Any]]:
    """Verify the report artifact and index each occurrence by DOI identity and source line."""
    artifacts = [item for item in record.get("artifacts", []) if item["path"] == path]
    if path not in execution.get("artifact_paths", []) or len(artifacts) != 1:
        msg = "report is not bound to the accepted execution"
        raise _reject(msg)
    artifact = artifacts[0]
    location = _artifact_location(path, _report_root(record) if artifact.get("repository_status") == "ignored" else None)
    if artifact.get("artifact_digest_mode") != "content-sha256-v1" or location is None or location.is_symlink() or not location.is_file():
        msg = "report requires an absolute regular file with a content digest"
        raise _reject(msg)
    try:
        content = location.read_bytes()
        if digest_bytes(content) != artifact["artifact_digest"]:
            msg = "report bytes changed after validation"
            raise _reject(msg)
        expected = {"path": str(markdown), "digest": record.get("captured_doi_inputs", {}).get(str(markdown))} if markdown is not None else None
        rows = _report_rows(parse_json_value(content), expected)
    except (OSError, EvaluationBoundaryError) as exc:
        raise _UnusableReportError(f"software DOI reconciliation: cannot verify report: {exc}") from exc
    if not rows:
        msg = "report must contain DOI results"
        raise _UnusableReportError(f"software DOI reconciliation: {msg}")
    indexed = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("doi"), str) or type(row.get("line")) is not int or row["line"] < 1:
            msg = "report has an invalid DOI occurrence"
            raise _UnusableReportError(f"software DOI reconciliation: {msg}")
        key = (_bibliography_parser()["Doi"](row["doi"]).identity, row["line"])
        if key in indexed:
            msg = "report repeats a DOI occurrence"
            raise _UnusableReportError(f"software DOI reconciliation: {msg}")
        indexed[key] = row
    return indexed


def inspect_manual_doi_check(record: dict[str, Any], index: int, report_path: str) -> None:
    """Establish eligibility for a new canonical check without declaring readiness."""
    if record.get("record_type") != "validation" or record.get("status") != "failed":
        msg = "original evidence must remain a failed validator"
        raise _reject(msg)
    execution = _execution(record, index, "failed")
    _command_inputs(execution)
    rows = _report(record, execution, report_path)
    statuses = [row.get("status") for row in rows.values()]
    if any(status not in ("OK", "INSUFFICIENT_CONTEXT", "MISMATCH") for status in statuses) or all(status == "OK" for status in statuses):
        msg = "original report is not a completed DOI metadata check"
        raise _reject(msg)


def inspect_canonical_recheck(record: dict[str, Any], request: dict[str, Any], command: str, directory: str) -> None:
    """Limit source-preserving expansion to a canonical check of the same input."""
    inspect_manual_doi_check(record, request["execution_index"], request["original_report"])
    original, _cff = _command_inputs(_execution(record, request["execution_index"], "failed"))
    replacement, cff = _command_inputs({"command": command, "working_directory": directory})
    if replacement != original or cff is None:
        msg = "recheck must name the original Markdown input and --citation-cff"
        raise _reject(msg)


def _identity(value: str) -> str:
    """Normalize case and punctuation so titles and author names can be compared across records."""
    return re.sub(r"\W+", " ", value.casefold()).strip()


def _retained_input_bytes(reference: dict[str, Any]) -> bytes:
    """Decode the bytes that the checker retained for a given input."""
    encoded = reference.get("content_base64")
    if not isinstance(encoded, str):
        msg = "checker report lacks retained input bytes"
        raise _reject(msg)
    try:
        return base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise _reject(f"invalid retained input bytes: {exc}") from exc


def _captured_input_bytes(reference: dict[str, Any], path: Path, capture: ReviewSourceSnapshot) -> bytes:
    """Prove retained checker input against its captured path without reading today's file."""
    content = _retained_input_bytes(reference)
    relative = path.relative_to(capture.repository_root).as_posix()
    captured = dict(capture.repository_path_fingerprints).get(relative)
    if captured is None:
        msg = "checker input is absent from the captured source"
        raise _reject(msg)
    algorithm = GitPathIdentity.parse(captured).algorithm
    if captured not in {regular_file_fingerprint(relative, content, executable=executable, algorithm=algorithm) for executable in (False, True)}:
        msg = "retained input bytes do not match the captured source"
        raise _reject(msg)
    return content


def _reported_citation(canonical: dict[str, Any], cff: Path, content: bytes) -> SoftwareCitation:
    """Bind the report's canonical identity claims to the checker's interpretation of the CFF bytes."""
    try:
        citation_type = cast("type[SoftwareCitation]", _bibliography_parser()["SoftwareCitation"])
        citation = citation_type.from_bytes(cff, content)
    except ValueError as exc:
        raise _reject(f"invalid captured CFF bytes: {exc}") from exc
    if any(canonical.get(field) != value for field, value in citation.to_json_object().items()):
        msg = "canonical metadata differs from the captured CFF bytes"
        raise _reject(msg)
    return citation


def _redirected_output(command: str, directory: str) -> str | None:
    """Resolve the checker's supported terminal stdout redirect against the execution directory."""
    output = literal_stdout(command)[1] if ">" in command else None
    return str((Path(directory) / output).resolve()) if output is not None else None


def _matches_output(path: str, root: Path | None, output: str) -> bool:
    """Compare filesystem destinations without changing the keys of accepted evidence."""
    location = _artifact_location(path, root)
    return location is not None and location.resolve() == Path(output)


_SHELL_PIECE = r"""[^\s'"\\<>|;&()]|'[^']*'|"(?:[^"\\]|\\[\s\S])*"|\\[\s\S]"""


def _join_continued_word(word: str) -> str:
    """Remove escaped newlines in shell words and here-document delimiters."""
    if "\\\n" not in word:
        return word
    # Preserve single-quoted bytes and escaped pairs such as two backslashes.
    return "".join(part[0] if part[0].startswith("'") else re.sub(r"(\\.)|\\\n", r"\1", part[0]) for part in re.finditer(_SHELL_PIECE, word))


def _after_here_document(command: str, offset: int, marker: str, *, strip_tabs: bool, quoted: bool) -> int:
    """Unquoted bodies join backslash-newline pairs before matching a complete delimiter."""
    parts: list[str] = []
    while (end := command.find("\n", offset)) >= 0:
        line = command[offset:end]
        offset = end + 1
        if not quoted and (len(line) - len(line.rstrip("\\"))) % 2:
            parts.append(line[:-1])
            continue
        parts.append(line)
        logical = "".join(parts)
        if (logical.lstrip("\t") if strip_tabs else logical) == marker:
            return offset
        parts.clear()
    return len(command)


def _redirect_tokens(command: str) -> Iterator[tuple[str, bool]]:
    """Scan shell words and operators for preflight diagnostics, never for binding evidence."""
    # Keep quoted or escaped operators in their words. A pipeline's next
    # command owns its own redirects, and 2> and 2>&1 only redirect stderr.
    word = rf"(?:{_SHELL_PIECE})+"
    operator = r"[0-9]*(?:<<<|<[&>]?|>>?[&|]?)|&>>?|&&|\|\||[|;&()\n]"
    # Consume leading whitespace and continuations before taking a word.
    # They cannot become the delimiter even when the command is incomplete.
    here = rf"(?<!<)[0-9]*<<(?!<)(?P<strip>-?)(?:[ \t]|\\\n)*+(?P<marker>{word})"
    # The word branch consumes embedded hashes. Only a new word can start a comment.
    scanner = re.compile(rf"#[^\n]*|\\\n|{here}|(?P<operator>{operator})|{word}")
    command += "\n"
    pending: list[tuple[str, bool, bool]] = []
    offset = 0
    while token := scanner.search(command, offset):
        offset = token.end()
        if token[0].startswith("#") or token[0] == "\\\n":
            continue
        if token["marker"] is not None:
            raw = _join_continued_word(token["marker"])
            (marker,) = shlex.split(raw)
            pending.append((marker, bool(token["strip"]), raw != marker))
            continue
        value = _join_continued_word(token[0])
        yield value, token["operator"] is not None
        if value == "\n" and pending:
            # Bodies start after the complete command line, including any
            # redirects following the delimiter. Resume after the last body.
            for marker, strip_tabs, quoted in pending:
                offset = _after_here_document(command, offset, marker, strip_tabs=strip_tabs, quoted=quoted)
            pending.clear()


def _command_segments(command: str) -> Iterator[tuple[list[str], list[tuple[str, str]], str]]:
    """Separate shell words, redirects and command boundaries before removing quotes."""
    words: list[str] = []
    redirects: list[tuple[str, str]] = []
    for token, operator in _redirect_tokens(command):
        if not operator:
            if redirects and not redirects[-1][1]:
                redirects[-1] = (redirects[-1][0], token)
            elif not words and not redirects and token in {"if", "then", "elif", "else", "while", "until", "do"}:
                continue  # An unquoted control keyword introduces a command, not its executable.
            else:
                words.append(token)
        elif ">" in token or "<" in token:
            redirects.append((token, ""))
        else:
            yield words, redirects, token
            words = []
            redirects = []


def _after_directory_change(directory: Path | None, words: list[str]) -> Path | None:
    """Trust a literal cd target only on its success path. Never evaluate shell expansions."""
    executable = _diagnostic_executable(words)
    if not executable or executable[0] not in {"cd", "pushd", "popd"}:
        return directory
    # Parse the original words so only a plain cd can establish a known directory.
    try:
        command, *args = literal_command_words(" ".join(words))
    except ValueError:
        return None
    if args[:1] == ["--"]:
        args = args[1:]
    if command != "cd" or len(args) != 1 or not args[0] or args[0].startswith("-"):
        return None
    target = Path(args[0])
    if not target.is_absolute():
        # Only an explicit "." or ".." bypasses CDPATH for relative operands. Path drops "./".
        if directory is None or args[0].partition("/")[0] not in {".", ".."}:
            return None
        target = directory / target
    # Logical cd collapses ".." before the filesystem follows symlinks in a redirect.
    return Path(os.path.normpath(target))


def _redirect_directories(command: str, directory: str) -> Iterator[tuple[Path | None, list[tuple[str, str]]]]:
    """Keep cd's successful directory only within the same conditional chain and subshell."""
    current: Path | None = Path(directory)
    parents: list[Path | None] = [current]
    previous = ""
    for words, redirects, separator in _command_segments(command):
        yield current, redirects
        if not words and not redirects and separator == "\n" and previous in {"&&", "||", "|"}:
            continue
        changed = _after_directory_change(current, words)
        if previous == "||" and changed != current:
            changed = None  # A successful left operand skips this cd.
        current = changed
        if separator == "(":
            parents.append(current)
        elif separator == ")" and len(parents) > 1:
            current = parents.pop()
        elif separator != "&&" and current != parents[-1]:
            current = None  # A failed cd can rejoin the sequence here.
        previous = separator


def _literal_writes(command: str, directory: str) -> Iterator[Path | None]:
    """Resolve each output in the shell directory before executing the command."""
    for current, redirects in _redirect_directories(command, directory):
        for operator, value in redirects:
            if ">" not in operator or (operator.endswith("&") and (value.isdigit() or value == "-")):
                continue
            try:
                (path,) = literal_command_words(value)
            except ValueError:
                yield None  # An expansion can name a planned report.
                continue
            if Path(path).is_absolute():
                yield Path(path).resolve()
            else:
                yield (current / path).resolve() if current is not None else None


def _diagnostic_executable(words: list[str]) -> list[str]:
    """Look through shell builtins for diagnostics without accepting wrapped commands as evidence."""
    words = [shlex.split(word)[0] for word in words]
    options = {"exec": "a:cl", "command": "p", "builtin": ""}
    while words:
        if words[0] in options:
            try:
                _, words = getopt.getopt(words[1:], options[words[0]])
            except getopt.GetoptError:
                return []
        elif words[0] == "!" or re.match(r"[A-Za-z_]\w*=", words[0]):
            words = words[1:]
        else:
            break
    return words


def _checker_invocations(command: str) -> Iterator[tuple[list[str], bool]]:
    """Yield decoded checker arguments and whether that command redirects stdout, never an evidence path."""
    for words, redirects, _ in _command_segments(command):
        checker = _invoked_checker(_diagnostic_executable(words))
        if checker is not None:
            yield checker[0], any(operator.startswith((">", "1>", "&>")) for operator, _ in redirects)


def invokes_doi_checker(command: str) -> bool:
    """Recognize the same executable during compilation and delivery as during planning."""
    return next(_checker_invocations(command), None) is not None


def _doi_redirect_target(command: str, directory: str, *, require_redirect: bool) -> tuple[str | None, str | None]:
    """Return the bound stdout redirect target or a diagnostic error for a DOI JSON command."""
    redirected = next((stdout for args, stdout in _checker_invocations(command) if "--json" in args and (stdout or require_redirect)), None)
    if redirected is None:
        return None, None
    if not redirected:
        return None, (
            "DOI JSON has no bound stdout destination. Use a single terminal stdout redirect such as "
            "> /proof-store/references.json and declare that exact path in allowed_artifacts with kind: report."
        )
    try:
        _command_inputs({"command": command, "working_directory": directory})
        output = _redirected_output(command, directory)
    except ValueError:
        output = None
    if output is None:
        return None, (
            "Cannot bind DOI JSON output. Invoke validate_reference_dois.py directly or through Python or uv run. "
            "Use a single terminal stdout redirect to a literal path declared in allowed_artifacts with kind: report."
        )
    return output, None


def proposed_doi_command_error(command: str, directory: str) -> str | None:
    """Reject unplannable DOI JSON commands before a specialist seals a late requirement."""
    _, error = _doi_redirect_target(command, directory, require_redirect=True)
    return error


def _doi_output_error(command: str, directory: str, kinds: dict[str, str], root: Path | None, *, planned_outputs: set[Path] | None = None) -> str | None:
    """Diagnose a redirected JSON report without inferring evidence from its extension."""
    output, error = _doi_redirect_target(command, directory, require_redirect=planned_outputs is not None)
    if error is not None or output is None:
        return error
    matching = [kind for path, kind in kinds.items() if _matches_output(path, root, output)]
    if matching == ["report"]:
        if planned_outputs is not None:
            planned_outputs.add(Path(output))
        return None
    if len(matching) > 1:
        return f"DOI JSON output {output} matches multiple allowed artifacts. Declare one path with kind: report."
    declaration = f"kind: {matching[0]}" if matching else "no matching allowed artifact"
    return f"DOI JSON output {output} has {declaration}. Declare this exact path in allowed_artifacts with kind: report."


def _report_writers(units: Mapping[str, ValidationRequirement | ValidationUnit], destinations: set[Path]) -> dict[Path | None, list[str]]:
    """Count writes to each report and retain any whose destination cannot be proven."""
    writers: dict[Path | None, list[str]] = {path: [] for path in sorted(destinations)}
    writers[None] = []
    for node, unit in units.items():
        for command, directory in zip(unit.commands, unit.working_directories, strict=True):
            for path in _literal_writes(command, directory):
                if path in writers:
                    writers[path].append(node)
    return writers


def doi_output_blockers(units: Mapping[str, ValidationRequirement | ValidationUnit], repository_root: Path) -> dict[str, list[str]]:
    """Bind each report to one writer across the complete set of validation units."""
    reports: dict[str, set[Path]] = {}
    blockers: dict[str, list[str]] = {}
    for node, unit in units.items():
        kinds = {artifact.path: artifact.kind for artifact in unit.allowed_artifacts}
        reports[node] = set()
        blockers[node] = [
            f"{command}: {error}"
            for command, directory in zip(unit.commands, unit.working_directories, strict=True)
            if (error := _doi_output_error(command, directory, kinds, repository_root, planned_outputs=reports[node])) is not None
        ]
    destinations = {path for paths in reports.values() for path in paths}
    if not destinations:
        return blockers
    writers = _report_writers(units, destinations)
    for writer in sorted(set(writers.pop(None))):
        message = f"Cannot resolve a redirect in {writer}. Use a literal absolute path distinct from every DOI report."
        for node in {writer} | {owner for owner, paths in reports.items() if paths}:
            blockers[node].append(message)
    for path, nodes in writers.items():
        if len(nodes) > 1:
            owners = sorted(set(nodes))
            message = f"DOI JSON output {path} is shared by {', '.join(owners)}. Give each check a distinct path with kind: report."
            for node in owners:
                blockers[node].append(message)
    return blockers


def _canonical_report_path(record: dict[str, Any], execution: dict[str, Any]) -> str | None:
    """Return the sole matching report path after applying output redirection, or None if the match is absent or ambiguous."""
    candidates: list[str] = [
        artifact["path"] for artifact in record["artifacts"] if artifact["kind"] == "report" and artifact["path"] in execution.get("artifact_paths", [])
    ]
    try:
        output = _redirected_output(execution["command"], execution["working_directory"])
    except ValueError:
        return None  # No trustworthy destination. Delivery explains the required declaration.
    if output is not None:
        candidates = [path for path in candidates if _matches_output(path, _report_root(record), output)]
    return candidates[0] if len(candidates) == 1 else None


def _canonical_rows(record: dict[str, Any]) -> list[tuple[Path, dict[str, Any]]]:
    """Collect successful canonical software rows from usable CFF-backed checker reports."""
    rows = []
    for execution in record["executions"]:
        if execution["result"] not in {"passed", "failed"} or type(execution.get("exit_code")) is not int or execution["exit_code"] not in {0, 1}:
            continue
        try:
            _markdown, cff = _command_inputs(execution)
        except ValueError:
            continue  # Other validators do not supply canonical software evidence.
        if cff is None:
            continue
        report_path = _canonical_report_path(record, execution)
        if report_path is None:
            continue
        try:
            report_rows = _report(record, execution, report_path)
        except _UnusableReportError:
            continue  # Preserve completed execution evidence without granting reconciliation eligibility.
        for row in report_rows.values():
            canonical = row.get("canonical_software")
            if row.get("status") == "OK" and isinstance(canonical, dict):
                rows.append((cff, canonical))
    return rows


def captured_software_inputs(record: dict[str, Any], capture: dict[str, Any]) -> dict[str, str]:
    """Derive compact CFF bindings without discarding completed validation results."""
    rows = _canonical_rows(record)
    if not rows:
        return {}
    if [capture.get(key) for key in ("scope_fingerprint", "captured_worktree_fingerprint", "repository_state_fingerprint")] != record["observed_source_state"]:
        msg = "CFF capture differs from the validator's observed source state"
        raise _reject(msg)
    try:
        snapshot = source_snapshot(capture)
    except EvaluationBoundaryError as error:
        if error.kind == RejectionKind.MISSING_EVIDENCE:
            return {}
        raise
    bindings: dict[str, str] = {}
    unproven: set[str] = set()
    for cff, canonical in rows:
        try:
            content = _captured_input_bytes(canonical, cff, snapshot)
            bindings[str(cff)] = _reported_citation(canonical, cff, content).digest
        except ValueError:
            unproven.add(str(cff))
    return {path: digest for path, digest in bindings.items() if path not in unproven}


def captured_doi_inputs(record: dict[str, Any], capture: dict[str, Any]) -> dict[str, str]:
    """Bind retained bibliography bytes to the validator's immutable source capture."""
    if not any(invokes_doi_checker(execution.get("command", "")) for execution in record["executions"]):
        return {}
    snapshot = source_snapshot(capture)
    snapshot.verify()
    if list(snapshot.source_state) != record["observed_source_state"]:
        msg = "bibliography capture differs from observed source state"
        raise _reject(msg)
    bindings: dict[str, str] = {}
    for execution in record["executions"]:
        try:
            markdown, _cff = _command_inputs(execution)
            report_path = _canonical_report_path(record, execution)
            if report_path is None:
                continue
            rows = _report(record, execution, report_path)
            digest = _bibliography_digest(rows, markdown, snapshot)
            if digest is not None:
                bindings[str(markdown)] = digest
        except KeyError, TypeError, ValueError:
            continue  # Older and unrelated reports remain valid evidence, without reconciliation eligibility.
    return bindings


def _bibliography_digest(rows: dict[tuple[str, int], dict[str, Any]], markdown: Path, snapshot: ReviewSourceSnapshot) -> str | None:
    """Require every reported occurrence to carry the same captured Markdown bytes."""
    digest = None
    for row in rows.values():
        source = row.get("source", {})
        if not isinstance(source, dict) or source.get("path") != str(markdown):
            msg = "report source differs from executed Markdown input"
            raise _reject(msg)
        digest = digest_bytes(_captured_input_bytes(source, markdown, snapshot))
        if source.get("digest") != digest:
            msg = "bibliography digest differs from retained bytes"
            raise _reject(msg)
    return digest


def _canonical_match(row: dict[str, Any], cff: Path, captured_inputs: dict[str, str]) -> None:
    """Verify the software identity against the captured CFF and the DOI resolver's metadata."""
    canonical = row.get("canonical_software")
    if not isinstance(canonical, dict) or canonical.get("path") != str(cff):
        msg = "canonical identity does not name the executed CITATION.cff"
        raise _reject(msg)
    digest = canonical.get("digest")
    if not isinstance(digest, str) or SHA256_DIGEST_RE.fullmatch(digest) is None:
        msg = "canonical metadata has no content digest"
        raise _reject(msg)
    if digest != captured_inputs.get(str(cff)):
        msg = "canonical metadata digest does not match captured CFF bytes"
        raise _reject(msg)
    citation = _reported_citation(canonical, cff, _retained_input_bytes(canonical))
    parser = _bibliography_parser()
    if parser["Doi"](row["doi"]).identity != citation.doi.identity:
        msg = "canonical doi does not match resolved identity"
        raise _reject(msg)
    title, resolved = row.get("resolved_title"), row.get("resolved_authors")
    if not isinstance(title, str) or parser["identity_text"](title) != parser["identity_text"](citation.title) or row.get("resolved_year") != citation.year:
        msg = "canonical title or year does not match resolved identity"
        raise _reject(msg)
    if not isinstance(resolved, list) or not resolved:
        msg = "canonical or resolved authors are missing"
        raise _reject(msg)
    if any(not isinstance(name, str) for name in resolved):
        msg = "invalid canonical or resolved author"
        raise _reject(msg)
    if not citation.matches_authors(resolved):
        msg = "canonical authors do not match resolved identity"
        raise _reject(msg)


def _reconcile_reports(original: dict[str, Any], verified: dict[str, Any], check: dict[str, Any]) -> None:  # noqa: C901
    """Compare the failed report with its canonical recheck and reject changes in source or resolved identity."""
    old_execution = _execution(original, check["execution_index"], "failed")
    new_execution = _execution(verified, check["verification_execution_index"], "passed")
    old_input, _old_cff = _command_inputs(old_execution)
    new_input, cff = _command_inputs(new_execution)
    if old_input != new_input or cff is None:
        msg = "canonical check must use the original Markdown input and explicit CITATION.cff"
        raise _reject(msg)
    old_rows = _report(original, old_execution, check["original_report"], markdown=old_input)
    new_rows = _report(verified, new_execution, check["verification_report"], markdown=new_input)
    if old_rows.keys() != new_rows.keys():
        msg = "canonical check must cover exactly the original DOI occurrences"
        raise _reject(msg)
    canonical_digest = None
    for key, old in old_rows.items():
        new = new_rows[key]
        if new.get("status") != "OK":
            msg = "canonical check has unresolved DOI results"
            raise _reject(msg)
        source = new.get("source", {})
        if (
            not isinstance(source, dict)
            or source.get("path") != str(new_input)
            or not isinstance(digest := source.get("digest"), str)
            or SHA256_DIGEST_RE.fullmatch(digest) is None
        ):
            msg = "canonical report lacks a bound Markdown source"
            raise _reject(msg)
        if any(old["source"].get(field) != source.get(field) for field in ("path", "digest")):
            msg = "Markdown source changed between checks"
            raise _reject(msg)
        fields = ("resolved_title", "resolved_year", "resolved_authors", "resolved_container")
        if any(old.get(field) != new.get(field) for field in fields):
            msg = "resolved metadata changed between checks; inspect the new identity"
            raise _reject(msg)
        if old.get("status") == "OK":
            continue
        if old.get("status") not in {"INSUFFICIENT_CONTEXT", "MISMATCH"} or new.get("local_status") != "INSUFFICIENT_CONTEXT":
            msg = "contradictory local bibliographic claims cannot be reconciled"
            raise _reject(msg)
        _canonical_match(new, cff, verified.get("captured_software_inputs", {}))
        digest = new["canonical_software"]["digest"]
        if canonical_digest is not None and digest != canonical_digest:
            msg = "canonical metadata digest differs between reconciled rows"
            raise _reject(msg)
        canonical_digest = digest


def validate_software_doi_resolution(resolution: dict[str, Any], original: dict[str, Any], records: dict[str, dict[str, Any]]) -> None:
    """Bind every failed command to independent passing canonical evidence."""
    if original["status"] != "failed":
        msg = "only a failed validator can carry this resolution"
        raise _reject(msg)
    failed = {index for index, execution in enumerate(original["executions"]) if execution["result"] == "failed"}
    checks = resolution["checks"]
    covered = [check["execution_index"] for check in checks]
    if not failed or len(covered) != len(set(covered)) or set(covered) != failed:
        msg = "reconcile every failed execution exactly once"
        raise _reject(msg)
    if any(execution["result"] not in {"passed", "failed"} for execution in original["executions"]):
        msg = "unexecuted commands still block readiness"
        raise _reject(msg)
    for check in checks:
        verified = records.get(check["verification_evidence_id"])
        if verified is None or verified.get("record_type") != "validation" or verified["status"] != "passed":
            msg = "verification must reference a passing predecessor validator"
            raise _reject(msg)
        source = original.get("observed_source_state")
        if not source or verified.get("observed_source_state") != source:
            msg = "verification must use the same captured source state"
            raise _reject(msg)
        inspect_manual_doi_check(original, check["execution_index"], check["original_report"])
        _reconcile_reports(original, verified, check)


def _match_score(row: dict[str, Any], field: str) -> float:
    """Read a numeric match score in the closed unit interval and reject booleans or missing values."""
    score = row.get(field)
    if not isinstance(score, int | float) or isinstance(score, bool) or not 0 <= score <= 1:
        msg = f"{field} must be a number between 0 and 1"
        raise _reject(msg)
    return float(score)


def _verify_primary(row: dict[str, Any], occurrence: dict[str, Any]) -> None:
    """Verify the primary record and apply the disposition for this resolver defect."""
    authors = row.get("resolved_authors")
    if (
        not isinstance(row.get("resolved_title"), str)
        or not isinstance(authors, list)
        or any(not isinstance(name, str) or not name.strip() for name in authors)
        or not isinstance(row.get("resolved_container"), str | None)
    ):
        msg = "primary evidence requires a recorded resolver identity"
        raise _reject(msg)
    primary = occurrence["primary_record"]
    authorities = {"year": {"publisher", "journal-archive"}, "family-name": {"publisher", "author"}, "issuer-year": {"standards-body"}, "title": {"publisher"}}
    require_schema_definition(primary["url"], SYNTHESIS_SCHEMA, "primarySourceUrl")
    if primary["authority"] not in authorities.get(occurrence["field"], set()):
        msg = "primary evidence requires an authority appropriate to the disputed field"
        raise _reject(msg)
    date.fromisoformat(primary["retrieved_on"])
    doi = _bibliography_parser()["Doi"]
    reported = doi(row["doi"])
    # Retained primary records can contain the exact resolver spelling copied from the report.
    primary_name = reported.name if primary["doi"] == reported.value else primary["doi"]
    if doi.parse(primary_name).identity != reported.identity or (
        occurrence["field"] != "title" and _identity(primary["title"]) != _identity(row["resolved_title"])
    ):
        msg = "primary evidence identifies a different DOI or title"
        raise _reject(msg)
    _primary_excerpt(primary, row=row, field=occurrence["field"])
    if not occurrence["reviewer"].strip() or not occurrence["reason"].strip():
        msg = "scholarly disagreement requires an explicit reviewer disposition"
        raise _reject(msg)
    if occurrence["field"] != "year":
        _verify_primary_author(row, occurrence)
        return
    if not _year_only(row) or _match_score(row, "title_score") < 0.8 or _match_score(row, "author_score") != 1.0:
        msg = "scholarly resolution requires a year-only disagreement with matching title and authors"
        raise _reject(msg)
    # The resolver reports family names, which can repeat for distinct coauthors.
    if occurrence["disposition"] != "retain-local-publication-year" or sorted(map(_identity, primary["authors"])) != sorted(map(_identity, authors)):
        msg = "primary evidence identifies different authors or disposition"
        raise _reject(msg)
    _publication_disagreement(row, occurrence, primary["publication_year"])


def _after_citation_venue(text: str, container: str) -> str:
    """Skip a matching venue, including dotted abbreviations and omitted connecting words."""
    offset = 0
    for word in _identity(html.unescape(container)).split():
        local = re.match(r"[\W_]*(\w+)(\.?)", text[offset:])
        if local and (word == local[1].casefold() or (local[2] and word.startswith(local[1].casefold()))):
            offset += local.end()
        elif word not in {"and", "for", "in", "of", "on", "the"}:
            return text
    return text[offset:]


def _deposited_typo(deposited: str, title: str) -> bool:
    """Limit a manual correction to one similar word in an otherwise matching title."""

    def words(value: str) -> list[str]:
        compact = re.sub(r"\b(?:[A-Za-z]\.){2,}", lambda match: match[0].replace(".", ""), value)
        return _identity(compact).split()

    before, after = words(deposited), words(title)
    if len(before) != len(after) or len(before) < 5:
        return False
    differences = [(a, b) for a, b in zip(before, after, strict=True) if a != b]
    if len(differences) != 1:
        return False
    old, new = differences[0]
    return max(len(old), len(new)) <= 128 and new.isalpha() and SequenceMatcher(None, old, new).ratio() >= 0.75


def _title_disposition(row: dict[str, Any], occurrence: dict[str, Any], author: str) -> bool:
    """Require a single explicit family-first author, matching publisher byline and unambiguous date."""
    primary = occurrence["primary_record"]
    year = primary["publication_year"]
    byline = re.fullmatch(r"([^\W\d_]+(?:[ \t]+[^\W\d_]+)*),\s*([^\W\d_]+)", author)
    if byline is None:
        return False
    local_family = _identity(byline[1])
    if re.search(r"\b(?:and|et al)\b", local_family) or list(map(_identity, row["resolved_authors"])) != [local_family]:
        return False
    given, _, family = _identity(primary["authors"][0]).partition(" ")
    local = _identity(byline[2])
    return bool(
        len(given) > 1
        and given.isalpha()
        and family == local_family
        and (local == given or (len(local) == 1 and given.startswith(local)))
        and occurrence["disposition"] == "retain-local-title"
        and occurrence["resolver_value"] == row["resolved_title"]
        and row["status"] == "INSUFFICIENT_CONTEXT"
        and row.get("mismatched_fields") == []
        and row.get("author_score", False) is None
        and row.get("resolved_year") == year
        and row["local_years"] == [year]
        and _deposited_typo(row["resolved_title"], primary["title"])
    )


def _verify_primary_author(row: dict[str, Any], occurrence: dict[str, Any]) -> None:
    """Corroborate the author position and title against the captured bibliography."""
    primary = occurrence["primary_record"]
    claims = re.sub(r'<a\s+name="[^"]*"></a>', "", row["local_claims"], flags=re.IGNORECASE)
    claims = re.sub(r"^\s*(?:[-*]|[0-9]+[.)])\s*", "", claims).strip()
    year = primary["publication_year"]
    citation = re.match(r'^([^"“]+?)\.\s*(?:"([^"]+)"|“([^”]+)”)', claims)
    publication_text = claims[citation.end() :].strip().partition(" DOI")[0] if citation else ""
    if container := row.get("resolved_container"):
        publication_text = _after_citation_venue(publication_text, container)
    publication_clause = re.split(r"\.\s+(?=[^\W\d_])", publication_text, maxsplit=1)[0]
    publication = re.search(r"(?:,\s*(\d{4})|\((\d{4})\))(?=[.,:;]|$)", publication_clause)
    if (
        len(primary["authors"]) != 1
        or publication is None
        or year not in publication.groups()
        or _match_score(row, "title_score") < (0.6 if occurrence["field"] == "title" else 0.8)
        or citation is None
        or _identity(citation[2] or citation[3]) != _identity(primary["title"])
        or year not in row["local_years"]
        or "resolver_field" in occurrence
    ):
        msg = "primary author disposition requires the same local title and publication year"
        raise _reject(msg)
    author, name = citation[1], primary["authors"][0]
    if occurrence["field"] == "title":
        supported = _title_disposition(row, occurrence, author)
    elif occurrence["field"] == "family-name":
        family, separator, given = author.partition(",")
        deposited = row.get("resolved_authors")
        supported = (
            occurrence["disposition"] == "retain-local-family-name"
            and row["status"] == "MISMATCH"
            and row.get("mismatched_fields") == ["authors"]
            and _match_score(row, "author_score") == 0
            and row["resolved_year"] == year
            and separator
            and given.strip()
            and family.strip()
            and _identity(given + " " + family) == _identity(name)
            and deposited == [occurrence["resolver_value"]]
            and _identity(name).endswith(" " + _identity(deposited[0]))
            and _identity(deposited[0]).endswith(" " + _identity(family))
        )
    else:
        supported = (
            occurrence["disposition"] == "retain-local-issuer-year"
            and occurrence["resolver_value"] is None
            and row["status"] == "INSUFFICIENT_CONTEXT"
            and row.get("mismatched_fields") == []
            and row.get("resolved_year", False) is None
            and row.get("resolved_authors") == []
            and row.get("author_score", False) is None
            and _identity(author) == _identity(name)
        )
    if not supported:
        msg = "primary author disposition differs from the captured citation or resolver defect"
        raise _reject(msg)


def _resolver_date(row: dict[str, Any], occurrence: dict[str, Any]) -> object:
    """Read the particular resolver date named by the disposition."""
    field = occurrence.get("resolver_field", "resolved_year")
    if field == "resolved_year":
        return row.get("resolved_year")
    provenance = row.get("date_provenance", {})
    return provenance.get(field) if isinstance(provenance, dict) else None


def _publication_disagreement(row: dict[str, Any], occurrence: dict[str, Any], year: str) -> None:
    """Identify the particular resolver date when publication date fields conflict."""
    resolver = _resolver_date(row, occurrence)
    if (
        not isinstance(resolver, str)
        or not re.fullmatch(r"[1-9][0-9]{3}", resolver)
        or _bibliography_parser()["publication_years"](row["local_claims"], row["doi"], exclude_title=row["resolved_title"]) != (year,)
        or occurrence["field"] != "year"
        or occurrence["resolver_value"] != resolver
        or resolver == year
    ):
        msg = "publication-year disposition differs from the exact local/resolver disagreement"
        raise _reject(msg)


def _contains_excerpt(text: str, excerpt: str) -> bool:
    """Match a retained passage without cutting a printed DOI at either edge."""
    parser = _bibliography_parser()
    spans = [(match.start(), match.start() + len(parser["trim_prose_doi"](match.group()))) for match in parser["DISPLAYED_DOI"].finditer(text)]
    return any(
        all(not (start < passage.start() < end or start < passage.end() < end) for start, end in spans) for passage in re.finditer(re.escape(excerpt), text)
    )


class _PrimaryListings(HTMLParser):
    """Keep evidence from adjacent publisher entries in separate passages."""

    _entries = frozenset({"article", "li", "tr"})
    _containers = frozenset({"ul", "ol", "menu", "table", "thead", "tbody", "tfoot"})

    def __init__(self) -> None:
        super().__init__()
        self.passages: list[list[str]] = [[]]
        self.open_elements: list[str] = []

    @property
    def _in_entry(self) -> bool:
        return not self._entries.isdisjoint(self.open_elements)

    def _close_element(self, tag: str) -> bool:
        """Close the matching element and any entries whose end tags were omitted."""
        for index in reversed(range(len(self.open_elements))):
            if self.open_elements[index] == tag:
                ended_entry = not self._entries.isdisjoint(self.open_elements[index:])
                del self.open_elements[index:]
                return ended_entry
        return tag in self._entries  # A stray entry end tag still separates listings.

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Begin a passage at each listing entry and keep nested blocks within it."""
        if tag in self._entries:
            if tag in {"li", "tr"} and self.open_elements and self.open_elements[-1] == tag:
                self.open_elements.pop()
            self.open_elements.append(tag)
            self.passages.append([])
        elif tag in {"div", "p", "section", "h1", "h2", "h3", "h4", "h5", "h6"} and not self._in_entry:
            self.passages.append([])
        else:
            if tag in self._containers:
                self.open_elements.append(tag)
            self.passages[-1].append(" ")

    @override
    def handle_endtag(self, tag: str) -> None:
        """Separate adjacent entries even when the publisher omitted an end tag."""
        entry_ended = (tag in self._entries or tag in self._containers) and self._close_element(tag)
        if entry_ended or (tag in {"div", "p", "section"} and not self._in_entry):
            self.passages.append([])
        else:
            self.passages[-1].append(" ")

    @override
    def handle_data(self, data: str) -> None:
        """Collapse whitespace within listing entries and retain other text as supplied."""
        self.passages[-1].append(re.sub(r"\s+", " ", data) if self._in_entry else data)


def _retained_excerpt(record: dict[str, Any]) -> str:
    """Read the bound primary text and preserve identifier punctuation when matching the excerpt."""
    path = Path(record["path"])
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        msg = "primary evidence must be an absolute regular file"
        raise _reject(msg)
    content = path.read_bytes()
    if digest_bytes(content) != record["digest"]:
        msg = "primary evidence bytes changed"
        raise _reject(msg)
    listings = _PrimaryListings()
    listings.feed(content.decode("utf-8"))
    listings.close()
    raw_excerpt: object = record["excerpt"]
    if not isinstance(raw_excerpt, str):
        msg = "primary excerpt must be text"
        raise _reject(msg)
    excerpt = " ".join(raw_excerpt.split())
    paragraphs = (paragraph for passage in listings.passages for paragraph in re.split(r"\r?\n[^\S\n]*\n", "".join(passage)))
    if not excerpt or not any(_contains_excerpt(" ".join(paragraph.split()), excerpt) for paragraph in paragraphs):
        msg = "primary excerpt is absent from retained evidence"
        raise _reject(msg)
    return excerpt


def _printed_dois(excerpt: str) -> set[str]:
    """Compare complete printed identifiers with the bibliography checker's DOI rules."""
    parser = _bibliography_parser()
    return {parser["Doi"].parse(parser["trim_prose_doi"](match.group())).identity for match, _doi in parser["displayed_dois"](excerpt)}


def _standard_editions(text: str, *, require_std: bool = False) -> set[str]:
    """Retain each complete IEEE designation, including dotted substandard numbers."""
    normalized = text.replace("\u2010", "-").replace("\u2011", "-")
    editions = re.finditer(r"\bIEEE\s+(?:(Std\.?)\s+)?(\d+(?:\.\d+)*-\d{4})(?![\w-]|\.\d)", normalized, re.IGNORECASE)
    return {edition[2] for edition in editions if not require_std or edition[1]}


def _issuer_anchor(row: dict[str, Any], primary: dict[str, Any], excerpt: str, printed: set[str], expected: str) -> bool:
    """Bind the cited edition to a primary designation and independently to the cited DOI."""
    year = primary["publication_year"]
    local = {edition for edition in _standard_editions(row["local_claims"], require_std=True) if edition.endswith("-" + year)}
    editions = _standard_editions(excerpt)
    if len(local) != 1 or local != editions:
        return False
    if printed:
        return printed == {expected}
    crossref = primary.get("edition_record")
    if not crossref or crossref.get("authority") not in {"standards-body", "publisher"}:
        return False
    require_schema_definition(crossref["url"], SYNTHESIS_SCHEMA, "primarySourceUrl")
    citation = _retained_excerpt(crossref)
    return _printed_dois(citation) == {expected} and _standard_editions(citation) == local


def _primary_identity_anchor(row: dict[str, Any], primary: dict[str, Any], field: str, excerpt: str) -> bool:
    """Link the retained primary listing to the resolved identifier."""
    printed = _printed_dois(excerpt)
    expected = _bibliography_parser()["Doi"](row["doi"]).identity
    if field == "issuer-year":
        return _issuer_anchor(row, primary, excerpt, printed, expected)
    if printed:
        return printed == {expected}
    if field == "family-name" and (venue := row.get("resolved_container")):
        anchor = f" {_identity(html.unescape(venue))} "
        return anchor in f" {_identity(excerpt)} " and anchor in f" {_identity(row['local_claims'])} "
    return False


def _article_publication_years(text: str, title: re.Pattern[str], venue: str, month: str) -> set[str]:
    """Collect issue years after each occurrence of the title followed by its venue and article number."""
    article_date = re.compile(rf"\s*,?\s*\d+,\s*\d+,\s*Article\s+\d+\s*\(\s*{month}\.?\s+([12]\d{{3}})\s*\)", re.IGNORECASE)
    years: set[str] = set()
    for match in title.finditer(text):
        citation = text[match.end() :]
        details = _after_citation_venue(citation, venue)
        if details != citation and (date_match := article_date.match(details)):
            years.add(date_match[1])
    return years


def _proceedings_byline(byline: str, authors: list[str]) -> bool:
    """Match the entire archive byline in publication order."""
    parts = re.split(r"(\s*,\s*(?:and\s+)?|\s+(?:and|&)\s+)", byline, flags=re.IGNORECASE)
    names, separators = parts[::2], parts[1::2]
    # A family/given pair needs a comma. Conjunctions separate coauthors.
    if (
        len(names) == 2 * len(authors)
        and all(separator.strip() == "," for separator in separators[::2])
        and all(re.fullmatch(r"[^\W\d_]+(?:[.' -]+[^\W\d_]+)*\.?", name) for name in names[1::2])
    ):
        names = names[::2]
    return list(map(_identity, names)) == list(map(_identity, authors))


def _after_proceedings(prefix: str, following: str) -> str:
    """Remove one previous proceedings clause, without searching inside the next byline for a known surname."""
    clause = prefix.lstrip("., \t")
    if not re.match(r"(?:In\s*:|Proceedings\b)", clause, re.IGNORECASE):
        return clause
    if boundary := re.search(r"[;|•]|\bDOI\b:?|\s{2,}", clause, re.IGNORECASE):
        return clause[boundary.end() :].strip()
    # Compare the two venue clauses before splitting at a full stop. This
    # keeps abbreviations in the venue and initials in the following byline.
    venue = following.lstrip("., \t")
    stops = [stop.end() for stop in re.finditer(r"\.+(?=\s)", clause)]
    for end in reversed(stops):
        if venue.startswith(clause[:end]):
            return clause[end:].strip()
    return clause[stops[0] :].strip() if stops else clause


def _proceedings_years(text: str, title: re.Pattern[str], authors: list[str]) -> set[str]:
    """Collect each archive date immediately between the complete byline and the proceedings title."""
    years: set[str] = set()
    if not authors:
        return years
    start = 0
    for match in title.finditer(text):
        prefix = text[start : match.start()]
        repeated = start > 0
        start = match.end()
        if not re.match(r"\s*[.,]?\s*(?:In\s*:|Proceedings\b)", text[start:], re.IGNORECASE):
            continue
        date_slot = re.search(r"\s+\(([12]\d{3})\)\s*$", prefix)
        if date_slot is None:
            continue
        byline = prefix[: date_slot.start()].strip()
        if _proceedings_byline(_after_proceedings(byline, text[start:]) if repeated else byline, authors):
            years.add(date_slot[1])
    return years


def _citation_dates(text: str, primary: dict[str, Any], venue: str | None, month: str) -> tuple[str, set[str]]:
    """Read dates tied to a title before masking title and authors for the remaining date checks."""
    print_years: set[str] = set()
    for fact in (primary["title"], *primary["authors"]):
        words = r"\W+".join(map(re.escape, _identity(fact).split()))
        if words:
            pattern = re.compile(rf"(?<!\w){words}(?!\w)", re.IGNORECASE)
            if fact == primary["title"]:
                if venue is not None:
                    print_years.update(_article_publication_years(text, pattern, venue, month))
                if primary.get("authority") == "journal-archive":
                    print_years.update(_proceedings_years(text, pattern, primary["authors"]))
            text = pattern.sub(" ", text)
    issue = rf"\bVolume\s+\d+\s*•\s*Issue\s+\d+\s*•\s*{month}\.?\s+([12]\d{{3}})\b(?!\s*[-\u2013\u2014]\s*\d)"
    print_years.update(re.findall(issue, text, re.IGNORECASE))
    print_years.update(re.findall(r"\b(?:volume|vol\.?|tome)\s+\d+\s*\(\s*([12]\d{3})\s*\)", text, re.IGNORECASE))
    if venue is not None and (name := _identity(html.unescape(venue))):
        journal = r"\W+".join(map(re.escape, name.split()))
        # A comma introduces the date. Numbers in a page range alone cannot supply it.
        details = r"(?:[\s,.:()\d\u2013\u2014-]|\b(?:vol(?:ume)?|no|issue|pp|pages)\b)*?"
        date_slot = rf"(?:\s*,\s*|{details},\s*{month}\.?\s+)"
        print_years.update(re.findall(rf"\b{journal}\b{date_slot}([12]\d{{3}})\b(?!\s*[-\u2013\u2014]\s*\d)", text, re.IGNORECASE))
    return text, print_years


def _primary_publication_year(excerpt: str, primary: dict[str, Any], venue: str | None, *, require_label: bool = False) -> bool:
    """Read a publication date or a venue's bibliographic date outside identity fields."""
    year = primary["publication_year"]
    month = (
        r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?"
        r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    )
    text, print_years = _citation_dates(_bibliography_parser()["DISPLAYED_DOI"].sub(" ", excerpt), primary, venue, month)
    date_pattern = rf"(?:(?:\d{{1,2}} )?{month} (?:\d{{1,2}} )?)?([12]\d{{3}})\b"
    label = r"(published(?: online| in print)?|publication (?:date|year)|(?:date|year) of publication|date published|datepublished|issued)"
    labelled = re.findall(rf"\b{label}(?: on| in)? {date_pattern}", _identity(text))
    if require_label:
        years_by_kind: dict[str, set[str]] = {}
        for statement, value in labelled:
            kind = statement if statement in {"published online", "published in print", "issued"} else "publication"
            years_by_kind.setdefault(kind, set()).add(value)
        return {year} in years_by_kind.values()
    # An online publication can postdate print. Neither can resolve conflicting dates.
    online = {value for statement, value in labelled if statement == "published online"}
    print_years.update(value for statement, value in labelled if statement != "published online")
    return len(print_years) <= 1 and len(online) <= 1 and year in print_years | online


def _primary_excerpt(primary: dict[str, Any], *, row: dict[str, Any], field: str) -> None:
    """Check the reviewer's extracted facts against retained primary evidence."""
    excerpt = _retained_excerpt(primary)
    normalized = f" {_identity(excerpt)} "
    if not _primary_identity_anchor(row, primary, field, excerpt):
        missing = "DOI"
    elif f" {_identity(primary['title'])} " not in normalized:
        missing = "title"
    elif not all(f" {_identity(value)} " in normalized for value in primary["authors"]):
        missing = "authors"
    elif not _primary_publication_year(excerpt, primary, row.get("resolved_container"), require_label=field == "issuer-year"):
        missing = "publication year"
    else:
        return
    msg = f"primary excerpt does not support {missing} for {row['doi']}"
    raise _reject(msg)


def _source_row(row: dict[str, Any], markdown: Path, original: dict[str, Any]) -> dict[str, Any]:
    """Verify the reported DOI at its captured bibliography line and recover the publication years from that entry."""
    source = row.get("source", {})
    if not isinstance(source, dict):
        msg = "scholarly report has an invalid bibliography source"
        raise _reject(msg)
    if source.get("path") != str(markdown) or source.get("digest") != original.get("captured_doi_inputs", {}).get(str(markdown)):
        msg = "scholarly report is not bound to captured bibliography bytes"
        raise _reject(msg)
    content = _retained_input_bytes(source)
    if digest_bytes(content) != source["digest"]:
        msg = "retained bibliography bytes changed"
        raise _reject(msg)
    lines = content.decode("utf-8").splitlines()
    index = row["line"] - 1
    parser = _bibliography_parser()
    parsed = parser["reference_definitions"](lines)
    occurrences = next((dois for line, dois in parser["doi_occurrences"](lines, parsed) if line == index), ())
    if parser["Doi"](row["doi"]).identity not in {doi.identity for doi in occurrences}:
        msg = "DOI occurrence is absent from captured bibliography line"
        raise _reject(msg)
    entry = parser["collect_claims"](lines, index, parsed)
    years = list(parser["publication_years"](entry, row["doi"]))
    if "local_years" in row and row["local_years"] != years:
        msg = "local publication year differs from captured bibliography context"
        raise _reject(msg)
    return {**row, "local_years": years, "local_claims": entry}


def _year_only(row: dict[str, Any]) -> bool:
    """Identify year-only discrepancies from the checker's structured fields."""
    return bool(row.get("status") == "MISMATCH" and row.get("mismatched_fields") == ["year"])


def _scholarly_occurrences(check: dict[str, Any]) -> dict[tuple[str, int], dict[str, Any]]:
    """Index dispositions by the same DOI identity and source line as the report."""
    occurrences = {(_bibliography_parser()["Doi"](item["doi"]).identity, item["line"]): item for item in check["occurrences"]}
    if len(occurrences) != len(check["occurrences"]):
        msg = "scholarly resolution repeats an occurrence"
        raise _reject(msg)
    return occurrences


def validate_scholarly_doi_resolution(resolution: dict[str, Any], original: dict[str, Any], records: dict[str, dict[str, Any]]) -> None:
    """Resolve primary-supported scholarly discrepancies alongside optional software rows."""
    failed = {index for index, execution in enumerate(original["executions"]) if execution["result"] == "failed"}
    covered = [check["execution_index"] for check in resolution["checks"]]
    if original["status"] != "failed" or not failed or len(covered) != len(set(covered)) or set(covered) != failed:
        msg = "scholarly resolution must cover every failed execution exactly once"
        raise _reject(msg)
    if any(execution["result"] not in {"passed", "failed"} for execution in original["executions"]):
        msg = "unexecuted commands still block scholarly readiness"
        raise _reject(msg)
    for check in resolution["checks"]:
        inspect_manual_doi_check(original, check["execution_index"], check["original_report"])
        execution = _execution(original, check["execution_index"], "failed")
        markdown, _cff = _command_inputs(execution)
        rows = _report(original, execution, check["original_report"], markdown=markdown)
        occurrences = _scholarly_occurrences(check)
        scholarly = set(occurrences)
        if not scholarly or not scholarly <= rows.keys():
            msg = "supply scholarly DOI and line occurrences present in the original report"
            raise _reject(msg)
        if any(_year_only(row) and key not in scholarly for key, row in rows.items()):
            msg = "missing a required year-only DOI occurrence from the original report"
            raise _reject(msg)
        for key in scholarly:
            checked = _source_row(rows[key], markdown, original)
            _verify_primary(checked, occurrences[key])
        software = {key for key, row in rows.items() if row.get("status") != "OK"} - scholarly
        verification = check.get("software_verification")
        if not software and verification is None:
            continue
        if verification is None:
            msg = "unresolved non-scholarly DOI occurrences still block readiness"
            raise _reject(msg)
        _scholarly_software_followup(verification, original, records.get(verification["evidence_id"]), markdown, rows, occurrences=occurrences)


def _partial_dispositions(original: dict[str, Any], index: int, path: str, check: dict[str, Any] | None) -> dict[str, Any]:
    """Diagnose individual occurrences without granting validator-wide reconciliation."""
    execution = _execution(original, index, "failed")
    markdown, _cff = _command_inputs(execution)
    rows = _report(original, execution, path, markdown=markdown)
    try:
        occurrences = _scholarly_occurrences(check) if check is not None else {}
    except ValueError:
        occurrences = {}  # A repeated identity cannot establish an unambiguous disposition.
    accepted, unresolved = [], []
    for key, row in rows.items():
        if row.get("status") == "OK":
            continue
        if key in occurrences:
            try:
                _verify_primary(_source_row(row, markdown, original), occurrences[key])
                accepted.append(occurrences[key])
                continue
            except KeyError, OSError, TypeError, ValueError:
                pass  # The complete resolution already supplies the blocking diagnostic.
        unresolved.append({field: row.get(field) for field in ("doi", "line", "status", "mismatched_fields")})
    return {"accepted_dispositions": accepted, "unresolved_occurrences": unresolved}


def _delivery_doi_checks(original: dict[str, Any], checks: list[dict[str, Any]], *, reconciled: bool) -> list[dict[str, Any]]:
    """Discover failed DOI reports from the execution, independently of the submitted coverage."""
    results = []
    digests = {artifact["path"]: artifact["artifact_digest"] for artifact in original["artifacts"]}
    for index, execution in enumerate(original["executions"]):
        if execution["result"] != "failed" or not invokes_doi_checker(execution["command"]):
            continue
        result = {"execution_index": index, "exit_code": execution["exit_code"]}
        try:
            path = _canonical_report_path(original, execution)
            if path is None:
                kinds = {artifact["path"]: artifact["kind"] for artifact in original["artifacts"]}
                msg = _doi_output_error(execution["command"], execution["working_directory"], kinds, _report_root(original))
                msg = msg or "no unambiguous DOI report for the failed execution"
                raise ValueError(msg)
            result["original_report"] = path
            result["report_digest"] = digests[path]
            matches = [check for check in checks if check["execution_index"] == index]
            check = matches[0] if len(matches) == 1 and matches[0]["original_report"] == path else None
            if reconciled:
                if check is None:
                    msg = "scholarly resolution must name the executed DOI report"
                    raise ValueError(msg)
                result.update(accepted_dispositions=check["occurrences"], unresolved_occurrences=[])
                if "software_verification" in check:
                    result["software_verification"] = check["software_verification"]
            else:
                result.update(_partial_dispositions(original, index, path, check))
        except (KeyError, OSError, TypeError, ValueError) as error:
            if reconciled:
                raise
            result["error"] = str(error).removeprefix(_SOFTWARE_PREFIX)
        results.append(result)
    return results


def delivery_doi_review(original: dict[str, Any], resolution: dict[str, Any] | None, records: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Only the full synthesis verifier can discharge a failed local DOI check."""
    review = {"evidence_id": original["evidence_id"], "artifact_digest": original["artifact_digest"], "reconciled": False}
    checks = []
    if resolution is not None:
        checks = resolution["checks"]
        review["reason"] = resolution["reason"]
        try:
            if original.get("failure_kind", "source") != "source" or not resolution["reason"].strip():
                msg = "requires a completed source check and a reviewer rationale"
                raise ValueError(msg)
            validate_scholarly_doi_resolution(resolution, original, records)
            return {**review, "reconciled": True, "checks": _delivery_doi_checks(original, checks, reconciled=True)}
        except (KeyError, OSError, TypeError, ValueError) as error:
            review["error"] = str(error).removeprefix(_SOFTWARE_PREFIX)
    return {**review, "checks": _delivery_doi_checks(original, checks, reconciled=False)}


def _scholarly_software_followup(  # noqa: PLR0913 - bind both source reports and the verified scholarly partition.
    verification: dict[str, Any],
    original: dict[str, Any],
    verified: dict[str, Any] | None,
    markdown: Path,
    rows: dict[tuple[str, int], dict[str, Any]],
    *,
    occurrences: dict[tuple[str, int], dict[str, Any]],
) -> None:
    """Prove only canonical software rows changed in an accepted mixed report."""
    if verified is None or verified.get("record_type") != "validation" or verified.get("observed_source_state") != original["observed_source_state"]:
        msg = "software follow-up requires accepted evidence from the same captured source"
        raise _reject(msg)
    index = verification["execution_index"]
    if type(index) is not int or not 0 <= index < len(verified["executions"]):
        msg = "software follow-up execution index is outside accepted evidence"
        raise _reject(msg)
    new_execution = _execution(verified, index, "passed" if verified["executions"][index]["result"] == "passed" else "failed")
    new_markdown, cff = _command_inputs(new_execution)
    new_rows = _report(verified, new_execution, verification["report"], markdown=new_markdown)
    if markdown != new_markdown or cff is None or rows.keys() != new_rows.keys():
        msg = "software follow-up must cover the original input and every occurrence"
        raise _reject(msg)
    for key, old in rows.items():
        new = new_rows[key]
        if any(old.get(field) != new.get(field) for field in ("resolved_title", "resolved_year", "resolved_authors", "resolved_container")):
            msg = "source or resolved identity changed during software follow-up"
            raise _reject(msg)
        if any(old["source"].get(field) != new.get("source", {}).get(field) for field in ("path", "digest")):
            msg = "Markdown source changed during software follow-up"
            raise _reject(msg)
        if key not in occurrences and old.get("status") != "OK":
            if new.get("status") != "OK" or new.get("local_status") != "INSUFFICIENT_CONTEXT" or old.get("status") not in {"INSUFFICIENT_CONTEXT", "MISMATCH"}:
                msg = "non-scholarly failure is not a canonical software pointer"
                raise _reject(msg)
            _canonical_match(new, cff, verified.get("captured_software_inputs", {}))
        elif _scholarly_discrepancy(new, occurrences.get(key, {})) != _scholarly_discrepancy(old, occurrences.get(key, {})):
            msg = "software follow-up changed scholarly validation history"
            raise _reject(msg)


def _scholarly_discrepancy(row: dict[str, Any], occurrence: dict[str, Any]) -> tuple[object, object, object]:
    """Compare the verified discrepancy and its selected resolver date across reports."""
    return row.get("status"), ["year"] if _year_only(row) else row.get("mismatched_fields"), _resolver_date(row, occurrence)
