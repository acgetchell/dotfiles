"""Declared caches stay bounded while source and ordinary output remain content-bound."""

import io
import json
import os
import shutil
import stat
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import pytest
from review_graph_plan import ValidationArtifact, _verified_artifact_status
from review_graph_runtime import (
    _require_unchanged_launch_workspace,
    _validation_artifacts_body,
    _validation_unit,
    _validation_workspace_audit,
    _workspace_content_digest,
    _workspace_snapshot,
    capture_workspace_snapshot,
    preflight_validation,
)
from test_support_review_graph import _run_test_git
from test_support_review_graph_integrity import fixture_digest
from test_support_review_graph_lifecycle import _baseline_mutation_fixture
from test_support_review_graph_scheduling import _preflight_request

if TYPE_CHECKING:
    from collections.abc import Iterator
    from contextlib import AbstractContextManager

    from review_graph_plan import ValidationUnit


def _cache_dispatch(tmp_path: Path, name: str, status: str) -> tuple[dict[str, Any], Path, Path]:
    """Set up a checkout and an isolated validation dispatch for observing the cache path."""
    git, repository, _template, _capture, plan = _baseline_mutation_fixture(tmp_path)
    (repository / ".gitignore").write_text(f"{name}/\n", encoding="utf-8")
    _run_test_git(git, "-C", str(repository), "add", ".gitignore")
    isolation = tmp_path / "external"
    cache = repository / name if status == "ignored" else isolation / name
    cache.mkdir(parents=True)
    raw_path = name if status == "ignored" else str(cache)
    status_source, status_rule = _verified_artifact_status(raw_path, status, repository, str(isolation))
    artifact = ValidationArtifact(path=raw_path, kind="cache", repository_status=status, status_source=status_source, status_rule=status_rule)
    unit = replace(plan.coalesced_validation_units[0], allowed_artifacts=(artifact,), expected_workspace_effects=(raw_path,), isolation_root=str(isolation))
    return {"repository_root": str(repository), "validation_unit": json.loads(json.dumps(asdict(unit)))}, cache, repository


@pytest.mark.parametrize(("name", "status"), [(".uv-cache", "ignored"), (".research-repo-tools", "ignored"), ("application-wheel-store", "outside-repository")])
def test_declared_cache_roots_never_read_nested_directories_or_contents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, status: str) -> None:
    dispatch, cache, _repository = _cache_dispatch(tmp_path, name, status)
    nested = cache / "packages" / "unpacked" / "payload"
    nested.parent.mkdir(parents=True)
    nested.write_bytes(b"cache payload must not be read")
    original_open, original_scandir = Path.open, os.scandir
    scanned: list[Path] = []

    def guarded_open(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if "r" in mode and path.is_relative_to(cache):
            msg = "declared cache payload must not be read"
            raise AssertionError(msg)
        return original_open(path, mode, *args, **kwargs)

    def guarded_scandir(path: str | Path) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
        """Record scans of the cache root and detect any attempt to descend into its children."""
        candidate = Path(path)
        if candidate.is_relative_to(cache):
            scanned.append(candidate)
            if candidate != cache:
                msg = "declared cache descendants must not be traversed"
                raise AssertionError(msg)
        return original_scandir(path)

    monkeypatch.setattr(Path, "open", guarded_open)
    monkeypatch.setattr(os, "scandir", guarded_scandir)
    snapshot = capture_workspace_snapshot(dispatch)

    assert scanned == [cache]
    assert snapshot["records"][0]["snapshot_mode"] == "bounded-directory-metadata-v3"
    assert snapshot["records"][0]["status"] == status
    assert snapshot["records"][0]["path"] == dispatch["validation_unit"]["allowed_artifacts"][0]["path"]


def test_declared_cache_binds_every_immediate_entry_outside_the_diagnostic_sample(tmp_path: Path) -> None:
    dispatch, cache, _repository = _cache_dispatch(tmp_path, "application-wheel-store", "outside-repository")
    for ordinal in range(300):
        (cache / f"artifact-{ordinal:03d}").write_text(str(ordinal), encoding="utf-8")
    fixed_timestamp_ns = 1_700_000_000_000_000_000
    os.utime(cache, ns=(fixed_timestamp_ns, fixed_timestamp_ns))
    before = capture_workspace_snapshot(dispatch)

    changed = cache / "artifact-299"
    changed.write_text("changed metadata beyond the first 256 entries", encoding="utf-8")
    os.utime(cache, ns=(fixed_timestamp_ns, fixed_timestamp_ns))
    after_metadata = capture_workspace_snapshot(dispatch)
    changed.rename(cache / "artifact-399")
    os.utime(cache, ns=(fixed_timestamp_ns, fixed_timestamp_ns))
    after_rename = capture_workspace_snapshot(dispatch)

    assert before["records"][0]["snapshot_mode"] == "bounded-directory-metadata-v3"
    assert before["records"][0]["digest"] != after_metadata["records"][0]["digest"]
    assert after_metadata["records"][0]["digest"] != after_rename["records"][0]["digest"]


def test_declared_cache_file_and_ordinary_report_directory_remain_content_hashed(tmp_path: Path) -> None:
    dispatch, cache, _repository = _cache_dispatch(tmp_path, "custom-cache", "outside-repository")
    cache.rmdir()
    cache.write_bytes(b"initial")
    before_file = capture_workspace_snapshot(dispatch)
    timestamp = cache.stat().st_mtime_ns
    cache.write_bytes(b"changed")
    os.utime(cache, ns=(timestamp, timestamp))
    after_file = capture_workspace_snapshot(dispatch)
    assert before_file["records"][0]["snapshot_mode"] == "content-sha256-v1"
    assert before_file["records"][0]["digest"] != after_file["records"][0]["digest"]

    cache.unlink()
    output = cache / "nested" / "report.json"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"initial")
    dispatch["validation_unit"]["allowed_artifacts"][0]["kind"] = "report"
    before_report = capture_workspace_snapshot(dispatch)
    timestamp = output.stat().st_mtime_ns
    output.write_bytes(b"changed")
    os.utime(output, ns=(timestamp, timestamp))
    after_report = capture_workspace_snapshot(dispatch)
    assert before_report["records"][0]["snapshot_mode"] == "recursive-content-sha256-v2"
    assert before_report["records"][0]["digest"] != after_report["records"][0]["digest"]


def test_cache_declaration_cannot_hide_tracked_source_tampering(tmp_path: Path) -> None:
    dispatch, cache, repository = _cache_dispatch(tmp_path, "source-cache", "ignored")
    source = cache / "nested" / "tracked.py"
    source.parent.mkdir()
    source.write_bytes(b"initial")
    # Use the fixture's tracked rule, while deliberately declaring a tracked tree as cache output.
    executable = shutil.which("git")
    assert executable is not None
    _run_test_git(executable, "-C", str(repository), "add", "-f", "source-cache/nested/tracked.py")
    before = capture_workspace_snapshot(dispatch)
    timestamps = {path: path.stat().st_mtime_ns for path in (source, source.parent, cache)}
    source.write_bytes(b"changed")
    for path, timestamp in timestamps.items():
        os.utime(path, ns=(timestamp, timestamp))
    after = capture_workspace_snapshot(dispatch)

    assert before["records"][0]["status"] == after["records"][0]["status"] == "tracked"
    assert before["records"][0]["snapshot_mode"] == "recursive-content-sha256-v2"
    assert before["records"][0]["digest"] != after["records"][0]["digest"]
    unit = _validation_unit(dispatch["validation_unit"])
    with pytest.raises(ValueError, match="tracked or nonignored repository paths"):
        _validation_workspace_audit({**dispatch, "workspace_before": before["records"], "workspace_after": after["records"]}, unit)


def test_coverage_products_stream_exact_bytes_and_detect_changes_to_retained_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dispatch, coverage, _repository = _cache_dispatch(tmp_path, "coverage", "ignored")
    history = coverage / "failed-runs" / "old"
    history.mkdir(parents=True)
    historical_file = history / "large-diagnostic"
    historical_file.write_bytes(b"retained diagnostic\n")
    report, database = coverage / "cobertura.xml", coverage / ".coverage"
    data = b"database" * 100_000
    database.write_bytes(data)
    unit = _validation_unit(dispatch["validation_unit"])
    outputs = tuple(replace(unit.allowed_artifacts[0], path=f"coverage/{file.name}", kind="coverage-product") for file in (report, database))
    unit = replace(unit, allowed_artifacts=outputs, expected_workspace_effects=tuple(item.path for item in outputs))
    dispatch["validation_unit"] = json.loads(json.dumps(asdict(unit)))
    read_sizes: list[int] = []
    original_open = Path.open

    class CountedFile(io.FileIO):
        @override
        def readinto(self, buffer: Any) -> int:
            count = super().readinto(buffer)
            assert isinstance(count, int)
            read_sizes.append(count)
            return count

        @override
        def read(self, size: int | None = -1, /) -> bytes:
            assert size is not None
            assert size >= 0, "coverage verification must use bounded reads"
            result = super().read(size)
            assert isinstance(result, bytes)
            read_sizes.append(len(result))
            return result

    def counted_open(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if mode == "rb" and path.is_relative_to(coverage):
            assert path in {database, report}, f"snapshot opened a retained payload: {path}"
            return CountedFile(path, mode)
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counted_open)
    before = capture_workspace_snapshot(dispatch)["records"]
    updated = b"<coverage/>\n"
    report.write_bytes(updated)
    after = capture_workspace_snapshot(dispatch)["records"]
    assert sum(read_sizes) == 2 * len(data) + len(updated)
    assert max(read_sizes) < len(data)
    records = {item["path"]: item for item in after}
    for output, content in ((outputs[0], updated), (outputs[1], data)):
        assert records[output.path]["digest"] == fixture_digest(content)
        assert records[output.path]["snapshot_mode"] == "content-sha256-v1"
    assert _validation_workspace_audit({**dispatch, "workspace_before": before, "workspace_after": after}, unit)["changed_paths"] == ["coverage/cobertura.xml"]
    with pytest.raises(ValueError, match="coverage product requires exact file content"):
        _validation_artifacts_body(unit, _workspace_snapshot({"workspace_after": before}, "workspace_after"), passed=True)
    substituted = [{**item, "snapshot_mode": records["coverage"]["snapshot_mode"]} if item["path"] == outputs[0].path else item for item in after]
    with pytest.raises(ValueError, match="requires an artifact snapshot"):
        _validation_artifacts_body(unit, _workspace_snapshot({"workspace_after": substituted}, "workspace_after"), passed=True)
    timestamp = report.stat().st_mtime_ns
    report.write_bytes(updated.upper())
    os.utime(report, ns=(timestamp, timestamp))
    rewritten = capture_workspace_snapshot(dispatch)["records"]
    assert _validation_workspace_audit({**dispatch, "workspace_before": after, "workspace_after": rewritten}, unit)["changed_paths"] == [
        "coverage/cobertura.xml"
    ]
    unexpected = coverage / "unexpected.txt"
    unexpected.write_bytes(b"undeclared")
    with pytest.raises(ValueError, match="unexpected workspace changes"):
        _validation_workspace_audit({**dispatch, "workspace_before": after, "workspace_after": capture_workspace_snapshot(dispatch)["records"]}, unit)
    unexpected.unlink()
    with historical_file.open("ab") as stream:
        stream.write(b"changed")
    with pytest.raises(ValueError, match="unexpected workspace changes"):
        _validation_workspace_audit({**dispatch, "workspace_before": after, "workspace_after": capture_workspace_snapshot(dispatch)["records"]}, unit)


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlinks retain literal target spelling")
@pytest.mark.parametrize("nested", [False, True])
def test_ordinary_output_distinguishes_link_spelling(tmp_path: Path, *, nested: bool) -> None:
    directory = tmp_path / "reports"
    directory.mkdir()
    link = directory / "link"
    output = directory if nested else link
    link.symlink_to("./missing")
    before = _workspace_content_digest(output)
    link.unlink()
    link.symlink_to("missing/")
    assert link.is_symlink()
    assert not link.exists()
    assert _workspace_content_digest(output)[1] != before[1]


def test_declared_cache_policy_preserves_symlink_identity_without_following_contents(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    payload = target / "payload"
    payload.write_bytes(b"initial")
    link = tmp_path / "custom-cache"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"Symlink creation unavailable: {error}")
    before = _workspace_content_digest(link, declared_cache=True)
    payload.write_bytes(b"changed")
    after_contents = _workspace_content_digest(link, declared_cache=True)
    link.unlink()
    link.symlink_to("different-target", target_is_directory=True)
    after_target = _workspace_content_digest(link, declared_cache=True)

    assert before == after_contents
    assert before[2] == after_target[2] == "symlink-target-v1"
    assert before[1] != after_target[1]


def _declare_ignored_coverage_products(dispatch: dict[str, Any], repository: Path, products: tuple[str, ...]) -> ValidationUnit:
    """Bind products to verified ignore rules and replace the fixture dispatch's validation unit."""
    artifacts = []
    for path in products:
        source, rule = _verified_artifact_status(path, "ignored", repository)
        artifacts.append(ValidationArtifact(path, "coverage-product", "ignored", source, status_rule=rule))
    unit = replace(_validation_unit(dispatch["validation_unit"]), allowed_artifacts=tuple(artifacts), expected_workspace_effects=products)
    dispatch["validation_unit"] = json.loads(json.dumps(asdict(unit)))
    return unit


@pytest.mark.parametrize("layout", ["repository-root", "allowed-directory", "ancestor-effect", "individual-file", "missing-directory"])
def test_preflight_checks_coverage_layout_without_inventory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str) -> None:
    dispatch, coverage, repository = _cache_dispatch(tmp_path, "coverage", "ignored")
    product = "report.xml" if layout == "repository-root" else "coverage/reports/report.xml"
    ignore_rule = product if layout in {"repository-root", "individual-file", "missing-directory"} else "coverage/"
    (repository / ".gitignore").write_text(ignore_rule + "\n", encoding="utf-8")
    unit = _declare_ignored_coverage_products(dispatch, repository, (product,))
    if layout == "allowed-directory":
        directory = replace(unit.allowed_artifacts[0], path="coverage/reports", kind="coverage")
        unit = replace(unit, allowed_artifacts=(*unit.allowed_artifacts, directory))
    elif layout == "ancestor-effect":
        unit = replace(unit, expected_workspace_effects=("coverage",))
    elif layout == "individual-file":
        (coverage / "reports").mkdir()
        (coverage / "reports" / "retained.xml").write_bytes(b"historical output")

    request = _preflight_request(repository)
    request["plan"]["coalesced_validation_units"][0].update(
        allowed_artifacts=[asdict(a) for a in unit.allowed_artifacts], expected_workspace_effects=list(unit.expected_workspace_effects)
    )

    def forbid_inventory(*_args: object) -> None:
        pytest.fail("preflight walked the retained coverage inventory")

    monkeypatch.setattr("review_graph_runtime._retained_tree_inventory", forbid_inventory)
    report = preflight_validation(request)
    if layout in {"individual-file", "missing-directory"}:
        assert report["status"] == "ready"
        assert not (repository / product).exists()
    else:
        assert report["status"] == "blocked"
        assert any("dedicated output directory" in error for error in report["units"][0]["configuration_errors"])


def test_coverage_inventory_respects_the_volumes_filename_lookup(tmp_path: Path) -> None:
    dispatch, coverage, repository = _cache_dispatch(tmp_path, "coverage", "ignored")
    stored = coverage / "Report.xml"
    stored.write_bytes(b"previous report")
    (coverage / "Native").mkdir()
    paths = ("coverage/report.xml", "coverage/native/detail/database")
    report, database = (repository / path for path in paths)
    shared_entry = report.exists()
    unit = _declare_ignored_coverage_products(dispatch, repository, paths)
    before = capture_workspace_snapshot(dispatch)["records"]
    report.write_bytes(b"updated report")
    database.parent.mkdir(parents=True)
    database.write_bytes(b"coverage data")
    after = capture_workspace_snapshot(dispatch)["records"]
    assert _validation_workspace_audit({**dispatch, "workspace_before": before, "workspace_after": after}, unit)["changed_paths"] == sorted(paths)
    assert stored.read_bytes() == (b"updated report" if shared_entry else b"previous report")


@pytest.mark.parametrize("link_kind", ["hardlink", "symlink"])
def test_coverage_inventory_keeps_separately_named_links(tmp_path: Path, link_kind: str) -> None:
    dispatch, coverage, repository = _cache_dispatch(tmp_path, "coverage", "ignored")
    stored, alternate_case = coverage / "Report.xml", coverage / "report.xml"
    stored.write_bytes(b"coverage data")
    declared = alternate_case if alternate_case.exists() else stored
    retained = coverage / "archive.xml" if alternate_case.exists() else alternate_case
    unit = _declare_ignored_coverage_products(dispatch, repository, (declared.relative_to(repository).as_posix(),))
    before = capture_workspace_snapshot(dispatch)["records"]
    if link_kind == "hardlink":
        retained.hardlink_to(stored)
    else:
        retained.symlink_to(stored)
    after = capture_workspace_snapshot(dispatch)["records"]
    with pytest.raises(ValueError, match="unexpected workspace changes"):
        _validation_workspace_audit({**dispatch, "workspace_before": before, "workspace_after": after}, unit)


@pytest.mark.parametrize("parent_status", ["ignored", "untracked", "tracked"])
def test_nested_coverage_products_preserve_retained_entries(tmp_path: Path, parent_status: str) -> None:
    dispatch, coverage, repository = _cache_dispatch(tmp_path, "coverage", "ignored")
    products = ("coverage/report.xml", "coverage/native/detail/database")
    if parent_status != "ignored":
        (repository / ".gitignore").write_text("\n".join(products) + "\n", encoding="utf-8")
    retained = coverage / "previous-report.txt"
    retained.write_bytes(b"retained diagnostic")
    if parent_status == "tracked":
        git = shutil.which("git")
        assert git is not None
        _run_test_git(git, "-C", str(repository), "add", "coverage/previous-report.txt")
    unit = _declare_ignored_coverage_products(dispatch, repository, products)
    before = capture_workspace_snapshot(dispatch)["records"]
    assert next(item for item in before if item["path"] == "coverage")["status"] == parent_status
    for path in products:
        product = repository / path
        product.parent.mkdir(parents=True, exist_ok=True)
        product.write_bytes(path.encode())
    after = capture_workspace_snapshot(dispatch)["records"]
    audit = _validation_workspace_audit({**dispatch, "workspace_before": before, "workspace_after": after}, unit)
    assert audit["changed_paths"] == sorted(products)
    snapshots = _workspace_snapshot({"workspace_after": after}, "workspace_after")
    for path in products:
        observed = snapshots[path]
        assert observed.status == "ignored"
        assert observed.digest == fixture_digest(path.encode())
        assert observed.exists
        assert observed.snapshot_mode == "content-sha256-v1"

    unexpected = coverage / "native" / "undeclared.txt"
    unexpected.write_bytes(b"extra")
    with pytest.raises(ValueError, match="unexpected workspace changes"):
        _validation_workspace_audit({**dispatch, "workspace_before": after, "workspace_after": capture_workspace_snapshot(dispatch)["records"]}, unit)
    unexpected.unlink()
    structural = coverage / "native"
    original_mode = stat.S_IMODE(structural.stat().st_mode)
    structural.chmod(original_mode ^ stat.S_IWUSR)
    with pytest.raises(ValueError, match="unexpected workspace changes"):
        _validation_workspace_audit({**dispatch, "workspace_before": after, "workspace_after": capture_workspace_snapshot(dispatch)["records"]}, unit)
    structural.chmod(original_mode)
    retained.write_bytes(b"changed diagnostic")
    with pytest.raises(ValueError, match="unexpected workspace changes"):
        _validation_workspace_audit({**dispatch, "workspace_before": after, "workspace_after": capture_workspace_snapshot(dispatch)["records"]}, unit)


@pytest.mark.parametrize("change", ["permissions", "replacement"])
def test_coverage_products_preserve_existing_root_identity(tmp_path: Path, change: str) -> None:
    dispatch, coverage, repository = _cache_dispatch(tmp_path, "coverage", "ignored")
    unit = _declare_ignored_coverage_products(dispatch, repository, ("coverage/report.xml",))
    report = coverage / "report.xml"
    report.write_bytes(b"<coverage/>")
    before = capture_workspace_snapshot(dispatch)["records"]
    mode = stat.S_IMODE(coverage.stat().st_mode)
    if change == "permissions":
        coverage.chmod(mode ^ stat.S_IWUSR)
    else:
        # Keep the old inode allocated and the report itself unchanged.
        previous = coverage.rename(tmp_path / "previous-coverage")
        coverage.mkdir()
        coverage.chmod(mode)
        (previous / report.name).rename(report)
    after = capture_workspace_snapshot(dispatch)["records"]
    coverage.chmod(mode)
    with pytest.raises(ValueError, match="unexpected workspace changes under coverage"):
        _validation_workspace_audit({**dispatch, "workspace_before": before, "workspace_after": after}, unit)


def test_coverage_products_create_the_ignored_directory_in_a_clean_checkout(tmp_path: Path) -> None:
    dispatch, coverage, repository = _cache_dispatch(tmp_path, "coverage", "ignored")
    coverage.rmdir()
    products = ("coverage/report.xml", "coverage/nested/database")
    unit = _declare_ignored_coverage_products(dispatch, repository, products)
    before = capture_workspace_snapshot(dispatch)["records"]
    assert not next(record for record in before if record["path"] == "coverage")["exists"]
    (coverage / "nested").mkdir(parents=True)
    parents = capture_workspace_snapshot(dispatch)["records"]
    audit = _validation_workspace_audit({**dispatch, "workspace_before": before, "workspace_after": parents}, unit)
    assert audit["changed_paths"] == []
    with pytest.raises(ValueError, match="unchanged validation workspace"):
        _require_unchanged_launch_workspace(audit)
    for path in products:
        (repository / path).write_bytes(b"data")
    after = capture_workspace_snapshot(dispatch)["records"]
    assert _validation_workspace_audit({**dispatch, "workspace_before": before, "workspace_after": after}, unit)["changed_paths"] == sorted(products)


def test_coverage_inventory_excludes_only_declared_isolated_effects(tmp_path: Path) -> None:
    dispatch, products, _repo = _cache_dispatch(tmp_path, "cov", "outside-repository")
    unit = _validation_unit(dispatch["validation_unit"])
    report = replace(unit.allowed_artifacts[0], path=str(products / "result.xml"), kind="coverage-product")
    unit = replace(
        unit, requires_isolation=True, working_directories=(str(products.parent),), allowed_artifacts=(report,), expected_workspace_effects=("cov/summary.txt",)
    )
    dispatch["validation_unit"] = json.loads(json.dumps(asdict(unit)))
    dispatch["workspace_before"] = capture_workspace_snapshot(dispatch)["records"]
    Path(report.path).write_bytes(b"<coverage/>")
    (products / "summary.txt").write_text("complete")
    dispatch["workspace_after"] = capture_workspace_snapshot(dispatch)["records"]
    assert _validation_workspace_audit(dispatch, unit)["changed_paths"] == sorted([report.path, "cov/summary.txt"])
    (products / "extra.txt").write_text("unexpected")
    dispatch["workspace_after"] = capture_workspace_snapshot(dispatch)["records"]
    with pytest.raises(ValueError, match="unexpected workspace changes"):
        _validation_workspace_audit(dispatch, unit)


def test_external_coverage_directory_alias_stays_bound_to_its_target(tmp_path: Path) -> None:
    dispatch, products, _repo = _cache_dispatch(tmp_path, "products", "outside-repository")
    alias = tmp_path / "output-alias"
    alias.symlink_to(products, target_is_directory=True)
    unit = _validation_unit(dispatch["validation_unit"])
    report = replace(unit.allowed_artifacts[0], path=str(alias / "report.xml"), kind="coverage-product")
    unit = replace(unit, allowed_artifacts=(report,), expected_workspace_effects=())
    dispatch["validation_unit"] = json.loads(json.dumps(asdict(unit)))
    products.rmdir()
    before = capture_workspace_snapshot(dispatch)["records"]
    assert not next(item for item in before if item["path"] == str(alias))["exists"]
    products.mkdir()
    (products / "report.xml").write_bytes(b"<coverage/>")
    after = capture_workspace_snapshot(dispatch)["records"]
    assert _validation_workspace_audit({**dispatch, "workspace_before": before, "workspace_after": after}, unit)["changed_paths"] == [report.path]
    other = products.with_name("other")
    other.mkdir()
    alias.unlink()
    alias.symlink_to(other, target_is_directory=True)
    with pytest.raises(ValueError, match="unexpected workspace changes"):
        _validation_workspace_audit({**dispatch, "workspace_before": after, "workspace_after": capture_workspace_snapshot(dispatch)["records"]}, unit)
    alias.unlink()
    alias.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="not under the dispatched isolation root"):
        capture_workspace_snapshot(dispatch)
