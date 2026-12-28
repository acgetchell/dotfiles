"""Protect benchmark evidence and fail before publishing invalid conclusions."""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Literal, get_args

import pytest

import python315_benchmark as benchmark


def _worker_evidence() -> dict[str, Any]:
    """Supply four distinct compiled seed records for simulated worker responses."""
    findings = [
        {
            "finding_id": f"audit-{index}-finding-1",
            "summary": f"Seeded regression {index}",
            "severity": "P2",
            "location": "fixture.py:1",
            "evidence": "A seeded regression.",
            "remediation": "Preserve this finding verbatim.",
        }
        for index in range(4)
    ]
    return {"seeded_findings": len(findings), "findings": findings}


def test_summary_keeps_the_observations_used_to_compute_its_statistics() -> None:
    samples = [1.0, 3.0]
    report = benchmark.summary(samples)
    samples.clear()
    assert report == {"samples_seconds": [1.0, 3.0], "median_seconds": 2.0, "mad_seconds": 1.0}


def test_source_identity_frames_inventory_and_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(benchmark, "REPOSITORY", tmp_path)
    names = ["a"]
    monkeypatch.setattr(benchmark, "select_files", lambda _: tuple(names))
    (tmp_path / "a").write_bytes(b"x\0b\0y")
    before = benchmark.source_identity()
    (tmp_path / "a").write_bytes(b"x")
    (tmp_path / "b").write_bytes(b"y")
    names.append("b")
    assert benchmark.source_identity() != before


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), 0.0, -1.0])
def test_paired_effects_reject_invalid_measurements(value: float) -> None:
    trial = {"planner_seconds": [1.0], "cold_replay_seconds": value, "warm_replay_seconds": [1.0], "process_seconds": 1.0}
    with pytest.raises(ValueError, match="positive"):
        benchmark.paired_effects([trial], [trial])


@pytest.mark.parametrize("samples", [[float("nan"), 1.0, 2.0], [1.0, 2.0, float("inf")], [True], []])
def test_trial_metrics_reject_invalid_samples_before_reduction(samples: list[float]) -> None:
    trial = {"planner_seconds": samples, "cold_replay_seconds": 1.0, "warm_replay_seconds": [1.0], "process_seconds": 1.0}
    with pytest.raises(ValueError, match="positive"):
        benchmark.trial_metrics(trial)


def test_paired_effects_reject_nonfinite_ratio() -> None:
    trial = {"planner_seconds": [1.0], "cold_replay_seconds": 1e-300, "warm_replay_seconds": [1.0], "process_seconds": 1.0}
    with pytest.raises(ValueError, match="finite"):
        benchmark.paired_effects([trial], [{**trial, "cold_replay_seconds": 1e300}])


def test_canonical_worker_preserves_all_findings_and_separates_warm_samples(tmp_path: Path) -> None:
    """Real planning/publication operations supply evidence without timing thresholds."""
    output = tmp_path / "replays"
    output.mkdir()
    result = benchmark.worker(tmp_path, output, 1)
    assert result["seeded_findings"] == 4
    assert sorted(finding["summary"] for finding in result["findings"]) == [f"Seeded regression {index}" for index in range(4)]
    assert len(result["planner_seconds"]) == 20
    assert len(result["warm_replay_seconds"]) == 3
    assert result["cold_replay_seconds"] > 0
    assert result["nodes"] > 0
    assert result["environment"]["executable"] == sys.executable
    assert result["environment"]["implementation"] == "cpython"
    assert set(result["environment"]["dependencies"]) == {"research-repo-tools", "PyYAML", "packaging"}
    assert result["pid"] > 0
    assert len([path for path in output.glob("replays-*/trial-*") if path.is_dir()]) == 4


@pytest.mark.parametrize(("repeats", "scale"), [(1, 1), (2, 0)])
def test_invalid_workload_does_not_create_artifacts(tmp_path: Path, repeats: int, scale: int) -> None:
    output = tmp_path / "results"
    with pytest.raises(ValueError, match=r"repeats.*scale"):
        benchmark.run(output, repeats, scale)
    assert not output.exists()


def test_checkout_cannot_receive_benchmark_artifacts() -> None:
    output = benchmark.REPOSITORY / "benchmark-results"
    with pytest.raises(ValueError, match="outside the repository"):
        benchmark.run(output, 2, 1)
    assert not output.exists()


@pytest.mark.parametrize(
    "failure", ["findings", "later-pair", "typed-finding-field", "matching-invalid-findings", "source", "jit", "numeric-jit", "missing-timing"]
)
def test_invalid_measurements_cannot_publish_a_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """Semantic drift, source edits, and unavailable JIT are evidence failures."""
    calls = []

    def subprocess_result(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        """Produce per-mode worker reports with the selected fault and record which JIT modes ran."""
        mode = kwargs["env"]["PYTHON_JIT"] == "1"
        calls.append(mode)
        evidence = _worker_evidence()
        if (mode and failure == "findings") or (len(calls) > 2 and failure == "later-pair"):
            evidence["findings"][0]["evidence"] = "Changed compiled evidence."
        if failure == "typed-finding-field":
            evidence["findings"][0]["extra"] = True if mode else 1
        if failure == "matching-invalid-findings":
            evidence = {"findings": [None], "seeded_findings": 0}
        trial = {
            "jit_available": failure != "jit",
            "jit_enabled": int(mode) if failure == "numeric-jit" else mode,
            **evidence,
            "planner_seconds": [0.1],
            "cold_replay_seconds": 0.2,
            "warm_replay_seconds": [0.1],
        }
        if failure == "missing-timing":
            del trial["planner_seconds"]
        return subprocess.CompletedProcess(argv, 0, json.dumps(trial), "")

    monkeypatch.setattr(benchmark.subprocess, "run", subprocess_result)
    monkeypatch.setattr(benchmark, "source_identity", lambda: "after" if calls and failure == "source" else "before")
    output = tmp_path / "results"
    expected = {
        "findings": "changed compiled findings",
        "later-pair": "changed compiled findings",
        "typed-finding-field": "changed compiled findings",
        "matching-invalid-findings": "all four seeded findings",
        "source": "source changed",
        "jit": "requested JIT mode",
        "numeric-jit": "requested JIT mode",
        "missing-timing": "finite and positive",
    }
    with pytest.raises(ValueError, match=expected[failure]):
        benchmark.run(output, 2, 1)
    if failure in {"numeric-jit", "missing-timing", "matching-invalid-findings"}:
        assert calls == [False]
    assert not (output / "report.json").exists()


_SeedFault = Literal["null-record", "partial", "wrong-seed", "duplicate-id", "missing-evidence", "absent-count", "wrong-count", "numeric-count"]


@pytest.mark.parametrize("fault", get_args(_SeedFault))
def test_worker_report_rejects_invalid_seed_evidence(fault: _SeedFault) -> None:
    evidence = _worker_evidence()
    findings = evidence["findings"]
    match fault:
        case "null-record":
            findings[0] = None
        case "partial":
            findings.pop()
            evidence["seeded_findings"] = len(findings)
        case "wrong-seed":
            findings[0]["summary"] = "Unknown regression"
        case "duplicate-id":
            findings[0]["finding_id"] = findings[1]["finding_id"]
        case "missing-evidence":
            del findings[0]["evidence"]
        case "absent-count":
            del evidence["seeded_findings"]
        case "wrong-count":
            evidence["seeded_findings"] = 0
        case "numeric-count":
            evidence["seeded_findings"] = 4.0

    trial = {"jit_available": True, "jit_enabled": True, **evidence}
    with pytest.raises(ValueError, match="seeded"):
        benchmark._worker_trial(json.dumps(trial), jit_enabled=True, process_seconds=1.0, pair_index=0)


def test_worker_rejects_duplicate_mode_before_aggregating() -> None:
    evidence = json.dumps({"jit_available": True, "jit_enabled": True, **_worker_evidence()})
    ambiguous = evidence.replace('"jit_enabled": true', '"jit_enabled": false, "jit_enabled": true')
    with pytest.raises(ValueError, match="duplicate field 'jit_enabled'"):
        benchmark._worker_trial(ambiguous, jit_enabled=True, process_seconds=1.0, pair_index=0)


def test_summary_preserves_samples_and_robust_dispersion() -> None:
    assert benchmark.summary([1.0, 3.0, 100.0]) == {"samples_seconds": [1.0, 3.0, 100.0], "median_seconds": 3.0, "mad_seconds": 2.0}


def test_median_of_large_finite_ratios_can_be_published(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The median of two equal finite ratios is that ratio, with zero dispersion."""
    values = iter(float(value) for value in range(8))
    monkeypatch.setattr(benchmark.time, "perf_counter", lambda: next(values))
    monkeypatch.setattr(benchmark, "source_identity", lambda: "unchanged")

    def subprocess_result(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        """Return finite worker measurements whose cross-mode ratios exercise overflow in the median."""
        enabled = kwargs["env"]["PYTHON_JIT"] == "1"
        trial = {
            "jit_available": True,
            "jit_enabled": enabled,
            **_worker_evidence(),
            "planner_seconds": [1.0],
            "cold_replay_seconds": 1.0 if enabled else 1e-308,
            "warm_replay_seconds": [1.0],
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(trial, allow_nan=False), "")

    monkeypatch.setattr(benchmark.subprocess, "run", subprocess_result)
    output = tmp_path / "results"
    benchmark.run(output, 2, 1)
    report = json.loads((output / "report.json").read_text(encoding="utf-8"))
    ratios = report["paired"]["cold_replay"]["on_over_off"]
    assert ratios["samples"] == pytest.approx([1e308, 1e308], rel=1e-15)
    assert ratios["median"] == pytest.approx(1e308, rel=1e-15)
    assert ratios["mad"] == 0.0
    assert len(list(output.glob("*/worker.stdout"))) == 4


@pytest.mark.parametrize("destination", ["fixture", "output", "symlink-fixture", "symlink-output", "scale"])
def test_worker_rejects_invalid_destinations_before_preparing_fixtures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, destination: str) -> None:
    """Exercise direct entry, including symlink traversal, without touching the checkout."""
    repository = tmp_path / "checkout"
    repository.mkdir()
    monkeypatch.setattr(benchmark, "REPOSITORY", repository)
    link = tmp_path / "link"
    link.symlink_to(repository, target_is_directory=True)
    observed_target = link.readlink()
    root = (link if destination.startswith("symlink") else repository) / "fixture" if "fixture" in destination else tmp_path / "fixture"
    output = (link if destination.startswith("symlink") else repository) / "output" if "output" in destination else tmp_path / "output"
    with pytest.raises(ValueError, match="positive" if destination == "scale" else "outside the repository"):
        benchmark.worker(root, output, 0 if destination == "scale" else 1)
    assert list(repository.iterdir()) == []
    assert not (tmp_path / "fixture").exists()
    assert not (tmp_path / "output").exists()
    assert link.is_symlink()
    assert link.readlink() == observed_target
    assert link.samefile(repository)


def test_worker_cli_rejection_is_a_diagnostic_without_file_effects(tmp_path: Path) -> None:
    result = subprocess.run(  # noqa: S603 - fixed local worker and rejected checkout fixture path.
        [sys.executable, benchmark.__file__, "--worker", "--output", str(tmp_path / "output"), "--fixture-root", str(benchmark.REPOSITORY)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.startswith("python315-benchmark: ")
    assert "outside the repository" in result.stderr
    assert "Traceback" not in result.stderr
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("destination", ["fixture", "nested-fixture", "sidecar"])
@pytest.mark.parametrize("relative", [False, True])
def test_worker_preserves_checkout_behind_nested_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, destination: str, *, relative: bool) -> None:
    """Real fixture/replay preparation must preserve caller-controlled descendants."""
    repository = tmp_path / "checkout"
    repository.mkdir()
    (repository / "README.md").write_text("Preserved README.\n")
    (repository / "src").mkdir()
    (repository / "src/module_0.py").write_text("Preserved source.\n")
    before = {path.relative_to(repository): path.read_bytes() for path in repository.rglob("*") if path.is_file()}
    monkeypatch.setattr(benchmark, "REPOSITORY", repository)
    root, output = tmp_path / "fixtures", tmp_path / "replays"
    root.mkdir()
    output.mkdir()
    if destination == "sidecar":
        link, target = output / "trial-0.input.json", repository / "README.md"
    elif destination == "nested-fixture":
        (root / "repository").mkdir()
        link, target = root / "repository/src", repository / "src"
    else:
        link, target = root / "repository", repository
    link.symlink_to(os.path.relpath(target, link.parent) if relative else target, target_is_directory=destination != "sidecar")
    observed_target = link.readlink()

    result = benchmark.worker(root, output, 1)

    assert result["seeded_findings"] == 4
    assert {path.relative_to(repository): path.read_bytes() for path in repository.rglob("*") if path.is_file()} == before
    assert link.is_symlink()
    assert link.readlink() == observed_target
    assert link.samefile(target)


@pytest.mark.parametrize(
    ("path_name", "interpreter_root", "placeholder"),
    [
        ("plain", "checkout", "$REPO"),
        ("Zoë", "checkout", "$REPO"),
        ("Zoë", "results", "$RUN"),
        ("Zoë", "home", "$HOME"),
        ("Zoë", "checkout-venv", "$HOME/checkout-venv"),
        pytest.param('Zoë "lab"', "checkout", "$REPO", marks=pytest.mark.skipif(os.name == "nt", reason="quotes are invalid in Windows file names")),
    ],
)
def test_successful_report_records_pairs_identity_and_equal_process_weight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path_name: str, interpreter_root: str, placeholder: str
) -> None:
    """Known process measurements independently establish the serialized report contract."""
    home_directory = tmp_path / path_name
    repository = home_directory / "checkout"
    output = home_directory / "results"
    interpreter_directory = home_directory if interpreter_root == "home" else home_directory / interpreter_root
    monkeypatch.setattr(benchmark, "REPOSITORY", repository)
    monkeypatch.setattr(benchmark.Path, "home", classmethod(lambda _cls: home_directory))
    order = []
    values = iter([0.0, 10.0, 20.0, 40.0, 50.0, 90.0, 100.0, 180.0])
    monkeypatch.setattr(benchmark.time, "perf_counter", lambda: next(values))
    monkeypatch.setattr(benchmark, "source_identity", lambda: "unchanged")
    monkeypatch.setenv("REVIEW_GRAPH_USAGE_LEDGER", str(tmp_path / "real-review.jsonl"))

    def subprocess_result(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        """Give each process a different number of samples to expose accidental weighting by sample count."""
        assert "REVIEW_GRAPH_USAGE_LEDGER" not in kwargs["env"]
        enabled = kwargs["env"]["PYTHON_JIT"] == "1"
        order.append("on" if enabled else "off")
        pair = (len(order) - 1) // 2
        # Unequal inner sample counts must not change each process's weight.
        trial = {
            "jit_available": True,
            "jit_enabled": enabled,
            **_worker_evidence(),
            "planner_seconds": [2.0, 4.0, 100.0] if pair == 0 else [8.0],
            "cold_replay_seconds": 6.0 if enabled else 3.0,
            "warm_replay_seconds": [2.0] if enabled else [4.0],
            "environment": {"executable": str(interpreter_directory / ".venv/bin/python"), "private_environment": False},
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(trial), "")

    monkeypatch.setattr(benchmark.subprocess, "run", subprocess_result)
    report = benchmark.run(output, 2, 1)
    assert order == ["off", "on", "on", "off"]
    assert report["pair_order"] == [{"pair_index": 0, "modes": ["off", "on"]}, {"pair_index": 1, "modes": ["on", "off"]}]
    assert report["results"]["off"]["planner"] == {"samples_seconds": [4.0, 8.0], "median_seconds": 6.0, "mad_seconds": 2.0}
    assert report["paired"]["cold_replay"]["on_minus_off"] == {"samples_seconds": [3.0, 3.0], "median_seconds": 3.0, "mad_seconds": 0.0}
    assert report["paired"]["warm_replay"]["on_over_off"] == {"samples": [0.5, 0.5], "median": 0.5, "mad": 0.0}
    assert report["paired"]["whole_process"]["on_minus_off"]["samples_seconds"] == [10.0, -40.0]
    persisted = json.loads((output / "report.json").read_text(encoding="utf-8"))
    assert persisted["schema_version"] == 2
    assert persisted["source_sha256"] == "unchanged"
    assert persisted["results"]["on"]["trials"][1]["pair_index"] == 1
    for mode in ("off", "on"):
        for trial in persisted["results"][mode]["trials"]:
            assert trial["environment"]["executable"] == f"{placeholder}/.venv/bin/python"
    assert len(list(output.glob("*/worker.stdout"))) == 4


def test_portable_report_preserves_unicode_and_surrogateescaped_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = tmp_path / "private-\udcff"
    monkeypatch.setattr(benchmark, "REPOSITORY", repository)
    executable = str(repository / "Zoë-\udcfe" / "python")
    benchmark.write_portable_report(tmp_path, {"root": str(repository), "executable": executable, "build": f"built with {executable}"})
    text = (tmp_path / "report.json").read_bytes().decode("utf-8")
    assert "Zoë" in text
    portable_executable = str(Path("$REPO") / "Zoë-\udcfe" / "python")
    assert json.loads(text) == {"root": "$REPO", "executable": portable_executable, "build": f"built with {portable_executable}"}


@pytest.mark.parametrize("failure", ["exit", "timeout"])
def test_worker_failure_retains_diagnostics_without_publishing_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    def fail(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        """Supply distinct process diagnostics for the timeout and nonzero-exit cases."""
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output=b"partial output", stderr=b"worker detail")
        return subprocess.CompletedProcess(argv, 7, "partial output", "worker detail")

    monkeypatch.setattr(benchmark.subprocess, "run", fail)
    monkeypatch.setattr(benchmark, "source_identity", lambda: "unchanged")
    output = tmp_path / "results"
    with pytest.raises(ValueError, match="diagnostics:") as error:
        benchmark.run(output, 2, 1)
    assert "worker detail" not in str(error.value)
    assert (output / "off-0/worker.stdout").read_bytes() == b"partial output"
    assert (output / "off-0/worker.stderr").read_bytes() == b"worker detail"
    assert not (output / "report.json").exists()
