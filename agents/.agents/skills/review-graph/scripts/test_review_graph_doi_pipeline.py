"""Offline execution across the real graph timing, parser and evidence boundaries."""

import json
import shlex
import subprocess
import sys
from argparse import Namespace
from dataclasses import replace
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest
import review_graph_runtime as runtime
from capture_scope import _scope_data
from review_graph_bootstrap import _capture_command, bootstrap_document
from review_graph_citations import DoiInputs, DoiPlan, DoiRequest, ParsedBibliography
from review_graph_plan import plan_doi_check, plan_from_document, validation_requirements_from_document
from review_graph_runtime import _parse_validation_additions
from review_graph_timing import timing_documents, verify_doi_receipt, verify_timing_receipts
from review_graph_validation_outputs import obligation_identity
from test_support_review_graph import ROUTING_CATALOG, SKILL_ROOT, _fixture_launches, _json_plan, _publish, _run_test_git, _sparse_plan_document
from test_support_review_graph_doi import CFF_CONTENT, README_CONTENT
from test_support_review_graph_evidence import _compact_audit_payload, _execution_payload
from test_support_review_graph_lifecycle import _baseline_planning_inputs


@pytest.mark.parametrize("canonical", [False, True])
def test_initial_and_canonical_checks_allocate_their_own_evidence(tmp_path: Path, *, canonical: bool) -> None:
    repo, store = tmp_path / "repo", tmp_path / "proof"
    repo.mkdir()
    store.mkdir()
    (repo / "README.md").write_bytes(README_CONTENT)
    inputs = {"markdown": "README.md"}
    if canonical:
        (repo / "CITATION.cff").write_bytes(CFF_CONTENT)
        inputs["citation_cff"] = "CITATION.cff"
    proposal = _sparse_plan_document()["validation_requirements"][0]
    proposal.update(
        doi_check=inputs,
        commands=[],
        expected_workspace_effects=[],
        canonical_recipe=None,
        isolation_root=str(store),
        working_directories=[str(repo)],
        requires_isolation=False,
    )
    document = {"validation_requirements": [proposal]}
    if canonical:
        document["software_doi_rechecks"] = [{"requirement_id": proposal["requirement_id"]}]
        (job,) = _parse_validation_additions(document, repo, [])
    else:
        (job,) = validation_requirements_from_document(document, repo)
        for invalid in ({"commands": {}}, {"allowed_artifacts": ""}, {"commands": ["check"]}, {"allowed_artifacts": [{"path": "caller.json"}]}):
            with pytest.raises(ValueError, match="planner-owned"):
                validation_requirements_from_document({"validation_requirements": [{**proposal, **invalid}]}, repo)
    assert job.doi_plan is not None
    malformed: Any = {"request": {}}
    with pytest.raises(ValueError, match="DOI plan"):
        replace(job, doi_plan=malformed)
    assert not job.commands
    assert job.execution_ids == (job.doi_plan.operation_id,)
    identity = runtime.asdict(job)
    rescheduled = {**identity, "execution_strategy": "continue-independent", "independence_basis": "Separate inputs", "dependency_policy": "independent"}
    assert obligation_identity(identity, str(repo)) == obligation_identity(rescheduled, str(repo))
    rescheduled["environment"] = "changed"
    assert obligation_identity(identity, str(repo)) != obligation_identity(rescheduled, str(repo))
    assert job.doi_plan.occurrences == (("10.5281/zenodo.123", 3),)
    (unit,), _ = runtime.coalesce_validation_requirements((job,))
    planned = runtime._PlannedValidation.parse(
        runtime._planned_validation_identity(unit), runtime._planned_validation_digest(unit), (Path(job.doi_plan.request.report),)
    )
    assert planned.operation == runtime._validation_unit(json.loads(json.dumps(runtime.asdict(unit)))).doi_plan == job.doi_plan
    assert (job.doi_plan.citation_digest is not None) is canonical
    (artifact,) = job.allowed_artifacts
    assert artifact.path == job.doi_plan.request.report
    assert Path(artifact.path).parent == store
    assert not list(store.iterdir())


def _plan(directory: Path, *, cff: bool = False) -> DoiPlan:
    inputs = {"markdown": "research & $notes > sample.md" if sys.platform != "win32" else "research & $notes ; sample.md"}
    content = b"Lee. Robust predicates. (2002). DOI: https://doi.org/10.1234/test"
    if cff:
        inputs["citation_cff"] = "citation file.cff"
        (directory / inputs["citation_cff"]).write_bytes(CFF_CONTENT)
        content = README_CONTENT
    (directory / inputs["markdown"]).write_bytes(content)
    source = DoiInputs.parse(inputs, directory)
    request = DoiRequest.reserve(source, store=directory, node_id="audit-1", requirement_id="sources")
    return DoiPlan.build(request, ParsedBibliography.read(source))


def _timer(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(SKILL_ROOT / "review-validator/scripts"))
    return import_module("run_timed")


def _change_inputs(failure: str, plan: DoiPlan, output: Path) -> None:
    if failure == "collision":
        output.write_bytes(b"retained")
    elif failure == "changed-md":
        Path(plan.request.markdown).write_bytes(Path(plan.request.markdown).read_bytes() + b" ")
    elif failure == "changed-cff":
        assert plan.request.citation_cff is not None
        Path(plan.request.citation_cff).write_bytes(CFF_CONTENT + b"\n")


@pytest.mark.parametrize("failure", ["changed-md", "changed-cff", "collision", "lookup", "match", "mismatch", "changed-launch", "replaced-launch"])
def test_python_doi_operation_keeps_bound_inputs_and_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    import doi_pipeline  # noqa: PLC0415 - loaded by the installed citation skill.

    run_timed = _timer(monkeypatch)

    plan = _plan(tmp_path, cff=failure == "changed-cff")
    output, raw = Path(plan.request.report), plan.to_document()
    dispatch = {
        "mode": "validation",
        "node_id": "check",
        "source_state": ["scope", "worktree", "repository"],
        "skill_path": str(SKILL_ROOT / "review-validator/SKILL.md"),
        "timing_prerequisite": {"manifest_path": str(tmp_path / "manifest.json")},
        "validation_unit": {"commands": [], "doi_plan": raw, "working_directories": [str(tmp_path)]},
    }
    with pytest.raises(ValueError, match="shell policy"):
        timing_documents(dispatch, {"shell_argv": ["/bin/sh", "-c"]})
    writes, manifest = timing_documents(dispatch, None)
    for path, content in writes.items():
        path.write_bytes(content)
    (launch,) = manifest["launches"]
    source, receipt = Path(launch["launch"]["path"]), Path(launch["receipt_path"])
    assert json.loads(source.read_bytes()) == {"schema_version": 1, "working_directory": str(tmp_path), "doi_plan": raw}
    _change_inputs(failure, plan, output)
    calls = []

    def fetch(doi: Any, _timeout: float) -> dict[str, Any]:
        assert Path.cwd() == tmp_path
        calls.append(doi.name)
        if failure == "lookup":
            raise TimeoutError
        return {
            "DOI": doi.name,
            "title": ["Robust predicates"],
            "author": [{"family": "Lee"}],
            "issued": {"date-parts": [[2003 if failure == "mismatch" else 2002]]},
        }

    execute = doi_pipeline.execute_doi
    monkeypatch.setattr(doi_pipeline, "execute_doi", lambda job: execute(job, fetcher=fetch))
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: pytest.fail("DOI operation launched a process"))
    argv = launch["execute_command"]
    args = argv[argv.index("--input") :]
    if failure in {"changed-launch", "replaced-launch"}:
        spec = json.loads(source.read_bytes())
        other = tmp_path / "different.json"
        if failure == "changed-launch":
            spec["doi_plan"]["request"]["report"] = str(other)
        else:
            del spec["doi_plan"]
            spec["argv"] = [sys.executable, "-V"]
        source.write_text(json.dumps(spec))
        assert run_timed.main(args) == 2
        assert calls == []
        assert not any(path.exists() for path in (receipt, output, other))
        return
    previous = Path.cwd()
    code = run_timed.main(args)
    assert Path.cwd() == previous
    start, finish = map(json.loads, receipt.read_bytes().splitlines())
    assert "argv" not in start
    assert start["doi_plan"] == raw
    assert code == finish["exit_code"]
    execution = {
        "command": plan.operation_id,
        "working_directory": str(tmp_path),
        "exit_code": code,
        "result": "failed" if code else "passed",
        "elapsed": f"{finish['elapsed_seconds']:.9f}s",
    }
    assert verify_timing_receipts(dispatch, [execution], blocked=False)[2]
    _assert_outcome(failure, calls, output, dispatch, execution)
    start["doi_plan"]["request"]["report"] = str(tmp_path / "changed.json")
    receipt.write_bytes(b"".join(json.dumps(event).encode() + b"\n" for event in (start, finish)))
    with pytest.raises(ValueError, match="differs from its launch"):
        verify_timing_receipts(dispatch, [execution], blocked=False)


def _assert_outcome(failure: str, calls: list[str], output: Path, dispatch: dict[str, Any], execution: dict[str, Any]) -> None:
    code = execution["exit_code"]
    if failure in {"changed-md", "changed-cff", "collision"}:
        assert code == 2
        assert not calls
        if failure == "collision":
            assert output.read_bytes() == b"retained"
        else:
            assert not output.exists()
    else:
        assert calls == ["10.1234/test"]
        assert code == int(failure != "match")
        (row,) = json.loads(output.read_bytes())["results"]
        assert row["status"] == {"match": "OK", "mismatch": "MISMATCH", "lookup": "FAIL"}[failure]
        output.write_bytes(output.read_bytes() + b" ")
        with pytest.raises(ValueError, match="report differs"):
            verify_timing_receipts(dispatch, [execution], blocked=False)


@pytest.mark.parametrize("error", [TypeError("private details"), KeyError("private details")])
def test_unexpected_doi_failure_finishes_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    import doi_pipeline  # noqa: PLC0415

    plan = _plan(tmp_path)
    timer = _timer(monkeypatch)

    def fail(_plan: DoiPlan) -> None:
        raise error

    monkeypatch.setattr(doi_pipeline, "execute_doi", fail)
    receipt = tmp_path / "timing"
    with receipt.open("x") as stream:
        assert timer.execute(timer.DoiLaunch(plan, str(tmp_path)), stream) == 2
    started, finished = map(json.loads, receipt.read_bytes().splitlines())
    assert started["event"] == "attempt-started"
    assert finished["event"] == "finished"
    assert finished["exit_code"] == 2
    assert finished["failure"] == {"diagnostic": type(error).__name__, "errno": None}
    assert "report_digest" not in finished
    assert not Path(plan.request.report).exists()


def test_lookup_preserves_planned_source_path(tmp_path: Path) -> None:
    from doi_pipeline import execute_doi  # noqa: PLC0415

    plan = _plan(tmp_path)
    source = Path(plan.request.markdown)
    content = source.read_bytes()

    def redirect(*_args: object) -> dict[str, Any]:
        source.rename(tmp_path / "moved.md")
        source.symlink_to("moved.md")
        raise TimeoutError

    execute_doi(plan, fetcher=redirect)
    (row,) = json.loads(Path(plan.request.report).read_bytes())["results"]
    assert row["source"] == {"path": str(source), "digest": runtime.digest_bytes(content)}


def test_report_survives_a_failed_final_receipt_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import doi_pipeline  # noqa: PLC0415 - loaded by the installed citation skill.

    plan = _plan(tmp_path)
    timer = _timer(monkeypatch)
    record = timer._record
    execute = doi_pipeline.execute_doi

    def fail_finish(stream: Any, event: dict[str, Any]) -> None:
        if event["event"] == "finished":
            raise PermissionError
        record(stream, event)

    monkeypatch.setattr(timer, "_record", fail_finish)
    monkeypatch.setattr(doi_pipeline, "execute_doi", lambda job: execute(job, fetcher=lambda *_: {}))
    receipt = tmp_path / "timing"
    with receipt.open("x") as stream, pytest.raises(PermissionError):
        timer.execute(timer.DoiLaunch(plan, str(tmp_path)), stream)
    assert json.loads(receipt.read_bytes())["event"] == "attempt-started"
    event = json.loads(capsys.readouterr().err)
    assert event["event"] == "finished"
    assert event["exit_code"] == 1
    saved = Path(plan.request.report).read_bytes()
    assert event["report_digest"] == runtime.digest_bytes(saved)
    execution = {"command": plan.operation_id, "working_directory": str(tmp_path), "exit_code": 1, "elapsed": f"{event['elapsed_seconds']}s"}
    with pytest.raises(ValueError, match="receipt"):
        verify_doi_receipt(plan, execution, receipt.read_text())
    with pytest.raises(ValueError, match="already exists"):
        execute(plan, fetcher=lambda *_: pytest.fail("must not repeat a sealed launch"))
    retry = plan_doi_check(plan.request.inputs, store=tmp_path / "retry", node_id="audit-1", requirement_id="sources")
    assert retry.request.report != plan.request.report
    assert execute(retry, fetcher=lambda *_: {}).exit_code == 1
    assert Path(plan.request.report).read_bytes() == saved


def test_resolver_interruption_leaves_the_reserved_report_available(tmp_path: Path) -> None:
    import doi_pipeline  # noqa: PLC0415 - loaded by the installed citation skill.

    plan = _plan(tmp_path)
    output = Path(plan.request.report)

    def interrupt(_doi: Any, _timeout: float) -> dict[str, Any]:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        doi_pipeline.execute_doi(plan, fetcher=interrupt)
    assert not output.exists()

    def collide(_doi: Any, _timeout: float) -> dict[str, Any]:
        output.write_bytes(b"other attempt")
        raise TimeoutError

    with pytest.raises(FileExistsError):
        doi_pipeline.execute_doi(plan, fetcher=collide)
    assert output.read_bytes() == b"other attempt"


def test_serialized_execution_cannot_be_submitted_as_input(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    proposal = _sparse_plan_document()["validation_requirements"][0]
    proposal.update(commands=[], doi_plan=plan.to_document(), working_directories=[str(tmp_path)], canonical_recipe=None, isolation_root=str(tmp_path))
    document = {"validation_requirements": [proposal]}
    with pytest.raises(ValueError, match="doi_plan"):
        validation_requirements_from_document(document, tmp_path)
    with pytest.raises(ValueError, match="doi_plan"):
        _parse_validation_additions(document, tmp_path, [])
    assert not Path(plan.request.report).exists()


def test_parser_snapshot_cannot_be_rebound_to_another_input(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    parsed = ParsedBibliography.read(plan.request.inputs)
    other = DoiRequest(str(tmp_path / "unrelated.md"), None, plan.request.report)
    with pytest.raises(ValueError, match="input paths"):
        DoiPlan.build(other, parsed)
    assert not Path(plan.request.report).exists()


@pytest.mark.parametrize(
    "claim",
    [
        "DOI: ⟨10.1234/unlinked⟩",
        "DOI: 10.1234/unlinked",
        "[**DOI:**](https://example.org)\n10.1234/unlinked",
        "⟨[10.1234/un](https://example.org)linked⟩",
        "**DOI**: ⟨**[10.1234/unlinked](https://example.org/)**⟩",
        "DOI: **https://doi.org/10.1234/unlinked**",
        "DOI: 10.1234/unlinked[here](https://example.org/)",
        "DOI: [⟨10.1234/unlinked⟩]",
        "**DOI**:\n  [10.1234/unlinked](https://example.org/)",
        "**DOI:** [⟨10.1234/unlinked⟩](https://example.org/)",
    ],
)
def test_rendered_doi_is_in_the_plan_and_report(tmp_path: Path, claim: str) -> None:
    import doi_pipeline  # noqa: PLC0415

    citation = "Lee. Predicates. (2002). "
    (tmp_path / "refs.md").write_text(f"{citation}DOI: https://doi.org/10.1234/linked\n\n{citation}{claim}.\n", encoding="utf-8")
    plan = plan_doi_check(DoiInputs.parse({"markdown": "refs.md"}, tmp_path), store=tmp_path, node_id="audit", requirement_id="refs")
    assert plan.occurrences == (("10.1234/linked", 1), ("10.1234/unlinked", 3 + claim.count("\n")))
    calls: list[str] = []

    def resolve(doi: Any, _timeout: float) -> dict[str, Any]:
        calls.append(doi.name)
        return {"DOI": "10.1234/linked", "author": [{"family": "Lee"}], "title": "Predicates", "issued": {"date-parts": [[2002]]}}

    result = doi_pipeline.execute_doi(plan, fetcher=resolve)
    assert calls == ["10.1234/linked", "10.1234/unlinked"]
    assert result.exit_code == 1
    rows = json.loads(Path(plan.request.report).read_bytes())["results"]
    assert [(row["line"], row["status"], row["mismatched_fields"]) for row in rows] == [(1, "OK", []), (3 + claim.count("\n"), "MISMATCH", ["doi"])]


def test_checker_has_no_executable_command_entry_point() -> None:
    import runpy  # noqa: PLC0415

    with pytest.raises(SystemExit, match="doi_check"):
        runpy.run_module("validate_reference_dois", run_name="__main__")


@pytest.mark.parametrize(
    "defect",
    [
        "boolean",
        "float",
        "second-mode",
        "missing-digest",
        "invalid-row",
        "mixed-result",
        "bad-report-digest",
        "failed-with-report",
        "missing-failure",
        "unknown-exit",
    ],
)
def test_receipt_matches_the_exact_admitted_launch(tmp_path: Path, defect: str) -> None:
    plan = _plan(tmp_path)
    doc = plan.to_document()
    start = {"schema_version": 1, "event": "attempt-started", "working_directory": str(tmp_path), "doi_plan": doc}
    digest = "sha256:" + "a" * 64
    finish = {"event": "finished", "elapsed_seconds": 1, "exit_code": 1, "command_started": True, "status": "completed", "report_digest": digest}
    job = {"command": plan.operation_id, "working_directory": str(tmp_path), "exit_code": 1, "result": "failed", "elapsed": "1s"}

    def receipt() -> str:
        return json.dumps(start) + "\n" + json.dumps(finish) + "\n"

    assert verify_doi_receipt(plan, job, receipt()) == digest
    if defect == "second-mode":
        start["argv"] = None
    elif defect == "mixed-result":
        finish["failure"] = {"diagnostic": "PermissionError", "errno": 1}
    elif defect == "bad-report-digest":
        finish["report_digest"] = "not a digest"
    elif defect == "failed-with-report":
        finish["exit_code"] = job["exit_code"] = 2
    elif defect in {"missing-failure", "unknown-exit"}:
        del finish["report_digest"]
        finish["exit_code"] = job["exit_code"] = 2 if defect == "missing-failure" else -1
    elif defect == "missing-digest":
        doc["markdown_digest"] = None
    elif defect == "invalid-row":
        doc["occurrences"] = [["10.1234/test"]]
    else:
        doc["occurrences"][0][1] = True if defect == "boolean" else 1.0
        requirement = {
            "requirement_id": "references",
            "owner": "reviewer",
            "reason": "Check references",
            "expected_evidence": "DOI report",
            "doi_plan": doc,
            "working_directory": str(tmp_path),
            "environment": "local",
            "dependency_policy": "stop-on-failure",
        }
        with pytest.raises(ValueError, match="DOI plan"):
            runtime._validation_records({"validation_requirements": [requirement]})
    with pytest.raises(ValueError, match="timing receipt"):
        verify_doi_receipt(plan, job, receipt())


@pytest.mark.parametrize("split", [1, 7, 10, 15, 19])
def test_rendered_identifier_spans_a_destination(tmp_path: Path, split: int) -> None:
    import doi_pipeline  # noqa: PLC0415

    short = "10.1234/example"
    full = short + "-long"
    link = f"[{full[:split]}](https://doi.org/{short}){full[split:]}"
    source = tmp_path / "refs.md"
    source.write_text(f"Lee. Robust predicates. (2002).\nDOI: ⟨{link}⟩", encoding="utf-8")
    plan = plan_doi_check(DoiInputs.parse({"markdown": source.name}, tmp_path), store=tmp_path, node_id="audit", requirement_id="refs")
    assert plan.occurrences == ((short, 2), (full, 2))

    def resolve(doi: Any, _timeout: float) -> dict[str, Any]:
        return {"DOI": doi.name, "author": [{"family": "Lee"}], "title": "Robust predicates", "issued": {"date-parts": [[2002]]}}

    outcome = doi_pipeline.execute_doi(plan, fetcher=resolve)
    assert outcome.exit_code == 1
    rows = json.loads(Path(plan.request.report).read_bytes())["results"]
    assert [(row["doi"], row["line"]) for row in rows] == [(short, 2), (full, 2)]
    assert rows[0]["mismatched_fields"] == ["doi"]
    assert full in rows[0]["message"]


@pytest.mark.parametrize("changed", ["state.rs", "CITATION.cff"])
def test_staged_doi_plan_rejects_unstaged_bibliography_or_cff(tmp_path: Path, changed: str) -> None:
    git, repo, template, _ = _baseline_planning_inputs(tmp_path)
    (repo / "state.rs").write_bytes(README_CONTENT)
    (repo / "CITATION.cff").write_bytes(CFF_CONTENT)
    _run_test_git(git, "-C", str(repo), "add", "state.rs", "CITATION.cff")
    check = template["validation_requirements"][0]
    check.update(
        doi_check={"markdown": "state.rs", "citation_cff": "CITATION.cff"},
        commands=[],
        canonical_recipe=None,
        requires_isolation=False,
        expected_workspace_effects=[],
        allowed_artifacts=[],
        isolation_root=str(tmp_path / "reports"),
    )
    (repo / changed).write_bytes((repo / changed).read_bytes().replace(b".123", b".456"))
    capture = _scope_data(git, repo, "staged", None, ())
    with pytest.raises(ValueError, match=f"DOI input differs from the staged capture: {changed}"):
        plan_from_document(bootstrap_document(capture, template), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repo)
    _run_test_git(git, "-C", str(repo), "add", changed)
    staged = _scope_data(git, repo, "staged", None, ())
    plan = plan_from_document(bootstrap_document(staged, template), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repo)
    job = plan.coalesced_validation_units[0].doi_plan
    assert job is not None
    snapshot = runtime.source_snapshot(staged)
    (repo / changed).write_bytes((repo / changed).read_bytes() + b"\n")
    with pytest.raises(ValueError, match="changed since planning"):
        runtime.require_captured_doi_inputs([job], snapshot)
    newer = DoiPlan.build(job.request, ParsedBibliography.read(job.request.inputs))
    with pytest.raises(ValueError, match="do not match the captured source"):
        runtime.require_captured_doi_inputs([newer], snapshot)


def _public_doi_job(tmp_path: Path, *, nested: bool = False, native_capture: bool = False) -> tuple[dict[str, Any], Namespace, dict[str, Any]]:
    """Plan and dispatch the public request without injecting a plan or extra artifacts."""
    git, repo, template, _ = _baseline_planning_inputs(tmp_path)
    bibliography = repo / ("docs/refs.md" if nested else "state.rs")
    if nested:
        bibliography.parent.mkdir()
        template["consulted_routers"].append("docs-review-orchestrator")
        for candidate in ("rust.api-docs", "docs.repository", "docs.scientific-software", "docs.rust-api", "docs.citations"):
            citations = candidate == "docs.citations"
            template["routing_overrides"].append(
                {
                    "catalog_id": candidate,
                    "owners": [candidate.split(".")[0]],
                    "review_surface": ["docs/refs.md"],
                    "disposition": "selected" if citations else "not-applicable",
                    "reason": "This standalone bibliography contains only journal citations.",
                    "applicability_evidence": ["docs/refs.md has one reference and no API or project instructions."],
                }
            )
        (repo / "state.rs").write_text("pub fn unrelated() {}\n")
    bibliography.write_text("Lee. Robust predicates. (2002). DOI: https://doi.org/10.1234/test")
    if nested:
        _run_test_git(git, "-C", str(repo), "add", "docs/refs.md")
    capture = _scope_data(git, repo, "baseline", None, ())
    store = tmp_path / "reports"
    requirement = template["validation_requirements"][0]
    requirement.update(
        doi_check={"markdown": bibliography.relative_to(repo).as_posix()},
        commands=[],
        canonical_recipe=None,
        requires_isolation=False,
        expected_workspace_effects=[],
        allowed_artifacts=[],
        isolation_root=str(store),
    )
    template["pre_review_validation_requirement_ids"] = [requirement["requirement_id"]]
    if nested:
        del requirement["commands"], requirement["working_directories"]
    else:
        requirement["working_directories"] = ["."]
    planning = bootstrap_document(capture, template)
    assert planning["validation_requirements"][0]["working_directories"] == ["."]
    plan = plan_from_document(planning, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repo)
    assert plan.dispatch_allowed, plan.blockers
    unit = plan.coalesced_validation_units[0]
    assert unit.doi_plan is not None
    assert unit.doi_plan.occurrences == (("10.1234/test", 1),)
    assert Path(unit.allowed_artifacts[0].path) == Path(unit.doi_plan.request.report)
    assert Path(unit.doi_plan.request.report).parent == store
    lifecycle = {"plan": _json_plan(plan), "source_state": list(runtime.source_snapshot(capture).source_state)}
    bindings = runtime.materialize_dispatches(
        {
            **lifecycle,
            "repository_root": str(repo),
            "authorization": "review-only",
            "artifact_store": str(tmp_path / "proof"),
            "state_verification_command": _capture_command(capture) if native_capture else "coordinator",
        }
    )
    args = Namespace(journal=tmp_path / "journal.jsonl", dispatches=tmp_path / "dispatch.json", current_capture=tmp_path / "current.json")
    args.dispatches.write_text(json.dumps(bindings))
    args.current_capture.write_text(json.dumps(capture))
    entry = next(item for item in bindings["dispatches"] if item["result_contract"] == "compact-validation")
    return lifecycle, args, entry


def test_followup_rechecks_same_bibliography_with_fresh_inputs_and_report(tmp_path: Path) -> None:
    lifecycle, _, _ = _public_doi_job(tmp_path)
    previous = runtime._graph_plan(lifecycle["plan"])
    (unit,) = previous.coalesced_validation_units
    assert unit.doi_plan is not None
    original = unit.doi_plan.request
    bibliography = Path(original.markdown)
    root = bibliography.parent
    bibliography.write_bytes(b"\n" + bibliography.read_bytes().replace(b"2002", b"2003"))
    other = root / "tool.py"
    other.write_bytes(bibliography.read_bytes())
    for path in (bibliography, other):
        plan = plan_doi_check(DoiInputs(str(path), None), store=tmp_path / "new", node_id="validation", requirement_id=unit.requirement_ids[0])
        assert plan.occurrences == (("10.1234/test", 2),)
        updated = replace(
            unit, doi_plan=plan, isolation_root=str(tmp_path / "new"), allowed_artifacts=(replace(unit.allowed_artifacts[0], path=plan.request.report),)
        )
        current = replace(previous, coalesced_validation_units=(updated,))
        if path == bibliography:
            runtime._require_followup_gates(previous, current, str(root))
        else:
            with pytest.raises(ValueError, match="rerun the original"):
                runtime._require_followup_gates(previous, current, str(root))


@pytest.mark.parametrize("native_capture", [False, True])
def test_late_doi_approval_requires_the_dispatched_source(tmp_path: Path, *, native_capture: bool) -> None:
    _lifecycle, args, _validator = _public_doi_job(tmp_path, native_capture=native_capture)
    entry = next(item for item in json.loads(args.dispatches.read_bytes())["dispatches"] if item["dispatch"]["mode"] == "audit")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    repository = Path(entry["dispatch"]["repository_root"])
    source = repository / "state.rs"
    original = source.read_bytes()
    target = Path(entry["worker_payload_path"])
    if native_capture:
        command = entry["dispatch"]["audit_observations"]["before"]["capture_command"]
        subprocess.run(shlex.split(command), check=True, capture_output=True, timeout=30)  # noqa: S603 - generated capture for this fixture.
    late = {
        "requirement_id": "late-bibliography",
        "owner": "review-validator",
        "reason": "Check cited metadata",
        "working_directory": str(repository),
        "environment": "isolated Python",
        "expected_evidence": "DOI report",
        "dependency_policy": "stop-on-failure",
        "doi_check": {"markdown": source.name},
    }
    content = json.dumps({**_compact_audit_payload(entry), "status": "completed", "validation_requirements": [late]}).encode()
    source.write_bytes(original.replace(b"10.1234/test", b"10.1234/other"))
    with pytest.raises(ValueError, match="captured source" if native_capture else "dispatched capture"):
        runtime.publish_worker_payload_bytes(contract, content)
    assert not target.exists()
    assert not runtime._doi_approval_path(target).exists()
    source.write_bytes(original)
    assert runtime.publish_worker_payload_bytes(contract, content)["status"] == "published"


def test_control_and_replay_leave_the_planned_doi_report_available(tmp_path: Path) -> None:
    lifecycle, args, entry = _public_doi_job(tmp_path)
    report = Path(entry["dispatch"]["validation_unit"]["doi_plan"]["request"]["report"])
    report.parent.mkdir(exist_ok=True)
    store = tmp_path / "control"
    request = {**lifecycle, "action": "stop", "reason": "Stop this review", "artifact_store": str(store)}
    args.output = report
    with pytest.raises(ValueError, match="retained review evidence"):
        runtime.review_control(request, args, operation_output_path=args.output)
    assert not report.exists()
    assert not store.exists()

    args.output = tmp_path / "result.json"
    stopped = runtime.review_control(request, args, operation_output_path=args.output)
    assert stopped["status"] == "stopped"
    assert args.output.read_bytes() == (json.dumps(stopped, indent=2, sort_keys=True) + "\n").encode()
    args.output = report
    with pytest.raises(ValueError, match="retained review evidence"):
        runtime.review_control(request, args, operation_output_path=args.output)
    assert not report.exists()


def _observe_public_job(entry: dict[str, Any], phase: str) -> dict[str, Any]:
    observation = entry["dispatch"]["validation_observations"][phase]
    for field in ("capture_command", "workspace_command"):
        argv = observation[field]
        assert isinstance(argv, list)
        subprocess.run(argv, check=True, capture_output=True, timeout=30)  # noqa: S603 - native fixture argv
    return observation


def _publish_doi_outcome(entry: dict[str, Any], outcome: str, report: Path, finished: dict[str, Any]) -> None:
    code = finished["exit_code"]
    payload = _execution_payload(entry, "failed" if code else "passed", code, f"{finished['elapsed_seconds']}s")
    if code == 2:
        payload["failure_kind"] = "source" if outcome == "no-report" else "infrastructure"
        payload["executions"][0]["evidence"] = finished["failure"]["diagnostic"]
    else:
        payload["executions"][0]["artifact_paths"] = [str(report)]
        if code:
            payload["failure_kind"] = "source" if outcome in {"misclassified", "staged-source"} else outcome
    _publish(entry, payload)


@pytest.mark.parametrize("outcome", ["denied", "occupied", "no-report", "pass", "source", "staged-source", "inconclusive", "misclassified"])
def test_public_doi_staging_and_permission_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    import doi_pipeline  # noqa: PLC0415

    permission_denied = outcome in {"denied", "occupied", "no-report"}
    lifecycle, args, entry = _public_doi_job(tmp_path, nested=outcome == "staged-source")
    dispatch = entry["dispatch"]
    node = entry["node_id"]
    view = json.loads(Path(entry["worker_execution_path"]).read_bytes())["dispatch"]
    assert "state_verification_command" not in view
    assert view["validation_observations"] == dispatch["validation_observations"]
    assert json.loads(view["validation_unit"]["capture_command"]) == view["validation_observations"]["before"]["capture_command"][:-2]
    (launch,) = _fixture_launches(entry)
    report = Path(dispatch["validation_unit"]["doi_plan"]["request"]["report"])
    before = _observe_public_job(entry, "before")
    execute = doi_pipeline.execute_doi

    def run(plan: DoiPlan) -> Any:
        if permission_denied:
            raise PermissionError(13, "Permission denied")

        def resolve(doi: Any, _timeout: float) -> dict[str, Any]:
            if outcome in {"inconclusive", "misclassified"}:
                raise TimeoutError
            year = 2003 if outcome in {"source", "staged-source"} else 2002
            return {"DOI": doi.name, "title": ["Robust predicates"], "author": [{"family": "Lee"}], "issued": {"date-parts": [[year]]}}

        return execute(plan, fetcher=resolve)

    monkeypatch.setattr(doi_pipeline, "execute_doi", run)
    argv = launch["execute_command"]
    code = _timer(monkeypatch).main(argv[argv.index("--input") :])
    assert code == (2 if permission_denied else int(outcome != "pass"))
    receipt = Path(launch["receipt_path"]).read_bytes()
    if outcome == "staged-source":
        _run_test_git("git", "-C", dispatch["repository_root"], "add", "state.rs")
    after = _observe_public_job(entry, "after")
    _publish_doi_outcome(entry, outcome, report, json.loads(receipt.splitlines()[1]))
    if outcome == "staged-source":
        runtime.append_journal_event(args.journal, lifecycle, runtime.JournalEventRequest(node, "in-flight"))
        request = {
            **lifecycle,
            "journal_path": str(args.journal),
            "dispatches_path": str(args.dispatches),
            "previous_capture": json.loads(Path(before["capture_path"]).read_bytes()),
            "new_capture": json.loads(Path(after["capture_path"]).read_bytes()),
            "artifact_store": str(tmp_path / "continued"),
        }
        resume = Namespace(operation="resume-after-external-metadata", output=report)
        with pytest.raises(ValueError, match="retained review evidence"):
            runtime._json_operation_output(request, resume)
        assert not (tmp_path / "continued").exists()
        resume.output = tmp_path / "resumed.json"
        result = runtime._json_operation_output(request, resume)
        assert node in result["preserved_node_ids"]
        _assert_doi_staging(lifecycle, runtime._recovered_validation_entry(entry), report, outcome)
        return
    compile_args = Namespace(
        **vars(args),
        node_id=node,
        payload=None,
        status=None,
        limitation=None,
        output=tmp_path / "compiled.json",
        before_capture=Path(before["capture_path"]),
        after_capture=Path(after["capture_path"]),
        workspace_before=Path(before["workspace_path"]),
        workspace_after=Path(after["workspace_path"]),
    )
    if outcome == "no-report":
        with pytest.raises(ValueError, match="a DOI source failure requires a completed report"):
            runtime._compile_node_from_files(lifecycle, compile_args)
        return
    runtime._compile_node_from_files(lifecycle, compile_args)
    if permission_denied:
        _assert_doi_recovery(lifecycle, entry, args, receipt, occupied=outcome == "occupied")
    else:
        _assert_retained_preflight(lifecycle, args, entry)
        _assert_doi_staging(lifecycle, entry, report, outcome)


def _assert_retained_preflight(lifecycle: dict[str, Any], args: Namespace, entry: dict[str, Any]) -> None:
    """Only a journal-bound accepted execution can occupy a planned report during preflight."""
    request = {
        "plan": lifecycle["plan"],
        "repository_root": entry["dispatch"]["repository_root"],
        "cache_paths": [],
        "command_policy": [],
        "execution_prerequisites": [{"node_id": entry["node_id"], "executables": [sys.executable], "native_available": True, "reason": "fixture"}],
    }
    fresh = runtime.preflight_validation(request)
    assert any("already exists" in issue for issue in fresh["units"][0]["configuration_errors"])
    request["continuation"] = {"dispatches_path": str(args.dispatches), "journal_path": str(args.journal.with_suffix(".empty"))}
    assert runtime.preflight_validation(request)["status"] == "blocked"
    request["continuation"] = {"dispatches_path": str(args.dispatches), "journal_path": str(args.journal)}
    retained = runtime.preflight_validation(request)
    assert retained["status"] == "ready", retained
    assert retained["units"][0]["configuration_errors"] == []


def _assert_doi_recovery(lifecycle: dict[str, Any], entry: dict[str, Any], args: Namespace, receipt: bytes, *, occupied: bool) -> None:
    node = entry["node_id"]
    report = Path(entry["dispatch"]["validation_unit"]["doi_plan"]["request"]["report"])
    observations = entry["dispatch"]["validation_observations"]
    before, after = observations["before"], observations["after"]
    finished = json.loads(receipt.splitlines()[1])
    tmp_path = args.journal.parent
    request = {
        **lifecycle,
        "node_id": node,
        "artifact_store": str(tmp_path / "retry"),
        "failure_kind": "executor-permission",
        "checks_started": True,
        "environment": "permitted executor",
        "remedy": "Use the permitted executor.",
        "reason": "The DOI operation was denied.",
        "permission_change": "executor permission granted",
        "executor_permissions": "require_escalated",
        "failure_evidence": {
            "before_capture": before["capture_path"],
            "after_capture": after["capture_path"],
            "workspace_before": before["workspace_path"],
            "workspace_after": after["workspace_path"],
            "diagnostic": finished["failure"]["diagnostic"],
        },
    }
    if occupied:
        _assert_occupied_report_blocks_recovery(request, args, report)
    else:
        args.output = report
        with pytest.raises(ValueError, match="retained review evidence"):
            runtime.recover_validation_execution(request, args)
        assert not (tmp_path / "retry").exists()
        args.output = tmp_path / "recovered.json"
        recovered = runtime.recover_validation_execution(request, args)
        assert Path(recovered["dispatches_path"]).is_file()
        assert next((tmp_path / "retry").glob("execution-history-*/failure.jsonl")).read_bytes() == receipt
        assert not report.exists()


def _assert_occupied_report_blocks_recovery(request: dict[str, Any], args: Namespace, report: Path) -> None:
    """A permission change cannot authorize reuse of a report slot that now holds evidence."""
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_bytes(b"retained")
    with pytest.raises(ValueError, match="already exists"):
        runtime.recover_validation_execution(request, args)
    assert report.read_bytes() == b"retained"


def _assert_doi_staging(lifecycle: dict[str, Any], entry: dict[str, Any], report: Path, outcome: str) -> None:
    """Keep a completed report during metadata reconciliation and invalidate it on source edits."""
    repo = Path(entry["dispatch"]["repository_root"])
    node = entry["node_id"]
    saved = report.read_bytes()
    record = runtime.load_validation_record(metadata_path=Path(entry["metadata_path"]), artifact_path=Path(entry["artifact_path"]))
    if outcome != "staged-source":
        _run_test_git("git", "-C", str(repo), "add", "state.rs")
    target = runtime.source_snapshot(_scope_data("git", repo, "baseline", None, ()))
    assert record.evidence.fingerprints.before != target.source_state
    assert (record.record.source_state == target.source_state) is (outcome == "staged-source")
    graph = runtime._graph_plan(lifecycle["plan"])
    if outcome == "misclassified":
        forged = {**record.to_document(), "failure_kind": "source", "doi_lookup_complete": True}
        with pytest.raises(ValueError, match="bound DOI lookup result"):
            replace(record, report_json=json.dumps(forged))
    if outcome in {"inconclusive", "misclassified"}:
        assert record.record.payload.failure_kind == "inconclusive"
        assert runtime.validation_applicability(record, target=target, current_unit=record.expectation.validation_unit)
        with pytest.raises(ValueError, match="requires a fresh plan"):
            runtime._require_repeatable_doi_plans(graph, {})
        assert report.read_bytes() == saved
        return
    assert not runtime.validation_applicability(record, target=target, current_unit=record.expectation.validation_unit)
    if outcome in {"source", "staged-source"}:
        validation: dict[str, Any] = {"node_id": node, "execution": "local", "status": "failed", "required": True}
        runtime._delivery_validation_blockers([validation], [record], {}, target)
        assert validation["scholarly_doi"]["evidence_id"] == record.record.evidence_id
        assert validation["scholarly_doi"]["checks"]
    original = record.record.source_inputs
    assert original is not None
    transition = record.evidence.fingerprints.metadata_transitions[-1] if outcome == "staged-source" else runtime.ExternalMetadataTransition(original, target)
    transition.verify()
    decisions = runtime._metadata_resume_decisions(graph, {node: "accepted"}, {node: record}, transition, require_current_validation=True)
    assert next(item for item in decisions if item["node_id"] == node)["disposition"] == "preserved"
    assert report.read_bytes() == saved
    unit = record.expectation.validation_unit
    assert unit.doi_plan is not None
    if outcome == "staged-source":
        directory, external = repo / "docs", repo.parent / "relocated-docs"
        directory.rename(external)
        directory.symlink_to(external, target_is_directory=True)
        linked = runtime.source_snapshot(_scope_data("git", repo, "baseline", None, ()))
        assert "docs" in linked.repository_symlink_paths
        assert runtime.validation_applicability(record, target=linked, current_unit=unit)
        directory.unlink()
        external.rename(directory)
    Path(unit.doi_plan.request.markdown).write_text("changed")
    changed = runtime.source_snapshot(_scope_data("git", repo, "baseline", None, ()))
    assert runtime.validation_applicability(record, target=changed, current_unit=record.expectation.validation_unit)
