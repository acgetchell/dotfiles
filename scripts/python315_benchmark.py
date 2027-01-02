"""Measure JIT costs on the canonical planner and publication fixture."""

import argparse
import importlib.metadata
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, ReadOnly, TypedDict

from research_repo_tools.evidence import fingerprint_files
from research_repo_tools.selection import select_files

from review_graph_imports import review_graph_imports

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

with review_graph_imports():
    from review_graph_results import parse_json_object

REPOSITORY = Path(__file__).resolve().parents[1]
SEED_SUMMARIES = frozenset(f"Seeded regression {index}" for index in range(4))
type Metric = Literal["planner", "cold_replay", "warm_replay", "whole_process"]
_METRICS: Final[tuple[Metric, ...]] = ("planner", "cold_replay", "warm_replay", "whole_process")


class TrialMeasurements(TypedDict):
    """The four validated per-process observations used in every comparison."""

    planner: ReadOnly[float]
    cold_replay: ReadOnly[float]
    warm_replay: ReadOnly[float]
    whole_process: ReadOnly[float]


def outside_repository(path: Path) -> Path:
    """Resolve symlinks before admitting an artifact or fixture destination."""
    resolved = path.resolve()
    if resolved.is_relative_to(REPOSITORY):
        msg = "benchmark artifacts and fixtures must be outside the repository"
        raise ValueError(msg)
    return resolved


def runtime_identity() -> dict[str, object]:
    """Retain allowlisted build/platform/dependency facts without ambient secrets."""
    return {
        "executable": sys.executable,
        "implementation": sys.implementation.name,
        "version": sys.version,
        "build": list(platform.python_build()),
        "compiler": platform.python_compiler(),
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "logical_cpus": os.cpu_count(),
        "dependencies": {name: importlib.metadata.version(name) for name in ("research-repo-tools", "PyYAML", "packaging")},
    }


def source_identity() -> str:
    """Hash selected source bytes without changing repository or Git state."""
    return fingerprint_files(REPOSITORY, [Path(name) for name in select_files(REPOSITORY)])


def seeded_findings_identity(raw: object) -> str:
    """Retain one immutable JSON identity for all fields of the four compiled findings."""
    if not isinstance(raw, list) or len(raw) != len(SEED_SUMMARIES):
        msg = "benchmark must report all four seeded findings"
        raise ValueError(msg)
    ids: set[str] = set()
    summaries: set[str] = set()
    for finding in raw:
        if (
            not isinstance(finding, dict)
            or finding.get("severity") != "P2"
            or not all(isinstance(finding.get(key), str) and finding[key].strip() for key in ("finding_id", "summary", "location", "evidence", "remediation"))
        ):
            msg = "benchmark must report complete compiled records for its seeded findings"
            raise ValueError(msg)
        ids.add(finding["finding_id"])
        summaries.add(finding["summary"])
    if summaries != SEED_SUMMARIES or len(ids) != len(raw):
        msg = "benchmark must report each seeded finding exactly once"
        raise ValueError(msg)
    return json.dumps(raw, sort_keys=True, allow_nan=False, separators=(",", ":"))


@review_graph_imports(include_replay=True)
def worker(root: Path, output: Path, scale: int) -> dict[str, Any]:
    """Prepare outside timing, then measure cold and warm real domain operations."""
    if scale < 1:
        msg = "scale must be positive"
        raise ValueError(msg)
    root, output = outside_repository(root), outside_repository(output)
    for directory in (root, output):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Fresh private subtrees keep fixture and sidecar writes away from existing links.
    root = Path(tempfile.mkdtemp(prefix="fixture-", dir=root))
    output = Path(tempfile.mkdtemp(prefix="replays-", dir=output))
    from review_graph_replay import prepare_benchmark_fixture, replay_trial  # noqa: PLC0415 - load the planner only in the worker.

    document, build_plan = prepare_benchmark_fixture(root / "repository", scale=scale)
    plan_samples = []
    for index in range(21):
        started = time.perf_counter()
        plan = build_plan()
        elapsed = time.perf_counter() - started
        if index:
            plan_samples.append(elapsed)
    replay_samples = []
    expected_findings = None
    for index in range(4):
        trial = replay_trial(document, output / f"trial-{index}")
        findings = seeded_findings_identity(trial["findings"])
        if expected_findings is not None and findings != expected_findings:
            msg = "protocol replay changed the seeded findings"
            raise ValueError(msg)
        expected_findings = findings
        replay_samples.append(trial["metrics"]["total_seconds"])
    jit = getattr(sys, "_jit", None)
    return {
        "python": sys.version,
        "environment": runtime_identity(),
        "pid": os.getpid(),
        "jit_available": jit is not None and jit.is_available(),
        "jit_enabled": jit is not None and jit.is_enabled(),
        "planner_seconds": plan_samples,
        "cold_replay_seconds": replay_samples[0],
        "warm_replay_seconds": replay_samples[1:],
        "seeded_findings": len(SEED_SUMMARIES),
        "findings": trial["findings"],
        "nodes": len(plan.actual_worker_nodes),
    }


def _median(samples: Iterable[float]) -> float:
    """Compute a median without overflowing the mean of two finite middle values."""
    ordered = sorted(samples)
    if not ordered:
        msg = "no median for empty data"
        raise statistics.StatisticsError(msg)
    middle = len(ordered) // 2
    upper = ordered[middle]
    if len(ordered) % 2:
        return upper
    lower = ordered[middle - 1]
    total = lower + upper
    # Halve first only on overflow, so subnormal inputs retain normal rounding.
    return total / 2 if math.isfinite(total) else lower / 2 + upper / 2


def _median_and_mad(samples: list[float]) -> tuple[float, float]:
    """Return the median and median absolute deviation in the samples' units."""
    median = _median(samples)
    return median, _median(abs(sample - median) for sample in samples)


def summary(samples: Iterable[float]) -> dict[str, object]:
    """Snapshot the samples and report their median and median absolute deviation."""
    observations = list(samples)
    median, mad = _median_and_mad(observations)
    return {"samples_seconds": observations, "median_seconds": median, "mad_seconds": mad}


def trial_metrics(trial: Mapping[str, object]) -> TrialMeasurements:
    """Return one value in seconds per metric for a single worker process.

    Reduce repeated planner and warm replay samples to their respective medians.
    Cold replay and whole-process time each contribute their single observation.
    """
    return {
        "planner": _median(_positive_durations(trial.get("planner_seconds"))),
        "cold_replay": _positive_durations([trial.get("cold_replay_seconds")])[0],
        "warm_replay": _median(_positive_durations(trial.get("warm_replay_seconds"))),
        "whole_process": _positive_durations([trial.get("process_seconds")])[0],
    }


def _positive_durations(raw: object) -> tuple[float, ...]:
    """Convert nonempty positive finite timing samples to floats and reject booleans and overflow."""
    message = "benchmark measurements must be nonempty, finite and positive"
    if not isinstance(raw, (list, tuple)) or not raw or any(type(value) not in (int, float) for value in raw):
        raise ValueError(message)
    try:
        values = tuple(float(value) for value in raw)
    except OverflowError as error:
        raise ValueError(message) from error
    if any(not math.isfinite(value) or value <= 0 for value in values):
        raise ValueError(message)
    return values


def paired_effects(off: Iterable[Mapping[str, object]], on: Iterable[Mapping[str, object]]) -> dict[str, object]:
    """Compare JIT-on and JIT-off trials paired by position.

    Return on-minus-off differences in seconds and on/off ratios for each metric.
    Require at least one pair, equal run counts, and finite positive timings and ratios.
    """
    return _paired_measurements([(trial_metrics(before), trial_metrics(after)) for before, after in zip(off, on, strict=True)])


def _paired_measurements(pairs: list[tuple[TrialMeasurements, TrialMeasurements]]) -> dict[str, object]:
    """Summarize already parsed worker measurements without reprocessing raw trials."""
    if not pairs:
        msg = "benchmark comparison requires at least one pair"
        raise ValueError(msg)
    effects = {}
    for metric in _METRICS:
        ratios = list(_positive_durations([after[metric] / before[metric] for before, after in pairs]))
        median, mad = _median_and_mad(ratios)
        effects[metric] = {
            "on_minus_off": summary([after[metric] - before[metric] for before, after in pairs]),
            "on_over_off": {"samples": ratios, "median": median, "mad": mad},
        }
    return effects


def write_worker_logs(directory: Path, stdout: str | bytes | None, stderr: str | bytes | None) -> None:
    """Keep worker diagnostics private, including partial timeout output."""
    for name, value in (("stdout", stdout), ("stderr", stderr)):
        data = value.encode("utf-8") if isinstance(value, str) else value or b""
        (directory / f"worker.{name}").write_bytes(data)


def write_portable_report(output: Path, report: dict[str, Any]) -> None:
    """Write the shareable summary using JSON-escaped roots to redact machine paths."""
    portable = json.dumps(report, indent=2, sort_keys=True, allow_nan=False, ensure_ascii=False)
    separator = json.dumps(os.sep)[1:-1]
    for root, placeholder in ((REPOSITORY, "$REPO"), (output, "$RUN"), (Path.home(), "$HOME")):
        quoted_root = json.dumps(str(root), ensure_ascii=False)
        portable = portable.replace(quoted_root, f'"{placeholder}"')
        if root == root.parent:
            # A filesystem root already includes the separator. Match it at the start of a path.
            portable = portable.replace(quoted_root[:-1], f'"{placeholder}{separator}')
        else:
            # Build metadata can also contain an absolute path inside a longer string.
            portable = portable.replace(quoted_root[1:-1] + separator, placeholder + separator)
    # Preserve readable Unicode and emit lone filesystem surrogates as JSON escapes.
    (output / "report.json").write_text(portable + "\n", encoding="utf-8", errors="backslashreplace")


@dataclass(frozen=True, slots=True)
class _WorkerTrial:
    """Separate parent-measured timings and checked finding evidence from report-only worker metadata."""

    measurements: TrialMeasurements
    finding_identity: str
    report: dict[str, object]


def _worker_trial(output: str, *, jit_enabled: bool, process_seconds: float, pair_index: int) -> _WorkerTrial:
    """Admit the child's capture and attach the parent's measured duration and ordering."""
    trial = parse_json_object(output)
    if trial.get("jit_available") is not True or trial.get("jit_enabled") is not jit_enabled:
        msg = "interpreter did not honor the requested JIT mode"
        raise ValueError(msg)
    findings = seeded_findings_identity(trial.get("findings"))
    count = trial.get("seeded_findings")
    if type(count) is not int or count != len(SEED_SUMMARIES):
        msg = "benchmark worker's seeded_findings count differs from its compiled records"
        raise ValueError(msg)
    report = {**trial, "process_seconds": process_seconds, "pair_index": pair_index}
    return _WorkerTrial(trial_metrics(report), findings, report)


def run(output: Path, repeats: int, scale: int) -> dict[str, Any]:
    """Alternate isolated JIT modes and verify source/semantic preservation."""
    if repeats < 2 or scale < 1:
        msg = "repeats must be at least two and scale must be positive"
        raise ValueError(msg)
    output = outside_repository(output)
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    before = source_identity()
    trials: dict[str, list[_WorkerTrial]] = {"off": [], "on": []}
    pair_order = []
    worker_environment = os.environ.copy()
    worker_environment.pop("REVIEW_GRAPH_USAGE_LEDGER", None)
    for index in range(repeats):
        modes = ("off", "on") if index % 2 == 0 else ("on", "off")
        pair_order.append({"pair_index": index, "modes": list(modes)})
        for mode in modes:
            store = output / f"{mode}-{index}"
            store.mkdir(mode=0o700)
            started = time.perf_counter()
            try:
                result = subprocess.run(  # noqa: S603 - fixed local worker, explicit mode and private artifact directory.
                    [sys.executable, str(Path(__file__).resolve()), "--worker", "--output", str(store), "--fixture-root", str(output), "--scale", str(scale)],
                    cwd=REPOSITORY,
                    env={**worker_environment, "PYTHON_JIT": "1" if mode == "on" else "0"},
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=180,
                )
            except subprocess.TimeoutExpired as error:
                write_worker_logs(store, error.stdout, error.stderr)
                msg = f"JIT {mode} worker timed out; diagnostics: {store}"
                raise ValueError(msg) from error
            process_seconds = time.perf_counter() - started
            write_worker_logs(store, result.stdout, result.stderr)
            if result.returncode:
                msg = f"JIT {mode} worker exited {result.returncode}; diagnostics: {store}"
                raise ValueError(msg)
            trial = _worker_trial(result.stdout, jit_enabled=mode == "on", process_seconds=process_seconds, pair_index=index)
            trials[mode].append(trial)
        if any(trials[mode][-1].finding_identity != trials["off"][0].finding_identity for mode in modes):
            msg = "JIT modes changed compiled findings"
            raise ValueError(msg)
    if before != source_identity():
        msg = "source changed during benchmark"
        raise ValueError(msg)
    results = {}
    for mode, samples in trials.items():
        results[mode] = {
            **{metric: summary([trial.measurements[metric] for trial in samples]) for metric in _METRICS},
            "trials": [trial.report for trial in samples],
        }
    report = {
        "schema_version": 2,
        "source_sha256": before,
        "repeats": repeats,
        "scale": scale,
        "pair_order": pair_order,
        "paired": _paired_measurements([(off.measurements, on.measurements) for off, on in zip(trials["off"], trials["on"], strict=True)]),
        "results": results,
        "limits": "Sequential alternating subprocesses on one interpreter/build. Planner setup and imports are excluded from operation times; "
        "whole-process times include imports, fixture preparation, and cold/warm operations. No model work, live validators, or Git mutations. "
        "Four seeded findings prove preservation, not discovery quality. JIT is queried only after timed operations.",
    }
    write_portable_report(output, report)
    return report


def main() -> int:
    """Expose a bounded benchmark and its internal subprocess worker."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--repeats", type=int, default=7)
    parser.add_argument("--scale", type=int, default=20)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--fixture-root", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker and (args.output is None or args.fixture_root is None):
        parser.error("worker requires output and fixture root")
    try:
        if args.worker:
            print(json.dumps(worker(args.fixture_root, args.output, args.scale)))
            return 0
        output = args.output or Path(tempfile.mkdtemp(prefix="dotfiles-python315-")) / "results"
        report = run(output, args.repeats, args.scale)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"python315-benchmark: {error}", file=sys.stderr)
        return 1
    for mode, result in report["results"].items():
        print(f"JIT {mode}: planner {result['planner']['median_seconds']:.6f}s; warm replay {result['warm_replay']['median_seconds']:.6f}s")
    print(output / "report.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
