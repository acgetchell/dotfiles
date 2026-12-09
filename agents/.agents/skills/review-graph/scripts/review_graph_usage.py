"""Append-only request accounting; missing measurements never become zero cost."""

__lazy_modules__ = ("argparse", "time", "uuid")

import argparse
import json
import math
import os
import sys
import time
import uuid
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from review_graph_files import UnsupportedCoordinatorHostError, locked_file
from review_graph_integrity import digest_json

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import TextIO


class AccountingInputError(ValueError):
    """Expose a safe diagnostic containing no caller-supplied values or paths."""


def digest(value: object) -> str:
    """Identify exact JSON inputs, rejecting non-finite numbers."""
    return digest_json(value, allow_nan=False)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate accounting fields before converting JSON pairs into a mapping."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            msg = "duplicate JSON field"
            raise AccountingInputError(msg)
        result[key] = value
    return result


def _finite_json_number(raw: str) -> float:
    """Keep the accounting parser's diagnostic free of caller-supplied values."""
    value = float(raw)
    if not math.isfinite(value):
        msg = "Out of range float values are not JSON compliant (non-finite numbers are unsupported)"
        raise AccountingInputError(msg)
    return value


def parse_json(content: str | bytes) -> dict[str, Any]:
    """Decode strict JSON without accepting duplicate fields or non-finite values."""
    value = json.loads(content, object_pairs_hook=_unique_object, parse_float=_finite_json_number, parse_constant=_finite_json_number)
    if not isinstance(value, dict):
        msg = "JSON input must be an object"
        raise TypeError(msg)
    return value


def read_json(path: Path) -> dict[str, Any]:
    """Read a bounded JSON object without duplicate fields."""
    if path.stat().st_size > 4_194_304:
        msg = "JSON input exceeds four MiB"
        raise AccountingInputError(msg)
    return parse_json(path.read_text(encoding="utf-8"))


def measure_call(callback: Callable[[], int], ledger: Path, *, stage: str, scope_digest: str, repository_root: Path | None = None) -> int:
    """Time a callback and append both events to the same external ledger.

    For operations without a repository binding, supply repository_root if the
    ledger is in a different Git worktree.
    """
    ledger = ledger.resolve()
    if repository_root is None:
        if any((parent / ".git").exists() for parent in ledger.parents):
            msg = "accounting inside a Git worktree requires the reviewed repository_root"
            raise ValueError(msg)
    elif not repository_root.is_absolute() or not repository_root.is_dir():
        msg = "accounting repository_root must be an existing absolute directory"
        raise ValueError(msg)
    elif ledger.is_relative_to(repository_root.resolve()):
        msg = "usage ledger must be outside the reviewed repository"
        raise ValueError(msg)
    request_id = start_request(ledger, stage=stage, provider="deterministic-runtime", model=None, scope_digest=scope_digest)
    started = time.monotonic()
    status = "failed"
    try:
        code = callback()
        status = "succeeded" if code == 0 else "failed"
        return code
    finally:
        finish_request(
            ledger,
            request_id,
            status=status,
            usage={
                "input_tokens": 0,
                "output_tokens": 0,
                "elapsed_seconds": time.monotonic() - started,
                "cost_usd": 0,
                "cost_basis": "measured",
                "measurement_source": "deterministic process only; excludes coordinator inference and compute charges",
            },
        )


def write_json(path: Path, value: object) -> None:
    """Create a private artifact without replacing an earlier result."""
    content = (json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)


class _FinishStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class _Started:
    request_id: str
    group: tuple[str, str, str | None]


@dataclass(frozen=True, slots=True)
class _KnownCost:
    basis: Literal["measured", "estimated"]
    usd: int | float


@dataclass(frozen=True, slots=True)
class _Measurements:
    input_tokens: int | None
    output_tokens: int | None
    cached_input_tokens: int | None
    elapsed_seconds: int | float | None
    cost: _KnownCost | None
    source: str

    def as_document(self) -> dict[str, Any]:
        """Emit the existing provider and ledger measurement fields."""
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "elapsed_seconds": self.elapsed_seconds,
            "cost_usd": self.cost.usd if self.cost else None,
            "cost_basis": self.cost.basis if self.cost else "unavailable",
            "measurement_source": self.source,
        }


@dataclass(frozen=True, slots=True)
class _Finished:
    request_id: str
    status: _FinishStatus
    usage: _Measurements


def _request_id(raw: object) -> str:
    if not isinstance(raw, str):
        msg = "invalid request id"
        raise AccountingInputError(msg)
    return raw


def _ledger_event(raw: object) -> _Started | _Finished:
    """Restore the evidence consumed by reporting and retry checks."""
    if not isinstance(raw, dict):
        msg = "ledger event must be a JSON object"
        raise AccountingInputError(msg)
    request_id = _request_id(raw.get("id"))
    if raw.get("event") == "started":
        return _Started(request_id, _group_key(raw))
    if raw.get("event") == "finished":
        return _Finished(request_id, _finished_status(raw.get("status")), _parse_measurements(raw))
    msg = "unknown usage event"
    raise AccountingInputError(msg)


def _completion_exists(stream: TextIO, event: _Finished, document: dict[str, Any]) -> bool:
    """Require one matching start and identify an identical completion under the write lock."""
    stream.seek(0)
    expected = {key: value for key, value in document.items() if key != "finished_at"}
    found = False
    starts = 0
    for line in stream:
        saved = parse_json(line)
        existing = _ledger_event(saved)
        if existing.request_id != event.request_id:
            continue
        if isinstance(existing, _Started):
            starts += 1
            continue
        if found:
            msg = "ledger already contains duplicate completions"
            raise AccountingInputError(msg)
        # Older providers may carry extra fields or omit optional measurements.
        # Retry identity includes their original transport fields, even when reporting does not use them.
        if {key: value for key, value in saved.items() if key != "finished_at"} != expected:
            msg = "usage retry conflicts with the recorded completion"
            raise AccountingInputError(msg)
        found = True
    if starts == 0:
        msg = "usage completion has no matching start"
        raise AccountingInputError(msg)
    if starts > 1:
        msg = "ledger contains duplicate starts for this request"
        raise AccountingInputError(msg)
    return found


def append_event(path: Path, event: dict[str, Any]) -> None:
    """Admit a supplied ledger document before opening its destination."""
    _append_event(path, _ledger_event(event), event)


def _append_event(path: Path, event: _Started | _Finished, document: dict[str, Any]) -> None:
    """Durably append one event, reusing an identical completion on retry."""
    content = json.dumps(document, sort_keys=True, allow_nan=False) + "\n"

    def open_ledger() -> TextIO:
        """Only a start event may create the ledger."""
        try:
            fd = os.open(path, os.O_RDWR | os.O_APPEND | (os.O_CREAT if isinstance(event, _Started) else 0), 0o600)
        except FileNotFoundError as error:
            if isinstance(event, _Finished):
                msg = "usage completion has no matching start"
                raise AccountingInputError(msg) from error
            raise
        return os.fdopen(fd, "a+", encoding="utf-8")

    with locked_file(open_ledger) as stream:
        if isinstance(event, _Started) or not _completion_exists(stream, event, document):
            stream.write(content)
            stream.flush()
        os.fsync(stream.fileno())


def start_request(path: Path, *, stage: str, provider: str, model: str | None, scope_digest: str) -> str:
    """Reserve an attempt so interrupted work remains visible in summaries."""
    request_id = str(uuid.uuid4())
    append_event(
        path,
        {"event": "started", "id": request_id, "stage": stage, "provider": provider, "model": model, "scope_digest": scope_digest, "started_at": time.time()},
    )
    return request_id


def _token_count(raw: object, name: str) -> int | None:
    if raw is None or (type(raw) is int and raw >= 0):
        return raw
    raise AccountingInputError(f"{name} must be a nonnegative integer or null")


def _amount(raw: object, name: str) -> int | float | None:
    if raw is None:
        return None
    if type(raw) is int or type(raw) is float:
        try:
            if raw >= 0 and math.isfinite(raw):
                return raw
        except OverflowError:
            pass  # Very large JSON integers cannot be added to a floating-point total.
    raise AccountingInputError(f"{name} must be a nonnegative finite number or null")


def _parse_measurements(value: dict[str, Any]) -> _Measurements:
    """Parse only measured facts and bind every available price to its basis."""
    input_tokens = _token_count(value.get("input_tokens"), "input_tokens")
    output_tokens = _token_count(value.get("output_tokens"), "output_tokens")
    cached_input_tokens = _token_count(value.get("cached_input_tokens"), "cached_input_tokens")
    elapsed = _amount(value.get("elapsed_seconds"), "elapsed_seconds")
    price = _amount(value.get("cost_usd"), "cost_usd")
    basis = value.get("cost_basis", "unavailable")
    if isinstance(basis, str) and basis in {"measured", "estimated"}:
        if price is None:
            msg = "cost_basis must be unavailable when cost_usd is null; measured or estimated requires a supplied cost_usd"
            raise AccountingInputError(msg)
        cost = _KnownCost(basis, price)
    elif basis == "unavailable":
        if price is not None:
            msg = "cost_basis must be measured or estimated when cost_usd is supplied; unavailable requires null cost_usd"
            raise AccountingInputError(msg)
        cost = None
    else:
        msg = "cost_basis must be measured, estimated, or unavailable"
        raise AccountingInputError(msg)
    source = value.get("measurement_source")
    if not isinstance(source, str) or not source.strip():
        msg = "measurement_source is required and must be a nonempty string, including for unavailable measurements"
        raise AccountingInputError(msg)
    return _Measurements(input_tokens, output_tokens, cached_input_tokens, elapsed, cost, source)


def measurements(value: dict[str, Any]) -> dict[str, Any]:
    """Project a provider's validated measurements onto the portable JSON format."""
    return _parse_measurements(value).as_document()


def _finished_status(status: object) -> _FinishStatus:
    """Require a terminal request status that can contribute to the corresponding ledger count."""
    try:
        return _FinishStatus(status)
    except ValueError as error:
        msg = "invalid request status"
        raise AccountingInputError(msg) from error


def finish_request(path: Path, request_id: str, *, status: str, usage: dict[str, Any] | _Measurements) -> None:
    """Record only sanitized measurement fields; never headers or error bodies."""
    finished = _Finished(_request_id(request_id), _finished_status(status), usage if isinstance(usage, _Measurements) else _parse_measurements(usage))
    document = {"event": "finished", "id": request_id, "status": finished.status, "finished_at": time.time(), **finished.usage.as_document()}
    _append_event(path, finished, document)


def _add_measurements(group: dict[str, Any], usage: _Measurements | None) -> None:
    """Add known measurements to their totals and count attempts missing each measurement."""
    counts = (usage.input_tokens, usage.output_tokens, usage.cached_input_tokens) if usage else (None, None, None)
    for direction, count in zip(("input", "output", "cached_input"), counts, strict=True):
        if count is None:
            group[f"unknown_{direction}_attempts"] += 1
        else:
            group[f"{direction}_tokens_known"] += count
    elapsed = usage.elapsed_seconds if usage else None
    if elapsed is None:
        group["unknown_elapsed_attempts"] += 1
    else:
        group["elapsed_seconds_known"] += elapsed
        if not math.isfinite(group["elapsed_seconds_known"]):
            msg = "elapsed time total exceeds the finite reporting range"
            raise AccountingInputError(msg)
    cost = usage.cost if usage else None
    if cost is None:
        group["unknown_cost_attempts"] += 1
    else:
        group[f"{cost.basis}_cost_usd"] += cost.usd
        if not math.isfinite(group[f"{cost.basis}_cost_usd"]):
            raise AccountingInputError(f"{cost.basis} cost total exceeds the finite reporting range")


def _group_key(start: dict[str, Any]) -> tuple[str, str, str | None]:
    """Require the same stage, provider, and optional model types as a new request."""
    stage, provider, model = start.get("stage"), start.get("provider"), start.get("model")
    if not isinstance(stage, str) or not isinstance(provider, str) or "model" not in start or (model is not None and not isinstance(model, str)):
        msg = "invalid accounting group identity"
        raise AccountingInputError(msg)
    return stage, provider, model


def summarize(paths: list[Path]) -> dict[str, Any]:
    """Group ledger attempts by stage, provider, and model, including unfinished attempts.

    Count missing measurements separately for each field. totals_are_partial
    indicates that at least one attempt has unknown cost.
    """
    starts: dict[str, _Started] = {}
    ends: dict[str, _Finished] = {}
    for path in paths:
        with locked_file(partial(path.open, encoding="utf-8"), shared=True) as ledger:
            for line in ledger:
                event = _ledger_event(parse_json(line))
                request_id = event.request_id
                if request_id in (starts if isinstance(event, _Started) else ends):
                    msg = "unknown or duplicate usage event"
                    raise ValueError(msg)
                if isinstance(event, _Started):
                    starts[request_id] = event
                else:
                    ends[request_id] = event
    if set(ends) - set(starts):
        msg = "usage completion has no matching start"
        raise ValueError(msg)
    groups: dict[tuple[str, str, str | None], dict[str, Any]] = {}
    for request_id, start in starts.items():
        key = start.group
        group = groups.setdefault(
            key,
            {
                "stage": key[0],
                "provider": key[1],
                "model": key[2],
                "attempts": 0,
                "succeeded": 0,
                "failed": 0,
                "cancelled": 0,
                "unfinished": 0,
                "measured_cost_usd": 0.0,
                "estimated_cost_usd": 0.0,
                "unknown_cost_attempts": 0,
                "input_tokens_known": 0,
                "output_tokens_known": 0,
                "cached_input_tokens_known": 0,
                "unknown_input_attempts": 0,
                "unknown_output_attempts": 0,
                "unknown_cached_input_attempts": 0,
                "elapsed_seconds_known": 0.0,
                "unknown_elapsed_attempts": 0,
            },
        )
        group["attempts"] += 1
        end = ends.get(request_id)
        group[end.status if end else "unfinished"] += 1
        _add_measurements(group, end.usage if end else None)
    return {"schema_version": 1, "groups": list(groups.values()), "totals_are_partial": any(group["unknown_cost_attempts"] for group in groups.values())}


def _read_usage(path: Path) -> _Measurements:
    """Read and validate provider measurements, translating input errors into sanitized CLI diagnostics."""
    try:
        return _parse_measurements(read_json(path))
    except AccountingInputError as error:
        raise AccountingInputError(f"--usage: {error}") from error
    except json.JSONDecodeError as error:
        msg = f"--usage: invalid JSON at line {error.lineno}, column {error.colno}"
        raise AccountingInputError(msg) from error
    except OSError as error:
        msg = "--usage: cannot read JSON file; supply a readable file path, not inline JSON"
        raise AccountingInputError(msg) from error
    except UnicodeError as error:
        msg = "--usage: JSON file must use UTF-8 encoding"
        raise AccountingInputError(msg) from error
    except TypeError as error:
        msg = "--usage: JSON input must be an object"
        raise AccountingInputError(msg) from error
    except RecursionError as error:
        msg = "--usage: invalid JSON: nesting exceeds parser limit"
        raise AccountingInputError(msg) from error
    except ValueError as error:
        msg = "--usage: invalid JSON: non-finite numbers or unsupported numeric ranges"
        raise AccountingInputError(msg) from error


def main(argv: list[str] | None = None) -> int:
    """Expose accounting for routing, specialists, validation, synthesis, and proof stages."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("start")
    start.add_argument("--ledger", type=Path, required=True)
    start.add_argument("--stage", required=True)
    start.add_argument("--provider", required=True)
    start.add_argument("--model")
    start.add_argument("--scope-digest", required=True)
    finish = sub.add_parser(
        "finish",
        description="Record completion using measurements from a JSON file.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Minimal usage.json when provider measurements are unknown:
{
  "input_tokens": null,
  "output_tokens": null,
  "cached_input_tokens": null,
  "elapsed_seconds": null,
  "cost_usd": null,
  "cost_basis": "unavailable",
  "measurement_source": "provider usage unavailable"
}
Pass its path with --usage usage.json (not inline JSON).
Missing numeric fields stay unknown; use zero only for a measured zero.
Token counts must be nonnegative integers; elapsed_seconds and cost_usd must
be nonnegative finite numbers. cost_basis is measured, estimated, or unavailable;
measured/estimated requires a numeric cost_usd, unavailable requires null.
measurement_source is required; identify the rate source for estimated costs.
Never infer tokens or costs from byte counts or account-wide allowances.""",
    )
    finish.add_argument("--ledger", type=Path, required=True)
    finish.add_argument("--id", required=True)
    finish.add_argument("--status", choices=("succeeded", "failed", "cancelled"), required=True)
    finish.add_argument("--usage", type=Path, required=True, metavar="JSON_FILE", help="path to a UTF-8 JSON file of measurements; see the example below")
    report = sub.add_parser("report")
    report.add_argument("ledgers", type=Path, nargs="+")
    args = parser.parse_args(argv)
    try:
        if args.command == "start":
            print(start_request(args.ledger, stage=args.stage, provider=args.provider, model=args.model, scope_digest=args.scope_digest))
        elif args.command == "finish":
            finish_request(args.ledger, args.id, status=args.status, usage=_read_usage(args.usage))
        else:
            print(json.dumps(summarize(args.ledgers), indent=2, allow_nan=False))
    except (AccountingInputError, UnsupportedCoordinatorHostError) as error:
        print(f"review_graph_usage: {error}", file=sys.stderr)
        return 2
    except OSError:
        print("review_graph_usage: cannot read or write accounting file", file=sys.stderr)
        return 2
    except json.JSONDecodeError as error:
        print(f"review_graph_usage: invalid ledger JSON at line {error.lineno}, column {error.colno}", file=sys.stderr)
        return 2
    # Keep parentheses for Semgrep's exception-pattern parser.
    except (ValueError, KeyError, TypeError, RecursionError):  # fmt: skip
        print("review_graph_usage: invalid accounting fields", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
