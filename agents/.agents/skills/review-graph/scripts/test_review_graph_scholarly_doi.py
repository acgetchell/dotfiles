"""Primary publication records reconcile dates without excusing wrong identities."""

import base64
import json
import runpy
import shutil
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from capture_scope import _scope_data
from review_graph_doi import (
    _command_inputs,
    _doi_output_error,
    _issuer_anchor,
    _primary_excerpt,
    _primary_publication_year,
    _scholarly_discrepancy,
    _source_row,
    _verify_primary,
    _verify_primary_author,
    captured_doi_inputs,
    captured_software_inputs,
    delivery_doi_review,
    validate_scholarly_doi_resolution,
)
from review_graph_plan import plan_from_document
from review_graph_reuse import regular_file_fingerprint, snapshot_fingerprint, source_snapshot
from review_graph_runtime import JournalEventRequest, append_journal_event, build_synthesis_bundle, compile_review, main, materialize_dispatches
from review_graph_schema import load_schema, schema_diagnostics
from review_graph_synthesis import validate_synthesis
from test_support_review_graph import ROUTING_CATALOG, SCHEMA_ROOT, SKILL_ROOT, _captured_rust_repository, _json_plan, _materialize, _sparse_plan_document
from test_support_review_graph_doi import CFF_CONTENT, _compile_validator, _fixture, _report_fixture_rows, _requirement, _save_report, _source_capture
from test_support_review_graph_evidence import _synthesis_payload
from test_support_review_graph_integrity import fixture_digest
from test_support_review_graph_lifecycle import _compile_repair_fixture_entry


def _scholarly_fixture(
    tmp_path: Path, *, mixed: bool = False, first_doi: str = "10.24033/rhm.30", first_resolver_url: str | None = None, adjacent: bool = False
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Bind original and verified DOI records to a scholarly citation and its captured source."""
    original, verified, _software = _fixture(tmp_path)
    prefix, separator = ("- ", "\n") if adjacent else ("", "\n\n")
    first_link = first_resolver_url or f"https://doi.org/{first_doi}"
    references = (
        f"{prefix}Brezinski. La méthode de Cholesky. (2005). DOI: {first_link}{separator}"
        f"{prefix}Golub, Van Loan. Matrix Computations. (2013). DOI: https://doi.org/10.56021/9781421407944\n"
    ).encode()
    if mixed:
        references += b"\nSee CITATION.cff for this software citation. DOI: https://doi.org/10.5281/zenodo.123\n"
    capture = _source_capture(tmp_path)
    capture["repository_path_fingerprints"]["README.md"] = regular_file_fingerprint("README.md", references)
    capture["repository_path_fingerprints"] = dict(sorted(capture["repository_path_fingerprints"].items()))
    capture["repository_state_fingerprint"] = snapshot_fingerprint(capture)
    source = {"path": str(tmp_path / "README.md"), "digest": fixture_digest(references), "content_base64": base64.b64encode(references).decode()}
    rows: list[dict[str, Any]] = []
    occurrences = []
    for doi, line, title, authors, local, resolved, url, authority in (
        (first_doi, 1, "La méthode de Cholesky", ["Brezinski"], "2005", "2018", f"https://www.numdam.org/articles/{first_doi}/", "journal-archive"),
        (
            "10.56021/9781421407944",
            2 if adjacent else 3,
            "Matrix Computations",
            ["Golub", "Van Loan"],
            "2013",
            "2012",
            "https://www.press.jhu.edu/books/title/10678/matrix-computations",
            "publisher",
        ),
    ):
        rows.append(
            {
                "doi": doi,
                "line": line,
                "status": "MISMATCH",
                "resolved_title": title,
                "resolved_authors": authors,
                "resolved_year": resolved,
                "resolved_container": None,
                "source": source,
                "local_years": [local],
                "mismatched_fields": ["year"],
                "title_score": 1.0,
                "author_score": 1.0,
                "date_provenance": {"issued": resolved},
            }
        )
        printed_doi = first_resolver_url if doi == first_doi and first_resolver_url is not None else doi
        excerpt = f"{', '.join(authors)}. {title}. Publication year {local}. DOI {printed_doi}."
        primary_path = tmp_path / f"primary-{line}.txt"
        primary_path.write_text(excerpt)
        occurrences.append(
            {
                "doi": doi,
                "line": line,
                "field": "year",
                "resolver_value": resolved,
                "disposition": "retain-local-publication-year",
                "reviewer": "fixture reviewer",
                "reason": "Primary publication record agrees with local year.",
                "primary_record": {
                    "path": str(primary_path),
                    "digest": fixture_digest(primary_path.read_bytes()),
                    "url": url,
                    "authority": authority,
                    "retrieved_on": "2026-10-07",
                    "doi": doi,
                    "title": title,
                    "authors": authors,
                    "publication_year": local,
                    "excerpt": excerpt,
                },
            }
        )
    for record in (original, verified):
        new_rows = deepcopy(rows)
        if mixed:
            old_rows = _report_fixture_rows(Path(record["artifacts"][0]["path"]))
            new_rows.append({**old_rows[0], "line": 5, "source": source})
        record["status"] = "failed"
        record["executions"][0].update(result="failed", exit_code=1)
        record["observed_source_state"] = list(source_snapshot(capture).source_state)
        record["artifacts"] = [_save_report(Path(record["artifacts"][0]["path"]), new_rows)]
        record["captured_doi_inputs"] = captured_doi_inputs(record, capture)
    resolution = {
        "reason": "Retain primary-supported publication dates.",
        "checks": [{"execution_index": 0, "original_report": original["artifacts"][0]["path"], "occurrences": occurrences}],
    }
    if mixed:
        resolution["checks"][0]["software_verification"] = {
            "evidence_id": verified["evidence_id"],
            "execution_index": 0,
            "report": verified["artifacts"][0]["path"],
        }
    return original, verified, resolution, capture


@pytest.mark.parametrize("cff", [b"title: 'Project: Scientific software'\n", CFF_CONTENT.replace(b"Getchell", b"Other")])
def test_report_cannot_supply_identity_missing_from_captured_cff(tmp_path: Path, cff: bytes) -> None:
    original, verified, resolution, capture = _scholarly_fixture(tmp_path, mixed=True)
    capture["repository_path_fingerprints"]["CITATION.cff"] = regular_file_fingerprint("CITATION.cff", cff)
    capture["repository_state_fingerprint"] = snapshot_fingerprint(capture)
    original["observed_source_state"] = verified["observed_source_state"] = list(source_snapshot(capture).source_state)
    report = Path(verified["artifacts"][0]["path"])
    rows = _report_fixture_rows(report)
    citation = rows[-1]["canonical_software"]
    citation.update(digest=fixture_digest(cff), content_base64=base64.b64encode(cff).decode())
    verified["artifacts"] = [_save_report(report, rows)]
    assert captured_software_inputs(verified, capture) == {}
    # Previously accepted digest bindings also require corroboration at synthesis.
    verified["captured_software_inputs"] = {citation["path"]: citation["digest"]}
    with pytest.raises(ValueError, match="captured CFF bytes"):
        validate_scholarly_doi_resolution(resolution, original, {verified["evidence_id"]: verified})


@pytest.mark.parametrize("field", ["source", "canonical_software"])
@pytest.mark.parametrize("defect", ["missing", "wrong-bytes", "invalid-base64", "unknown-digest"])
def test_compact_report_rejects_invalid_referenced_capture(tmp_path: Path, field: str, defect: str) -> None:
    original, verified, resolution, capture = _scholarly_fixture(tmp_path, mixed=True)
    path = Path(verified["artifacts"][0]["path"])
    report = json.loads(path.read_bytes())
    reference = report["results"][-1][field]
    digest = reference["digest"]
    if defect == "missing":
        del report["captures"][digest]
    elif defect == "unknown-digest":
        reference["digest"] = "sha256:" + "0" * 64
    else:
        report["captures"][digest] = "!" if defect == "invalid-base64" else base64.b64encode(b"other bytes").decode()
    verified["artifacts"] = [_save_report(path, report)]
    assert captured_software_inputs(verified, capture) == {}
    assert captured_doi_inputs(verified, capture) == {}
    with pytest.raises(ValueError, match=r"capture|base64"):
        validate_scholarly_doi_resolution(resolution, original, {verified["evidence_id"]: verified})


def test_compact_followup_requires_the_recorded_markdown_binding(tmp_path: Path) -> None:
    original, verified, resolution, _capture = _scholarly_fixture(tmp_path, mixed=True)
    path = Path(verified["artifacts"][0]["path"])
    del verified["captured_doi_inputs"]
    with pytest.raises(ValueError, match="differs from captured Markdown source"):
        validate_scholarly_doi_resolution(resolution, original, {verified["evidence_id"]: verified})


def test_scholarly_source_uses_complete_checker_occurrences(tmp_path: Path) -> None:
    content = "DOI: [10.1234/straße%62](https://example.org/work).\n".encode()
    markdown = tmp_path / "README.md"
    row = {"line": 1, "doi": "10.1234/stra%C3%9Fe%2562"}
    row["source"] = {"path": str(markdown), "digest": fixture_digest(content), "content_base64": base64.b64encode(content).decode()}
    original = {"captured_doi_inputs": {str(markdown): fixture_digest(content)}}
    assert _source_row(row, markdown, original)["local_years"] == []
    for other in ("10.1234/strasse%2562", "10.1234/stra%C3%9Feb", "10.1234/stra"):
        with pytest.raises(ValueError, match="DOI occurrence is absent"):
            _source_row({**row, "doi": other}, markdown, original)


def _checker_report(markdown: str, rows: list[dict[str, Any]], source: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Run the citation checker against fixture lookup results and attach the source to every row."""
    checker_path = SKILL_ROOT / "scientific-citation-audit" / "scripts" / "validate_reference_dois.py"
    monkeypatch.syspath_prepend(str(checker_path.parent))
    checker = runpy.run_path(str(checker_path))
    resolved = {
        row["doi"]: {
            "title": row["resolved_title"],
            "author": [{"family": name} for name in row["resolved_authors"]],
            "issued": {"date-parts": [[int(row["resolved_year"])]]},
            **{key: {"date-parts": [[int(value)]]} for key, value in row.get("date_provenance", {}).items()},
        }
        for row in rows
    }
    results = checker["validate_entries"](checker["extract_entries"](markdown), 1.0, 0.45, lambda doi, _timeout: resolved[doi.value])
    return [{**result.to_json_object(), "source": source} for result in results]


def _save_captured_report(record: dict[str, Any], capture: dict[str, Any], rows: list[dict[str, Any]], references: bytes) -> None:
    """Bind the checker report to the fixture's exact README bytes and refreshed source state."""
    record["artifacts"] = [_save_report(Path(record["artifacts"][0]["path"]), rows)]
    capture["repository_path_fingerprints"]["README.md"] = regular_file_fingerprint("README.md", references)
    capture["repository_state_fingerprint"] = snapshot_fingerprint(capture)
    record["observed_source_state"] = list(source_snapshot(capture).source_state)
    record["captured_doi_inputs"] = captured_doi_inputs(record, capture)


def _publisher_title_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str]:
    """Bind the failed bibliography and passing README to separate outputs in one validator."""
    doi = "10.1016/S0195-6698(13)80080-7"
    title = "PL Homeomorphic Manifolds Are Equivalent by Elementary Shellings"
    deposited = "P.L. Homeomorphic Manifolds are Equivalent by Elementary 5hellingst"
    original, _, resolution, capture = _scholarly_fixture(tmp_path, first_doi=doi)
    check = resolution["checks"][0]
    occurrence = check["occurrences"][0]
    check["occurrences"] = [occurrence]
    occurrence.update(field="title", resolver_value=deposited, disposition="retain-local-title", reason="Publisher confirms the printed title.")
    primary = occurrence["primary_record"]
    excerpt = f"Udo Pachner. {title}. Publication year 1991. DOI {doi}."
    Path(primary["path"]).write_text(excerpt)
    primary.update(
        authority="publisher",
        url="https://www.sciencedirect.com/science/article/pii/S0195669813800807",
        title=title,
        authors=["Udo Pachner"],
        publication_year="1991",
        excerpt=excerpt,
        digest=fixture_digest(excerpt.encode()),
    )
    text = f'- Pachner, U. "{title}." *European Journal of Combinatorics* 12, no. 2 (1991): 129-145. DOI: [{doi}](https://doi.org/{doi})'
    source = {"path": str(tmp_path / "REFERENCES.md"), "digest": fixture_digest(text.encode()), "content_base64": base64.b64encode(text.encode()).decode()}
    rows = _checker_report(text, [{"doi": doi, "resolved_title": deposited, "resolved_authors": ["Pachner"], "resolved_year": "1991"}], source, monkeypatch)
    (row,) = rows
    assert row["status"] == "INSUFFICIENT_CONTEXT"
    assert "author/title boundary" in row["message"]
    capture["repository_path_fingerprints"]["REFERENCES.md"] = regular_file_fingerprint("REFERENCES.md", text.encode())
    capture["repository_selection_paths"].append("REFERENCES.md")
    capture["repository_state_fingerprint"] = snapshot_fingerprint(capture)
    original["observed_source_state"] = list(source_snapshot(capture).source_state)
    original["artifact_digest"] = fixture_digest(b"compiled validator")
    bibliography = Path(check["original_report"])
    readme = tmp_path / "readme.json"
    readme_rows = _report_fixture_rows(bibliography)
    readme_source = readme_rows[0]["source"]
    for item in readme_rows:
        year = item["local_years"][0]
        item.update(status="OK", mismatched_fields=[], resolved_year=year, date_provenance={"issued": year})
    original["artifacts"] = [_save_report(bibliography, rows), _save_report(readme, readme_rows)]
    failed = original["executions"][0]
    failed["command"] = f"uv run --locked python -B validate_reference_dois.py REFERENCES.md --json > '{bibliography}'"
    original["executions"].append(
        {**failed, "command": f"validate_reference_dois.py README.md --json > '{readme}'", "artifact_paths": [str(readme)], "result": "passed", "exit_code": 0}
    )
    original["captured_doi_inputs"] = captured_doi_inputs(original, capture)
    assert original["captured_doi_inputs"] == {source["path"]: source["digest"], readme_source["path"]: readme_source["digest"]}
    return original, resolution, row, text


def test_publisher_title_disposition_binds_only_the_failed_bibliography(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original, resolution, row, text = _publisher_title_fixture(tmp_path, monkeypatch)
    check = resolution["checks"][0]
    occurrence = check["occurrences"][0]
    primary = occurrence["primary_record"]
    bibliography, readme = (Path(item["path"]) for item in original["artifacts"])
    before = deepcopy(original)
    review = delivery_doi_review(original, resolution, {})
    assert review["reconciled"], review
    assert review["checks"][0]["original_report"] == str(bibliography)
    assert original == before
    check["original_report"] = str(readme)
    assert not delivery_doi_review(original, resolution, {})["reconciled"]
    check["original_report"] = str(bibliography)
    for change in ({"authority": "author"}, {"doi": "10.1016/other"}, {"authors": ["Other"]}, {"publication_year": "1992"}):
        occurrence["primary_record"] = {**primary, **change}
        assert not delivery_doi_review(original, resolution, {})["reconciled"]
    abbreviated = tmp_path / "abbreviated.txt"
    abbreviated.write_text(primary["excerpt"].replace("Udo", "U"))
    occurrence["primary_record"] = {
        **primary,
        "authors": ["U Pachner"],
        "path": str(abbreviated),
        "digest": fixture_digest(abbreviated.read_bytes()),
        "excerpt": abbreviated.read_text(),
    }
    assert not delivery_doi_review(original, resolution, {})["reconciled"]
    occurrence["primary_record"] = primary
    for change in ({"resolved_authors": ["Other"]}, {"resolved_year": None}, {"local_claims": "Other, A. and " + text}, {"resolved_title": primary["title"]}):
        with pytest.raises(ValueError, match="author disposition"):
            _verify_primary({**row, "local_claims": text, **change}, occurrence)
    bibliography.write_text("{}")
    assert not delivery_doi_review(original, resolution, {})["reconciled"]


@pytest.mark.parametrize(
    ("byline", "resolved", "publisher", "supported"),
    [
        ("Doe, Jane", ["Doe"], ["Jane Doe"], True),
        ("García Márquez, Gabriel", ["GARCÍA MÁRQUEZ"], ["Gabriel García Márquez"], True),
        ("García Márquez, Gabriel", ["Márquez"], ["Gabriel García Márquez"], False),
        ("García Márquez, Gabriel", ["García Márquez"], ["Gabriel Márquez"], False),
        ("García Márquez, Gabriel", ["García", "Márquez"], ["Gabriel García Márquez"], False),
        ("Doe and Roe, Jane", ["Doe and Roe"], ["Jane Doe and Roe"], False),
        ("Doe et al, Jane", ["Doe et al"], ["Jane Doe et al"], False),
    ],
)
def test_title_disposition_requires_one_complete_family_name(byline: str, resolved: list[str], publisher: list[str], supported: bool) -> None:
    title = "An example of a corrected title"
    deposited = "An example of a corected title"
    occurrence = {
        "field": "title",
        "disposition": "retain-local-title",
        "resolver_value": deposited,
        "primary_record": {"authors": publisher, "title": title, "publication_year": "2020"},
    }
    row = {
        "local_claims": f'{byline}. "{title}." Journal, 2020.',
        "resolved_authors": resolved,
        "resolved_title": deposited,
        "resolved_year": "2020",
        "local_years": ["2020"],
        "title_score": 0.9,
        "author_score": None,
        "mismatched_fields": [],
        "status": "INSUFFICIENT_CONTEXT",
    }
    if supported:
        _verify_primary_author(row, occurrence)
    else:
        with pytest.raises(ValueError, match="author disposition"):
            _verify_primary_author(row, occurrence)


@pytest.mark.parametrize("first_doi", ["10.1007/example", "10.12345/paper.2018"])
@pytest.mark.parametrize("adjacent", [False, True])
def test_checker_output_reconciles_doi_digits_and_adjacent_items(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_doi: str, adjacent: bool) -> None:
    original, _verified, resolution, _capture = _scholarly_fixture(tmp_path, first_doi=first_doi, adjacent=adjacent)
    rows = _report_fixture_rows(Path(original["artifacts"][0]["path"]))
    source = rows[0]["source"]
    markdown = base64.b64decode(source["content_base64"]).decode()
    reported = _checker_report(markdown, rows, source, monkeypatch)
    assert [row["local_years"] for row in reported] == [["2005"], ["2013"]]
    original["artifacts"] = [_save_report(Path(original["artifacts"][0]["path"]), reported)]
    validate_scholarly_doi_resolution(resolution, original, {original["evidence_id"]: original})


@pytest.mark.parametrize(("title", "observed_years"), [("Accurate Sum and Dot Product", ["2005"]), ("A survey of 1955\u20131988", ["1955", "1988", "2005"])])
def test_issue_year_reconciles_with_four_digit_pages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, title: str, observed_years: list[str]) -> None:
    doi = "10.1137/030601818"
    original, _, resolution, capture = _scholarly_fixture(tmp_path, first_doi=doi)
    occurrence = resolution["checks"][0]["occurrences"][0]
    resolution["checks"][0]["occurrences"] = [occurrence]
    authors = ["Ogita", "Rump", "Oishi"]
    markdown = (
        f'Ogita, Takeshi, Siegfried M. Rump, and Shin\'ichi Oishi. "{title}." *SIAM Journal on Scientific Computing* '
        f"26.6 (2005): 1955\u20131988. [DOI](https://doi.org/{doi})."
    )
    content = markdown.encode()
    source = {"path": str(tmp_path / "README.md"), "digest": fixture_digest(content), "content_base64": base64.b64encode(content).decode()}
    resolver = {
        "doi": doi,
        "resolved_authors": authors,
        "resolved_title": title,
        "resolved_year": "2005",
        "date_provenance": {"published-online": "2006", "published-print": "2005"},
    }
    rows = _checker_report(markdown, [resolver], source, monkeypatch)
    assert rows[0]["local_years"] == observed_years
    _save_captured_report(original, capture, rows, content)
    primary = occurrence["primary_record"]
    excerpt = f"{', '.join(authors)}. {title}. Published in print 2005. DOI {doi}."
    primary.update(
        authors=authors, title=title, excerpt=excerpt, digest=fixture_digest(excerpt.encode()), url=f"https://epubs.siam.org/doi/{doi}", authority="publisher"
    )
    Path(primary["path"]).write_bytes(excerpt.encode())
    occurrence.update(resolver_value="2006", resolver_field="published-online")
    report = Path(original["artifacts"][0]["path"])
    before = report.read_bytes()
    validate_scholarly_doi_resolution(resolution, original, {})
    assert report.read_bytes() == before
    primary["publication_year"] = "1988"
    with pytest.raises(ValueError, match="publication year"):
        validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize(
    ("doi", "title", "authors", "year", "online", "authority", "url", "listing"),
    [
        (
            "10.1137/0611023",
            "Average-Case Stability of Gaussian Elimination",
            ["Trefethen", "Schreiber"],
            "1990",
            "2006",
            "publisher",
            "https://epubs.siam.org/doi/10.1137/0611023",
            "{title}. Lloyd N. Trefethen and Robert S. Schreiber. Volume 11 • Issue 3 • July {year}. Published online: 17 July 2006.",
        ),
        (
            "10.1145/2464157.2464160",
            "Rigorous Benchmarking in Reasonable Time",
            ["Kalibera", "Jones"],
            "2013",
            "2018",
            "journal-archive",
            "https://kar.kent.ac.uk/33611/",
            "Kalibera, Tomas, Jones, Richard E. ({year}) {title}. In: ACM SIGPLAN International Symposium on Memory Management (ISMM 2013).",
        ),
    ],
)
def test_print_date_supported_by_issue_or_archived_proceedings(  # noqa: PLR0913, PLR0917 - two complete retained publication records.
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, doi: str, title: str, authors: list[str], year: str, online: str, authority: str, url: str, listing: str
) -> None:
    original, _, resolution, capture = _scholarly_fixture(tmp_path, first_doi=doi)
    original["artifact_digest"] = fixture_digest(b"compiled validator")
    occurrence = resolution["checks"][0]["occurrences"][0]
    resolution["checks"][0]["occurrences"] = [occurrence]
    markdown = f'{", ".join(authors)}. "{title}." ({year}). DOI: https://doi.org/{doi}'
    content = markdown.encode()
    source = {"path": str(tmp_path / "README.md"), "digest": fixture_digest(content), "content_base64": base64.b64encode(content).decode()}
    resolver = {
        "doi": doi,
        "resolved_authors": authors,
        "resolved_title": title,
        "resolved_year": year,
        "date_provenance": {"published-online": online, "published-print": year},
    }
    rows = _checker_report(markdown, [resolver], source, monkeypatch)
    _save_captured_report(original, capture, rows, content)
    occurrence.update(resolver_field="published-online", resolver_value=online)
    primary = occurrence["primary_record"]
    primary.update(authors=authors, title=title, publication_year=year, authority=authority, url=url)
    before = deepcopy(original)
    for printed in (year, "2021"):
        excerpt = listing.format(year=printed, title=title) + f" DOI {doi}."
        Path(primary["path"]).write_bytes(excerpt.encode())
        primary.update(excerpt=excerpt, digest=fixture_digest(excerpt.encode()))
        review = delivery_doi_review(original, resolution, {})
        assert review["checks"][0]["exit_code"] == 1
        if printed == year:
            assert review["reconciled"], review
            assert review["checks"][0]["accepted_dispositions"] == [occurrence]
        else:
            assert not review["reconciled"]
            assert "publication year" in review["error"]
            assert doi in review["error"]
            assert review["checks"][0]["unresolved_occurrences"][0]["mismatched_fields"] == ["year"]
        assert original == before


@pytest.mark.parametrize("ending", [". DOI 10.1234/work.", ".", ";", " on the Conf. on Methods.", " at the Intl. Conf. on Methods."])
@pytest.mark.parametrize(("byline", "authors"), [("Brezinski", ["Brezinski"]), ("Kalibera, Tomas, Jones, Richard E.", ["Kalibera", "Jones"])])
@pytest.mark.parametrize(("years", "supported"), [(("2005", "2005"), True), (("2005", "2006"), False), (("2006", "2005"), False)])
def test_repeated_proceedings_dates_must_agree(byline: str, authors: list[str], years: tuple[str, str], supported: bool, ending: str) -> None:
    title = "La méthode de Cholesky"
    primary = {"title": title, "authors": authors, "authority": "journal-archive", "publication_year": "2005"}
    citation = f"{byline} ({{year}}) {title}. In: Proceedings of the Conference{ending}"
    excerpt = " ".join(citation.format(year=year) for year in years)
    assert _primary_publication_year(excerpt, primary, None) is supported


@pytest.mark.parametrize(
    "other", ["Other", "Other and Brezinski", "Brezinski and Other", "Curie and A. Brezinski", "Curie, A. Brezinski", "Curie and Ch. Brezinski"]
)
def test_repeated_proceedings_date_requires_the_complete_byline(other: str) -> None:
    primary = {"title": "A Study", "authors": ["Brezinski"], "authority": "journal-archive", "publication_year": "2005"}
    excerpt = f"Brezinski (2005) A Study. In: Proceedings. {other} (2006) A Study. In: Proceedings."
    assert _primary_publication_year(excerpt, primary, None)
    assert not _primary_publication_year(excerpt, {**primary, "publication_year": "2006"}, None)
    assert not _primary_publication_year(f"{other} (2005) A Study. In: Proceedings.", primary, None)
    assert _primary_publication_year(excerpt.replace("Proceedings.", "Proceedings of the Conf. on Methods."), primary, None)


@pytest.mark.parametrize("defect", ["", "venue-comma", "repeated-title", "conflicting-dates", "wrong-issue-year", "different-venue", "different-doi"])
def test_acm_article_number_and_parenthesized_issue_date(tmp_path: Path, defect: str) -> None:
    doi = "10.1145/3054947"
    title = "On the robustness of the 2Sum and Fast2Sum algorithms"
    venue = "ACM Trans. Math. Softw." if defect != "different-venue" else "Some Other Journal"
    if defect == "venue-comma":
        venue += ","
    issue = "July 2018" if defect == "wrong-issue-year" else "July 2017"
    printed_doi = doi + "1" if defect == "different-doi" else doi
    excerpt = f"Sylvie Boldo, Stef Graillat, and Jean-Michel Muller. 2017. {title}. {venue} 44, 1, Article 4 ({issue}), 14 pages. DOI: http://dx.doi.org/{printed_doi}"
    if defect == "repeated-title":
        excerpt = f"{title}. {excerpt}. {title}."
    elif defect == "conflicting-dates":
        excerpt = f"{title}. {venue} 44, 1, Article 4 (May 2018). {excerpt}"
    path = tmp_path / "primary.txt"
    path.write_bytes(excerpt.encode())
    primary = {
        "doi": doi,
        "title": title,
        "authors": ["Boldo", "Graillat", "Muller"],
        "publication_year": "2017",
        "excerpt": excerpt,
        "path": str(path),
        "digest": fixture_digest(path.read_bytes()),
    }
    row = {"doi": doi, "resolved_container": "ACM Transactions on Mathematical Software"}
    if defect not in {"", "venue-comma", "repeated-title"}:
        with pytest.raises(ValueError, match="primary excerpt does not support"):
            _primary_excerpt(primary, row=row, field="year")
    else:
        _primary_excerpt(primary, row=row, field="year")


@pytest.mark.parametrize("style", ["escaped", "wrapped-escaped", "angle-escaped"])
@pytest.mark.parametrize("punctuation", ["", ".", ",", ";", ".,;"])
@pytest.mark.parametrize("defect", [None, "different-line", "different-target"])
def test_escaped_inline_doi_reconciles_only_its_retained_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, style: str, punctuation: str, defect: str | None
) -> None:
    doi = "10.1234/PaPer(Part)"
    encoded_punctuation = "".join(f"%{ord(char):02X}" for char in punctuation)
    original, _verified, resolution, capture = _scholarly_fixture(
        tmp_path, first_doi=doi + punctuation, first_resolver_url=f"https://doi.org/{doi}{encoded_punctuation}"
    )
    rows = _report_fixture_rows(Path(original["artifacts"][0]["path"]))
    prior = base64.b64decode(rows[0]["source"]["content_base64"]).decode()
    destination = r"https://doi.org/10.1234/PaPer\(Part\)" + punctuation
    if style == "angle-escaped":
        destination = f"<{destination}>"
    claim = "Brezinski. La méthode de Cholesky. (2005)."
    if style == "wrapped-escaped":
        claim = claim.replace("méthode ", "méthode\n")
    markdown = f"[{claim}]({destination})\n\n" + prior.split("\n\n", 1)[1]
    references = markdown.encode()
    source = {**rows[0]["source"], "digest": fixture_digest(references), "content_base64": base64.b64encode(references).decode()}
    reported = _checker_report(markdown, rows, source, monkeypatch)
    assert [row["status"] for row in reported] == ["MISMATCH", "MISMATCH"]
    assert [row["mismatched_fields"] for row in reported] == [["year"], ["year"]]
    assert [row["line"] for row in reported] == ([2, 4] if style == "wrapped-escaped" else [1, 3])
    if defect == "different-line":
        reported[0]["line"] = 1 if style == "wrapped-escaped" else 2
    elif defect == "different-target":
        references = markdown.replace("PaPer", "Other").encode()
        source.update(digest=fixture_digest(references), content_base64=base64.b64encode(references).decode())
    for occurrence, row in zip(resolution["checks"][0]["occurrences"], reported, strict=True):
        occurrence["line"] = row["line"]
    _save_captured_report(original, capture, reported, references)
    if defect is None:
        validate_scholarly_doi_resolution(resolution, original, {original["evidence_id"]: original})
    else:
        with pytest.raises(ValueError, match="DOI occurrence is absent"):
            validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize("style", ["full", "full-multiline", "collapsed", "shortcut"])
@pytest.mark.parametrize("defect", [None, "different-target", "unresolved", "different-line", "different-year"])
def test_reference_use_reconciles_only_its_retained_destination_and_claims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, style: str, defect: str | None
) -> None:
    original, _verified, resolution, capture = _scholarly_fixture(tmp_path)
    rows = _report_fixture_rows(Path(original["artifacts"][0]["path"]))
    lines, definitions = [], []
    for index, row in enumerate(rows):
        claim = f"{', '.join(row['resolved_authors'])}. {row['resolved_title']}. {row['local_years'][0]}."
        label = f"paper {index}-{row['resolved_year']}" if style.startswith("full") else claim
        use_label = label.replace(" ", "\n", 1) if style == "full-multiline" else label
        suffix = f"[{use_label}]" if style.startswith("full") else "[]" if style == "collapsed" else ""
        resolution["checks"][0]["occurrences"][index]["line"] = sum(line.count("\n") + 2 for line in lines) + 1
        lines.append(f"[{claim}]{suffix}")
        definition_label = label.replace(" ", "\n", 1)
        title = f"{', '.join(row['resolved_authors'])}. {row['resolved_title']}. {row['resolved_year']}."
        definitions.append(f'[{definition_label}]:\n  <https://doi.org/{row["doi"]}> "{title}"')
    markdown = "\n\n".join([*lines, *definitions])
    references = markdown.encode()
    source = {**rows[0]["source"], "digest": fixture_digest(references), "content_base64": base64.b64encode(references).decode()}
    reported = _checker_report(markdown, rows, source, monkeypatch)
    assert [row["status"] for row in reported] == ["MISMATCH", "MISMATCH", "OK", "OK"]
    assert [row["local_years"] for row in reported] == [["2005"], ["2013"], ["2018"], ["2012"]]
    if defect in {"different-target", "unresolved"}:
        changed = (
            markdown.replace(rows[0]["doi"], rows[0]["doi"] + "extra")
            if defect == "different-target"
            else markdown[: markdown.index("\n\n[", len(lines[0]) + 2)]
        )
        references = changed.encode()
        source.update(digest=fixture_digest(references), content_base64=base64.b64encode(references).decode())
    elif defect == "different-line":
        reported[0]["line"] = resolution["checks"][0]["occurrences"][0]["line"] = 2
    elif defect == "different-year":
        reported[0]["local_years"] = ["2006"]
    _save_captured_report(original, capture, reported, references)
    if defect is None:
        validate_scholarly_doi_resolution(resolution, original, {original["evidence_id"]: original})
    else:
        message = "local publication year differs" if defect == "different-year" else "DOI occurrence is absent"
        with pytest.raises(ValueError, match=message):
            validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize("defect", ["doi", "title", "author", "year", "doi-only-year"])
def test_primary_excerpt_requires_complete_facts_and_year_outside_doi(tmp_path: Path, defect: str) -> None:
    original, _verified, resolution, _capture = _scholarly_fixture(tmp_path, first_doi="10.12345/paper.2005")
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    excerpt = primary["excerpt"]
    replacements = {
        "doi": (primary["doi"], primary["doi"] + "extra"),
        "title": (primary["title"], primary["title"] + "extra"),
        "author": ("Brezinski", "Brezinskian"),
        "year": ("year 2005", "year 12005"),
        "doi-only-year": ("Publication year 2005.", ""),
    }
    old, new = replacements[defect]
    primary["excerpt"] = excerpt.replace(old, new)
    path = Path(primary["path"])
    path.write_text(primary["excerpt"])
    primary["digest"] = fixture_digest(path.read_bytes())
    with pytest.raises(ValueError, match="primary excerpt does not support"):
        validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize("relative", [False, True])
def test_redirect_matches_declared_report_without_rewriting_its_identity(tmp_path: Path, *, relative: bool) -> None:
    original, _, resolution, capture = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"compiled validator")
    original["source_inputs"] = capture
    artifact = original["artifacts"][0]
    path = Path(artifact["path"])
    subdirectory = tmp_path / "sub"
    subdirectory.mkdir()
    declared = path.name if relative else str(subdirectory / ".." / path.name)
    artifact.update(path=declared, repository_status="ignored")
    execution = original["executions"][0]
    execution.update(working_directory=str(subdirectory), artifact_paths=[declared], command=f"validate_reference_dois.py ../README.md --json > ../{path.name}")
    resolution["checks"][0]["original_report"] = declared
    before = deepcopy(original)
    assert captured_doi_inputs(original, capture) == original["captured_doi_inputs"]
    review = delivery_doi_review(original, resolution, {})
    assert review["reconciled"], review
    assert review["checks"][0]["original_report"] == declared
    assert original == before
    path.write_bytes(path.read_bytes() + b"\n")
    assert captured_doi_inputs(original, capture) == {}
    assert not delivery_doi_review(original, resolution, {})["reconciled"]


@pytest.mark.parametrize(
    "launcher", ["uv run --directory docs", "uv --directory=docs run", "uv run --project . --directory=docs", "UV_WORKING_DIR=docs uv run"]
)
def test_doi_redirect_uses_shell_directory_but_checker_reads_from_uv_directory(tmp_path: Path, launcher: str) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    command = f"{launcher} python /tools/validate_reference_dois.py REFERENCES.md --citation-cff CITATION.cff --json >report.json"
    inputs = _command_inputs({"command": command, "working_directory": str(tmp_path)})
    assert inputs == (docs / "REFERENCES.md", docs / "CITATION.cff")
    assert _doi_output_error(command, str(tmp_path), {"report.json": "report"}, tmp_path) is None
    error = _doi_output_error(command, str(tmp_path), {"docs/report.json": "report"}, tmp_path)
    assert error is not None
    assert str(tmp_path / "report.json") in error


@pytest.mark.parametrize("prefix", ["echo", "printf '%s'", "uv run echo", "python helper.py", "python -c", "python -m"])
@pytest.mark.parametrize("redirect", [">", ">>"])
def test_doi_redirect_ignores_checker_name_in_arguments(tmp_path: Path, prefix: str, redirect: str) -> None:
    command = f"{prefix} validate_reference_dois.py README.md --json {redirect}notes.txt"
    assert _doi_output_error(command, str(tmp_path), {"notes.txt": "log"}, tmp_path) is None


@pytest.mark.parametrize(
    "prefix",
    [
        "",
        "python",
        "python -X utf8 -W error",
        "python3 -Xutf8 -Wignore",
        "/venv/bin/python3.15 -I -B",
        "uv run",
        "uv run --locked python -B",
        "uv run --locked --with PyYAML python -B",
        "env LANG=C uv run --no-sync python3",
    ],
)
@pytest.mark.parametrize("redirect", [">", ">>"])
def test_doi_redirect_recognizes_direct_and_wrapped_checker(tmp_path: Path, prefix: str, redirect: str) -> None:
    command = f"{prefix} '/skill dir/validate_reference_dois.py' README.md --json {redirect}dois.json"
    error = _doi_output_error(command, str(tmp_path), {"dois.json": "log"}, tmp_path)
    assert error is not None
    assert "kind: report" in error
    if redirect == ">":
        assert "kind: log" in error
        assert "dois.json" in error


@pytest.mark.parametrize(
    "command",
    [
        "true # validate_reference_dois.py README.md --json >>unused",
        "validate_reference_dois.py README.md --json # >>unused",
        "true;#validate_reference_dois.py README.md --json >>unused",
    ],
)
def test_doi_redirect_ignores_shell_comments(tmp_path: Path, command: str) -> None:
    assert _doi_output_error(command, str(tmp_path), {}, tmp_path) is None


@pytest.mark.parametrize("markdown", ["notes#draft.md", "'#draft.md'", '"#draft.md"', r"\#draft.md"])
def test_doi_redirect_keeps_literal_hashes_and_later_commands(tmp_path: Path, markdown: str) -> None:
    literal = f"validate_reference_dois.py {markdown} --json >report#draft.json"
    assert _doi_output_error(literal, str(tmp_path), {"report#draft.json": "report"}, tmp_path) is None
    command = f"true # no check here\nvalidate_reference_dois.py {markdown} --json >>unused"
    error = _doi_output_error(command, str(tmp_path), {}, tmp_path)
    assert error is not None
    assert "single terminal stdout redirect" in error


@pytest.mark.parametrize("suffix", ["2>error", "2>>error", "2>&1", "| cat >other", '">" literal', r"\>escaped", "&& echo done >log"])
def test_doi_redirect_ignores_outputs_other_than_checker_stdout(tmp_path: Path, suffix: str) -> None:
    command = f"validate_reference_dois.py README.md --json {suffix}"
    assert _doi_output_error(command, str(tmp_path), {}, tmp_path) is None


@pytest.mark.parametrize(
    "suffix", [">>append", '> "$HOME/expanded"', ">first >second", "2>error >report", ">report 2>error", "1>report 2>&1", "&>combined", ">"]
)
def test_doi_redirect_requires_one_literal_stdout_destination(tmp_path: Path, suffix: str) -> None:
    command = f"validate_reference_dois.py README.md --json {suffix}"
    error = _doi_output_error(command, str(tmp_path), {}, tmp_path)
    assert error is not None
    assert "single terminal stdout redirect" in error
    assert "kind: report" in error


def test_doi_redirect_distinguishes_quoted_operators_from_redirects(tmp_path: Path) -> None:
    command = 'validate_reference_dois.py "notes>draft.md" --json>"report>draft.json"'
    error = _doi_output_error(command, str(tmp_path), {}, tmp_path)
    assert error is not None
    assert str(tmp_path / "report>draft.json") in error


@pytest.mark.parametrize("redirect", [">>", "2>checker.err >"])
def test_historical_unbound_doi_redirect_preserves_failure_and_explains_recovery(tmp_path: Path, redirect: str) -> None:
    original, _, _, capture = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"compiled validator")
    original["executions"][0]["command"] += f" {redirect} '{original['artifacts'][0]['path']}'"
    original.pop("captured_doi_inputs")
    before = deepcopy(original)
    assert captured_doi_inputs(original, capture) == {}
    review = delivery_doi_review(original, None, {})
    assert not review["reconciled"]
    (check,) = review["checks"]
    assert check["exit_code"] == 1
    assert "single terminal stdout redirect" in check["error"]
    assert "kind: report" in check["error"]
    assert original == before


@pytest.mark.parametrize("redirect", ["> ", ">", "1>"])
def test_historical_redirected_json_log_stays_failed_and_unbound(tmp_path: Path, redirect: str) -> None:
    original, _, resolution, capture = _scholarly_fixture(tmp_path)
    artifact = original["artifacts"][0]
    original["artifact_digest"] = fixture_digest(b"compiled validator")
    original["executions"][0]["command"] += f" --citation-cff CITATION.cff {redirect}'{artifact['path']}'"
    assert captured_doi_inputs(original, capture) == original["captured_doi_inputs"]
    assert delivery_doi_review(original, resolution, {})["reconciled"]
    artifact["kind"] = "log"
    original.pop("captured_doi_inputs")
    before = deepcopy(original)
    assert captured_doi_inputs(original, capture) == {}
    review = delivery_doi_review(original, None, {})
    assert not review["reconciled"]
    check = review["checks"][0]
    assert check["exit_code"] == 1
    assert artifact["path"] in check["error"]
    assert "kind: log" in check["error"]
    assert "kind: report" in check["error"]
    assert original == before


def test_primary_year_resolution_requires_every_author_even_with_shared_surnames(tmp_path: Path) -> None:
    original, _verified, resolution, _capture = _scholarly_fixture(tmp_path)
    report = Path(original["artifacts"][0]["path"])
    rows = _report_fixture_rows(report)
    rows[0]["resolved_authors"].append("Brezinski")
    original["artifacts"] = [_save_report(report, rows)]

    with pytest.raises(ValueError, match="different authors"):
        validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize("mixed", [False, True])
def test_primary_year_resolution_retains_failed_history_and_mixed_software(tmp_path: Path, mixed: bool) -> None:
    original, verified, resolution, _capture = _scholarly_fixture(tmp_path, mixed=mixed)
    records = [original, verified] if mixed else [original]
    payload = {
        "status": "no-findings",
        "findings": [],
        "readiness_verdict": "ready",
        "predecessor_coverage": [
            {"evidence_id": record["evidence_id"], "requirement_ids": record["requirement_ids"], "disposition": "accepted"} for record in records
        ],
        "routing_closure": {"complete": True, "unresolved_handoff_ids": [], "user_excluded_catalog_ids": []},
        "validation_reconciliation": [],
    }
    for record in records:
        bound = deepcopy(resolution)
        bound["checks"][0]["original_report"] = record["artifacts"][0]["path"]
        if record is verified:
            del bound["checks"][0]["software_verification"]
        row = {
            "evidence_id": record["evidence_id"],
            "requirement_ids": record["requirement_ids"],
            "result": "failed",
            "execution_mode": "native",
            "platform": "native",
            "scholarly_doi_resolution": bound,
        }
        root = load_schema(SCHEMA_ROOT / "synthesis-payload.schema.json")
        schema = {"$defs": root["$defs"], **root["properties"]["validation_reconciliation"]["items"]}
        assert not schema_diagnostics(row, schema)
        payload["validation_reconciliation"].append(row)
    predecessors = tuple(record["evidence_id"] for record in records)
    before = deepcopy(records)
    validate_synthesis(payload, predecessors, {"records": records, "plan_context": {"routing_catalog_closed": True}})
    assert records == before
    with pytest.raises(ValueError, match="ready synthesis"):
        validate_synthesis(payload, predecessors)
    (tmp_path / "README.md").write_text("changed after validation")
    validate_scholarly_doi_resolution(resolution, original, {verified["evidence_id"]: verified})


@pytest.mark.parametrize(
    ("field", "score"),
    [("title_score", True), ("title_score", 2), ("title_score", float("nan")), ("author_score", True), ("author_score", "1.0"), ("author_score", float("inf"))],
)
def test_year_reconciliation_rejects_malformed_match_scores(tmp_path: Path, field: str, score: object) -> None:
    original, _verified, resolution, _capture = _scholarly_fixture(tmp_path)
    report = Path(original["artifacts"][0]["path"])
    rows = _report_fixture_rows(report)
    rows[0][field] = score
    original["artifacts"] = [_save_report(report, rows)]
    with pytest.raises(ValueError, match=field):
        validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize(
    "defect",
    [
        "title",
        "authors",
        "doi",
        "year",
        "network",
        "missing-occurrence",
        "duplicate",
        "report-bytes",
        "primary-bytes",
        "source",
        "unexecuted",
        "non-doi",
        "excerpt",
        "resolver",
        "unbound-source",
    ],
)
def test_primary_year_resolution_rejects_unproven_disagreements(tmp_path: Path, defect: str) -> None:  # noqa: C901, PLR0912
    original, _verified, resolution, _capture = _scholarly_fixture(tmp_path)
    occurrence = resolution["checks"][0]["occurrences"][0]
    report = Path(original["artifacts"][0]["path"])
    rows = _report_fixture_rows(report)
    if defect in {"title", "authors", "doi"}:
        rows[0]["mismatched_fields"].append(defect)
    elif defect == "year":
        occurrence["primary_record"]["publication_year"] = "2006"
    elif defect == "network":
        rows[0]["status"] = "FAIL"
    elif defect == "missing-occurrence":
        resolution["checks"][0]["occurrences"].pop()
    elif defect == "duplicate":
        resolution["checks"][0]["occurrences"].append(deepcopy(occurrence))
    elif defect == "primary-bytes":
        Path(occurrence["primary_record"]["path"]).write_text("different evidence")
    elif defect == "source":
        rows[0]["source"]["digest"] = "sha256:" + "f" * 64
    elif defect == "unexecuted":
        original["executions"].append({"result": "blocked"})
    elif defect == "non-doi":
        original["executions"][0]["command"] = "false"
    elif defect == "excerpt":
        occurrence["primary_record"]["excerpt"] = "invented publication record"
    elif defect == "resolver":
        occurrence["resolver_value"] = "2017"
    elif defect == "unbound-source":
        original.pop("captured_doi_inputs")
    original["artifacts"] = [_save_report(report, rows)]
    if defect == "report-bytes":
        report.write_text("[]")
    with pytest.raises(ValueError, match="DOI reconciliation"):
        validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize(
    ("defect", "message"),
    [
        ("scholarly-status", "changed scholarly validation history"),
        ("scholarly-fields", "changed scholarly validation history"),
        ("disputed-date", "changed scholarly validation history"),
        ("scholarly-identity", "resolved identity changed"),
        ("source-state", "same captured source"),
        ("cff-binding", "digest does not match captured CFF bytes"),
    ],
)
def test_mixed_followup_rejects_changed_history_and_unproven_software(tmp_path: Path, defect: str, message: str) -> None:
    original, verified, resolution, _capture = _scholarly_fixture(tmp_path, mixed=True)
    path = Path(verified["artifacts"][0]["path"])
    rows = _report_fixture_rows(path)
    if defect == "scholarly-status":
        rows[0]["status"] = "OK"
    elif defect == "scholarly-fields":
        rows[0]["mismatched_fields"] = ["title", "year"]
    elif defect == "disputed-date":
        resolution["checks"][0]["occurrences"][0]["resolver_field"] = "issued"
        rows[0]["date_provenance"]["issued"] = "2022"
    elif defect == "scholarly-identity":
        rows[0]["resolved_title"] = "Different scholarly work"
    elif defect == "source-state":
        verified["observed_source_state"][0] = "f" * 64
    else:
        del verified["captured_software_inputs"]
    verified["artifacts"] = [_save_report(path, rows)]
    before = deepcopy([original, verified])
    with pytest.raises(ValueError, match=message):
        validate_scholarly_doi_resolution(resolution, original, {verified["evidence_id"]: verified})
    assert [original, verified] == before


def test_reconciliation_identifies_a_contradictory_publication_date_field(tmp_path: Path) -> None:
    original, _verified, resolution, _capture = _scholarly_fixture(tmp_path)
    path = Path(original["artifacts"][0]["path"])
    rows = _report_fixture_rows(path)
    rows[0]["resolved_year"] = "2005"
    rows[0]["date_provenance"] = {"published-print": "2005", "issued": "2018"}
    occurrence = resolution["checks"][0]["occurrences"][0]
    occurrence["resolver_field"] = "issued"
    original["artifacts"] = [_save_report(path, rows)]
    validate_scholarly_doi_resolution(resolution, original, {})
    occurrence["resolver_field"] = "published-print"
    occurrence["resolver_value"] = "2005"
    with pytest.raises(ValueError, match="exact local/resolver disagreement"):
        validate_scholarly_doi_resolution(resolution, original, {})


def test_scholarly_resolution_final_proof_rechecks_primary_bytes(tmp_path: Path) -> None:
    """Change the primary evidence after recording a DOI resolution and check that finalization detects the mismatch."""
    original, _verified, resolution, capture = _scholarly_fixture(tmp_path)
    planning = _sparse_plan_document()
    planning["validation_requirements"] = [_requirement(original, baseline=True)]
    plan = plan_from_document(planning, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=SKILL_ROOT.parents[2])
    lifecycle = {"plan": _json_plan(plan), "source_state": original["observed_source_state"]}
    dispatches = materialize_dispatches(
        {
            **lifecycle,
            "artifact_store": str(tmp_path / "artifacts"),
            "authorization": "review-only",
            "repository_root": str(SKILL_ROOT.parents[2]),
            "state_verification_command": "capture_scope.py --mode baseline",
        }
    )
    journal, dispatch_path, capture_path, lifecycle_path = (tmp_path / name for name in ("journal.json", "dispatch.json", "capture.json", "lifecycle.json"))
    dispatch_path.write_text(json.dumps(dispatches))
    capture_path.write_text(json.dumps(capture))
    lifecycle_path.write_text(json.dumps(lifecycle))
    sources = []
    for entry in dispatches["dispatches"]:
        if entry["dispatch"].get("mode") == "synthesis":
            continue
        if entry["result_contract"] == "compact-validation":
            sources.append(_compile_validator(entry, lifecycle, journal, original, capture=capture))
        else:
            sources.append(_compile_repair_fixture_entry(entry, lifecycle, journal))
    for entry in dispatches["dispatches"]:
        if entry["dispatch"].get("mode") != "synthesis":
            continue
        bundle = build_synthesis_bundle({**lifecycle, "sources": sources})
        payload = _synthesis_payload(entry["dispatch"], bundle)
        payload["validation_reconciliation"][0]["scholarly_doi_resolution"] = resolution
        content, metadata = compile_review(
            {
                "dispatch": {
                    **entry["dispatch"],
                    "before_state": lifecycle["source_state"],
                    "after_state": lifecycle["source_state"],
                    "synthesis_bundle": bundle,
                },
                "payload": payload,
            }
        )
        Path(entry["artifact_path"]).write_bytes(content)
        Path(entry["metadata_path"]).write_text(json.dumps(metadata))
        source = {key: entry[key] for key in ("artifact_path", "metadata_path")}
        append_journal_event(journal, lifecycle, JournalEventRequest(entry["node_id"], "accepted", source=source))
        sources.append(source)
    output = tmp_path / "final.json"
    command = [
        "finalize-proof",
        "--input",
        str(lifecycle_path),
        "--journal",
        str(journal),
        "--dispatches",
        str(dispatch_path),
        "--current-capture",
        str(capture_path),
        "--output",
        str(output),
    ]
    assert main(command) == 0
    final = json.loads(output.read_bytes())
    assert final["repository_validation_status"] == "failed"
    assert final["repository_readiness"] == "ready"
    assert final["scholarly_doi_resolutions"][0]["result"] == "failed"
    Path(resolution["checks"][0]["occurrences"][0]["primary_record"]["path"]).write_text("altered primary evidence")
    assert main([*command[:-1], str(tmp_path / "tampered-final.json")]) == 2


def _routine_command(tmp_path: Path, original: dict[str, Any], *, unrelated: bool = False) -> list[str]:
    """Bind the offline report to a live Git capture and journal all workers except synthesis."""
    repository = Path(_captured_rust_repository(tmp_path)["repository_root"])
    report = Path(original["artifacts"][0]["path"])
    rows = _report_fixture_rows(report)
    markdown = repository / "README.md"
    markdown.write_bytes(base64.b64decode(rows[0]["source"]["content_base64"]))
    for row in rows:
        row["source"]["path"] = str(markdown)
    git = shutil.which("git")
    assert git is not None
    capture = _scope_data(git, repository, "baseline", None, ())
    record = deepcopy(original)
    record["executions"][0]["working_directory"] = str(repository)
    record["artifacts"] = [_save_report(report, rows)]
    record["observed_source_state"] = list(source_snapshot(capture).source_state)
    records = {"original": record}
    if unrelated:
        other = deepcopy(record)
        other["requirement_ids"] = ["unrelated"]
        other["artifacts"] = []
        other["executions"][0].update(command="false", artifact_paths=[], evidence="Unrelated command failed")
        records["unrelated"] = other
    planning = _sparse_plan_document()
    planning["validation_requirements"] = [
        {**_requirement(item, baseline=key == "original"), "requires_isolation": False, "isolation_root": str(report.parent)} for key, item in records.items()
    ]
    plan = plan_from_document(planning, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repository)
    lifecycle, dispatches, dispatch_path = _materialize(tmp_path, capture, plan)
    journal, capture_path, lifecycle_path = (tmp_path / name for name in ("journal.jsonl", "capture.json", "lifecycle.json"))
    capture_path.write_text(json.dumps(capture), encoding="utf-8")
    lifecycle_path.write_text(json.dumps(lifecycle), encoding="utf-8")
    for entry in dispatches["dispatches"]:
        if entry["result_contract"] == "compact-validation":
            key = entry["dispatch"]["validation_unit"]["requirement_ids"][0]
            _compile_validator(entry, lifecycle, journal, records[key], capture=capture)
        elif entry["dispatch"].get("mode") != "synthesis":
            _compile_repair_fixture_entry(entry, lifecycle, journal)
    return [
        "report-delivery",
        "--input",
        str(lifecycle_path),
        "--journal",
        str(journal),
        "--dispatches",
        str(dispatch_path),
        "--current-capture",
        str(capture_path),
    ]


def _routine_submission(command: list[str], tmp_path: Path, resolution: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
    """Use only the first delivery report to identify the exact failed validation."""
    initial = tmp_path / "initial.json"
    assert main([*command, "--output", str(initial)]) == 0
    report = json.loads(initial.read_bytes())
    assert report["repository_readiness"] == "blocked"
    assert report["graph_proof_status"] == "not-certified"
    failed = next(item for item in report["local_validation"] if item["requirement_ids"] == ["original"])
    assert failed["status"] == "failed"
    doi = failed["scholarly_doi"]
    assert not doi["reconciled"]
    assert doi["checks"][0]["accepted_dispositions"] == []
    assert [item["doi"] for item in doi["checks"][0]["unresolved_occurrences"]] == [item["doi"] for item in resolution["checks"][0]["occurrences"]]
    submission = {"evidence_id": doi["evidence_id"], "artifact_digest": doi["artifact_digest"], "scholarly_doi_resolution": resolution}
    return [*command, "--scholarly-doi-resolutions", str(tmp_path / "resolutions.json")], submission


def _routine_report(command: list[str], submission: dict[str, Any], output: Path) -> dict[str, Any]:
    """Read a new immutable routine report without altering the accepted journal."""
    Path(command[-1]).write_text(json.dumps({"resolutions": [submission]}), encoding="utf-8")
    assert main([*command, "--output", str(output)]) == 0
    return json.loads(output.read_bytes())


@pytest.mark.parametrize("scenario", ["ordinary", "unrelated", "split-quoted"])
def test_routine_reconciliation_is_local_to_the_failed_doi_validator(tmp_path: Path, scenario: str) -> None:
    reports = tmp_path / "reports"
    reports.mkdir()
    original, _, resolution, _ = _scholarly_fixture(reports)
    if scenario == "split-quoted":
        original["executions"][0]["command"] = 'uv run validate_reference_"dois.py" README.md --json'
    unrelated = scenario == "unrelated"
    command = _routine_command(tmp_path, original, unrelated=unrelated)
    report_path = Path(resolution["checks"][0]["original_report"])
    journal = Path(command[command.index("--journal") + 1])
    before = report_path.read_bytes(), journal.read_bytes()
    command, submission = _routine_submission(command, tmp_path, resolution)
    report = _routine_report(command, submission, tmp_path / "resolved.json")
    assert report["graph_proof_status"] == "not-certified"
    assert report["pending_semantic_node_ids"] == []
    assert report["incomplete_node_ids"]  # Formal synthesis remains outstanding.
    local = {item["requirement_ids"][0]: item for item in report["local_validation"]}
    assert local["original"]["status"] == "failed"
    doi = local["original"]["scholarly_doi"]
    assert doi["reconciled"]
    check = doi["checks"][0]
    assert check["accepted_dispositions"] == resolution["checks"][0]["occurrences"]
    assert check["unresolved_occurrences"] == []
    assert check["exit_code"] == 1
    assert check["report_digest"] == fixture_digest(before[0])
    assert (report_path.read_bytes(), journal.read_bytes()) == before
    assert report["blockers"] == ([f"required validation {local['unrelated']['node_id']}: failed"] if unrelated else [])
    assert report["repository_readiness"] == ("blocked" if unrelated else "verification-complete")


@pytest.fixture
def routine_review(tmp_path: Path) -> tuple[list[str], dict[str, Any]]:
    """Prepare a reviewer submission for the unchanged two-article bibliography."""
    reports = tmp_path / "reports"
    reports.mkdir()
    original, _, resolution, _ = _scholarly_fixture(reports)
    return _routine_submission(_routine_command(tmp_path, original), tmp_path, resolution)


@pytest.mark.parametrize("defect", ["partial", "wrong-author", "tampered-primary"])
def test_routine_tracks_outstanding_occurrences(tmp_path: Path, routine_review: tuple[list[str], dict[str, Any]], defect: str) -> None:
    command, submission = routine_review
    occurrences = submission["scholarly_doi_resolution"]["checks"][0]["occurrences"]
    first, second = occurrences
    if defect == "partial":
        occurrences.pop()
    elif defect == "wrong-author":
        second["primary_record"]["authors"] = ["Golub"]
    else:
        Path(second["primary_record"]["path"]).write_bytes(b"tampered")
    report = _routine_report(command, submission, tmp_path / "incomplete.json")
    assert report["repository_readiness"] == "blocked"
    validation = report["local_validation"][0]
    assert f"required validation {validation['node_id']}: failed" in report["blockers"]
    assert not validation["scholarly_doi"]["reconciled"]
    detail = validation["scholarly_doi"]["error"]
    assert detail
    assert "software DOI reconciliation" not in detail
    assert any("scholarly DOI resolution" in blocker and detail in blocker for blocker in report["blockers"])
    check = validation["scholarly_doi"]["checks"][0]
    assert check["accepted_dispositions"] == [first]
    assert check["unresolved_occurrences"] == [{"doi": second["doi"], "line": second["line"], "status": "MISMATCH", "mismatched_fields": ["year"]}]


def test_routine_requires_exact_current_evidence(tmp_path: Path, routine_review: tuple[list[str], dict[str, Any]], subtests: pytest.Subtests) -> None:
    """Check independent submissions against one immutable journal and original report."""
    base_command, original = routine_review
    for defect in ("unknown", "digest", "duplicate", "stale-id", "wrong-report"):
        with subtests.test(defect=defect):
            directory = tmp_path / defect
            directory.mkdir()
            command = [*base_command[:-1], str(directory / "resolutions.json")]
            _assert_rejected_submission(directory, command, deepcopy(original), defect)


def _assert_rejected_submission(tmp_path: Path, command: list[str], submission: dict[str, Any], defect: str) -> None:
    if defect == "unknown":
        submission["evidence_id"] = "another-validator"
    elif defect == "digest":
        submission["artifact_digest"] = "sha256:" + "f" * 64
    elif defect == "stale-id":
        lifecycle = Path(command[command.index("--input") + 1])
        data = json.loads(lifecycle.read_bytes())
        stale = tmp_path / "lifecycle.json"
        stale.write_text(json.dumps({**data, "stale_evidence_ids": [submission["evidence_id"]]}), encoding="utf-8")
        command[command.index("--input") + 1] = str(stale)
    elif defect == "wrong-report":
        check = submission["scholarly_doi_resolution"]["checks"][0]
        copy = tmp_path / "other.json"
        copy.write_bytes(Path(check["original_report"]).read_bytes())
        check["original_report"] = str(copy)
    entries = [submission, submission] if defect == "duplicate" else [submission]
    Path(command[-1]).write_text(json.dumps({"resolutions": entries}), encoding="utf-8")
    output = tmp_path / "blocked.json"
    assert main([*command, "--output", str(output)]) == 0
    report = json.loads(output.read_bytes())
    assert report["repository_readiness"] == "blocked"
    assert any("scholarly DOI resolution" in blocker for blocker in report["blockers"])
    assert not report["local_validation"][0].get("scholarly_doi", {}).get("reconciled")


@pytest.mark.parametrize(
    ("defect", "diagnostic"),
    [("stale", "stale-capture"), ("fingerprints", "full current capture"), ("report", "normalized record"), ("missing", "primary_record")],
)
def test_routine_rechecks_source_and_report_on_resubmission(
    tmp_path: Path, routine_review: tuple[list[str], dict[str, Any]], defect: str, diagnostic: str, capsys: pytest.CaptureFixture[str]
) -> None:
    command, submission = routine_review
    accepted = tmp_path / "accepted.json"
    assert _routine_report(command, submission, accepted)["repository_readiness"] == "verification-complete"
    before = accepted.read_bytes()
    check = submission["scholarly_doi_resolution"]["checks"][0]
    if defect == "stale":
        (tmp_path / "repository" / "README.md").write_bytes(b"changed after validation")
    elif defect == "fingerprints":
        capture = Path(command[command.index("--current-capture") + 1])
        data = json.loads(capture.read_bytes())
        capture.write_text(
            json.dumps({key: data[key] for key in ("scope_fingerprint", "captured_worktree_fingerprint", "repository_state_fingerprint")}), encoding="utf-8"
        )
    elif defect == "report":
        Path(check["original_report"]).write_bytes(b"{}")
    else:
        del check["occurrences"][0]["primary_record"]
        Path(command[-1]).write_text(json.dumps({"resolutions": [submission]}), encoding="utf-8")
    output = tmp_path / "invalid.json"
    assert main([*command, "--output", str(output)]) == 2
    assert diagnostic in capsys.readouterr().err
    assert not output.exists()
    assert accepted.read_bytes() == before


@pytest.mark.parametrize(("field", "value"), [("resolved_authors", [None]), ("resolved_title", None), ("author_score", 0.0)])
def test_routine_cannot_accept_incomplete_resolver_identity(tmp_path: Path, field: str, value: object) -> None:
    reports = tmp_path / "reports"
    reports.mkdir()
    original, _, resolution, _ = _scholarly_fixture(reports)
    path = Path(original["artifacts"][0]["path"])
    rows = _report_fixture_rows(path)
    rows[0][field] = value
    original["artifacts"] = [_save_report(path, rows)]
    command, submission = _routine_submission(_routine_command(tmp_path, original), tmp_path, resolution)
    report = _routine_report(command, submission, tmp_path / "incomplete.json")
    assert report["repository_readiness"] == "blocked"
    check = report["local_validation"][0]["scholarly_doi"]["checks"][0]
    assert [row["doi"] for row in check["unresolved_occurrences"]] == [rows[0]["doi"]]


def _check_standard_evidence(original: dict[str, Any], resolution: dict[str, Any]) -> str:
    """Exercise the edition cross-reference and the standards body's direct DOI listing."""
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    doi, year, excerpt = primary["doi"], primary["publication_year"], primary["excerpt"]
    crossref = primary["edition_record"]
    citation_text, crossref_path = crossref["excerpt"], Path(crossref["path"])
    crossref["authority"] = "local-bibliography"
    with pytest.raises(ValueError, match="primary excerpt does not support"):
        validate_scholarly_doi_resolution(resolution, original, {})
    crossref["authority"] = "publisher"
    unrelated_record = f"IEEE 999-{year}. {excerpt} Related edition."
    Path(primary["path"]).write_bytes(unrelated_record.encode())
    primary.update(excerpt=unrelated_record, digest=fixture_digest(unrelated_record.encode()))
    with pytest.raises(ValueError, match="primary excerpt does not support"):
        validate_scholarly_doi_resolution(resolution, original, {})
    Path(primary["path"]).write_bytes(excerpt.encode())
    primary.update(excerpt=excerpt, digest=fixture_digest(excerpt.encode()))
    # Same title and primary listing, but an older edition's DOI has no independent link here.
    for false_excerpt in (citation_text.replace(f"-{year}", "-2000"), citation_text.replace(doi, doi + ".2")):
        crossref_path.write_bytes(false_excerpt.encode())
        crossref.update(excerpt=false_excerpt, digest=fixture_digest(false_excerpt.encode()))
        with pytest.raises(ValueError, match="primary excerpt does not support"):
            validate_scholarly_doi_resolution(resolution, original, {})
    del primary["edition_record"]
    with pytest.raises(ValueError, match="primary excerpt does not support"):
        validate_scholarly_doi_resolution(resolution, original, {})
    # The standards body's own record can also pair the DOI directly with the edition.
    excerpt = f"{excerpt.replace(f'Published: {year}-06-30', f'Publication Date: June 30, {year}')} DOI {doi}."
    Path(primary["path"]).write_bytes(excerpt.encode())
    primary.update(excerpt=excerpt, digest=fixture_digest(excerpt.encode()))
    validate_scholarly_doi_resolution(resolution, original, {})
    return excerpt


@pytest.fixture(
    params=[
        (
            "10.1007/PL00009321",
            "Adaptive Precision Floating-Point Arithmetic and Fast Robust Geometric Predicates",
            "1997",
            "*Discrete & Computational Geometry* 18.3 (1997): 305-363.",
            "Also: Technical Report, May 1996.",
            ["1996", "1997"],
            "https://www.cs.cmu.edu/~quake/robust.html",
        ),
        (
            "10.1109/IEEESTD.2019.8766229",
            "IEEE Standard for Floating-Point Arithmetic",
            "2019",
            "*IEEE Std 754-2019* (Revision of IEEE 754-2008), 2019.",
            "Parameters include bias 1023.",
            ["1023", "2008", "2019"],
            "https://standards.ieee.org/ieee/754/6210/",
        ),
        (
            "10.1109/IEEESTD.2015.7140721",
            "IEEE Standard for Interval Arithmetic",
            "2015",
            "*IEEE Std 1788-2015*, 2015: 1-97.",
            "",
            ["1788", "2015"],
            "https://standards.ieee.org/ieee/1788/4431/",
        ),
        (
            "10.1109/IEEESTD.2018.8277144",
            "IEEE Standard for Interval Arithmetic (Simplified)",
            "2017",
            "*IEEE Std 1788.1-2017*, 2017: 1-97.",
            "",
            ["1788", "2017"],
            "https://standards.ieee.org/ieee/400/6074/",
        ),
    ]
)
def author_citation(tmp_path: Path, request: pytest.FixtureRequest) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Retain the same author and edition evidence for synthesis and routine delivery."""
    doi, title, year, publication, annotation, years, primary_url = request.param
    reports = tmp_path / "reports"
    reports.mkdir()
    original, _verified, resolution, capture = _scholarly_fixture(reports)
    corporate = doi.startswith("10.1109/")
    kind = "issuer-year" if corporate else "family-name"
    author = "IEEE Computer Society" if corporate else "Jonathan Richard Shewchuk"
    local = author if corporate else "Shewchuk, Jonathan Richard"
    markdown = reports / "README.md"
    content = (f'9. <a name="ref-9"></a> {local}. "{title}." {publication}\n   [DOI](https://doi.org/{doi})\n   {annotation}\n').encode()
    capture["repository_path_fingerprints"]["README.md"] = regular_file_fingerprint("README.md", content)
    capture["repository_state_fingerprint"] = snapshot_fingerprint(capture)
    row = {
        "doi": doi,
        "line": 2,
        "status": "INSUFFICIENT_CONTEXT" if corporate else "MISMATCH",
        "resolved_title": title,
        "resolved_authors": [] if corporate else ["Richard Shewchuk"],
        "resolved_year": None if corporate else year,
        "source": {"path": str(markdown), "digest": fixture_digest(content), "content_base64": base64.b64encode(content).decode()},
        "mismatched_fields": [] if corporate else ["authors"],
        "local_years": years,
        "resolved_container": None if corporate else "Discrete &amp; Computational Geometry",
        "title_score": 1.0,
        "author_score": None if corporate else 0.0,
    }
    report = Path(original["artifacts"][0]["path"])
    original["observed_source_state"] = list(source_snapshot(capture).source_state)
    original["artifacts"] = [_save_report(report, [row])]
    original["captured_doi_inputs"] = captured_doi_inputs(original, capture)
    occurrence = resolution["checks"][0]["occurrences"][0]
    primary = occurrence["primary_record"]
    primary.update(url=primary_url, doi=doi, title=title, authors=[author], publication_year=year, authority="standards-body" if corporate else "author")
    edition = {"2019": "754", "2015": "1788", "2017": "1788.1"}.get(year, "")
    excerpt = (
        f"IEEE {edition}-{year}. {title}. Published: {year}-06-30. Society: {author}."
        if corporate
        else f"{author}. {title}. Discrete & Computational Geometry, {year}."
    )
    Path(primary["path"]).write_bytes(excerpt.encode())
    primary.update(excerpt=excerpt, digest=fixture_digest(excerpt.encode()))
    if corporate:
        crossref_path = tmp_path / "publisher-citation.txt"
        citation_text = f"{title}. IEEE Std {edition}-{year}. DOI {doi}."
        crossref_path.write_bytes(citation_text.encode())
        primary["edition_record"] = {
            "url": "https://ieeexplore.ieee.org/document/" + doi.rsplit(".", 1)[1],
            "authority": "publisher",
            "path": str(crossref_path),
            "digest": fixture_digest(citation_text.encode()),
            "excerpt": citation_text,
        }
    occurrence.update(doi=doi, line=2, field=kind, disposition="retain-local-" + kind, resolver_value=None if corporate else "Richard Shewchuk")
    resolution["checks"][0]["occurrences"] = [occurrence]
    return original, resolution, row


def test_routine_author_disposition(tmp_path: Path, author_citation: tuple[dict[str, Any], dict[str, Any], dict[str, Any]]) -> None:
    original, resolution, row = author_citation
    command, submission = _routine_submission(_routine_command(tmp_path, original), tmp_path, resolution)
    report = _routine_report(command, submission, tmp_path / "resolved.json")
    assert report["repository_readiness"] == "verification-complete"
    assert report["graph_proof_status"] == "not-certified"
    check = report["local_validation"][0]["scholarly_doi"]["checks"][0]
    assert check["accepted_dispositions"] == resolution["checks"][0]["occurrences"]
    assert check["unresolved_occurrences"] == []
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    if "edition_record" in primary:
        Path(primary["edition_record"]["path"]).write_bytes(b"wrong edition")
    else:
        primary["authors"] = row["resolved_authors"]
    rejected = _routine_report(command, submission, tmp_path / "blocked.json")
    assert rejected["repository_readiness"] == "blocked"
    assert rejected["local_validation"][0]["scholarly_doi"]["checks"][0]["accepted_dispositions"] == []


def test_primary_author_disposition_is_bound_to_original_citation(author_citation: tuple[dict[str, Any], dict[str, Any], dict[str, Any]]) -> None:
    original, resolution, row = author_citation
    occurrence = resolution["checks"][0]["occurrences"][0]
    primary = occurrence["primary_record"]
    doi, title, excerpt = primary["doi"], primary["title"], primary["excerpt"]
    corporate = occurrence["field"] == "issuer-year"
    edition = {"2019": "754", "2015": "1788", "2017": "1788.1"}.get(primary["publication_year"], "")
    content = base64.b64decode(row["source"]["content_base64"])
    validate_scholarly_doi_resolution(resolution, original, {})
    assert original["executions"][0]["exit_code"] == 1
    for change in ({"authors": ["Other"]}, {"doi": doi + "2"}, {"authority": "journal-archive"}):
        invalid = deepcopy(resolution)
        invalid["checks"][0]["occurrences"][0]["primary_record"].update(change)
        with pytest.raises(ValueError, match="DOI reconciliation"):
            validate_scholarly_doi_resolution(invalid, original, {})
    if corporate:
        excerpt = _check_standard_evidence(original, resolution)
    wrong_title = content.decode().replace(title, title + ": Implementation Guide", 1)
    with pytest.raises(ValueError, match="same local title"):
        _verify_primary({**row, "local_claims": wrong_title}, occurrence)
    # A different journal or standards edition cannot supply the missing DOI link.
    unrelated = excerpt.replace(f"IEEE {edition}-", "IEEE 999-") if corporate else excerpt.replace("Discrete & Computational Geometry", "Other Journal")
    Path(primary["path"]).write_bytes(unrelated.encode())
    primary.update(excerpt=unrelated, digest=fixture_digest(unrelated.encode()))
    with pytest.raises(ValueError, match="DOI reconciliation"):
        validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize("replacement", ["10.12345/example.2", "10.12345/example-extra", "10.12345/example/other"])
def test_primary_doi_must_match_complete_retained_identifier(tmp_path: Path, replacement: str) -> None:
    original, _verified, resolution, _capture = _scholarly_fixture(tmp_path, first_doi="10.12345/example")
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    altered = primary["excerpt"].replace(primary["doi"], replacement)
    Path(primary["path"]).write_bytes(altered.encode())
    primary.update(excerpt=altered, digest=fixture_digest(altered.encode()))
    with pytest.raises(ValueError, match="primary excerpt does not support"):
        validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize(
    ("report_doi", "primary_doi"), [("10.1234/%2562", "10.1234/%62"), ("10.1234/%2562", "10.1234/%2562"), ("10%2E1234/%2562", "10%2E1234/%2562")]
)
def test_primary_record_accepts_report_spelling_only_with_matching_evidence(tmp_path: Path, report_doi: str, primary_doi: str) -> None:
    original, _verified, resolution, _capture = _scholarly_fixture(tmp_path, first_doi=report_doi)
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    primary["doi"] = primary_doi
    # Printing the encoded resolver path as a bare DOI fails to confirm the cited identifier.
    with pytest.raises(ValueError, match="primary excerpt does not support"):
        validate_scholarly_doi_resolution(resolution, original, {})
    excerpt = primary["excerpt"].replace(report_doi, "10.1234/%62")
    Path(primary["path"]).write_bytes(excerpt.encode())
    primary.update(excerpt=excerpt, digest=fixture_digest(excerpt.encode()))
    validate_scholarly_doi_resolution(resolution, original, {})


def test_primary_passage_can_link_to_a_doi_foundation_page(tmp_path: Path) -> None:
    original, _verified, resolution, _capture = _scholarly_fixture(tmp_path)
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    excerpt = primary["excerpt"] + " See https://doi.org/the-identifier."
    Path(primary["path"]).write_bytes(excerpt.encode())
    primary.update(excerpt=excerpt, digest=fixture_digest(excerpt.encode()))
    validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize(
    "listings",
    [
        "{identity}\n\n{date}",
        *[f"<{tag}>{{identity}}</{tag}><{tag}>{{date}}</{tag}>" for tag in ("p", "article", "li", "tr")],
        "<ul><li>{identity}</ul>\n\n<p>{date}</p>",
        "<ol><li>Earlier<li>{identity}</ol>\n\n{date}",
        "<table><tr><td>{identity}</td></table>\n\n{date}",
        "<table><tbody><tr><td>{identity}</td></tbody></table>\n\n{date}",
    ],
)
def test_primary_evidence_cannot_join_two_listings(tmp_path: Path, listings: str) -> None:
    original, _verified, resolution, _capture = _scholarly_fixture(tmp_path)
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    identity = f"Brezinski. {primary['title']}. DOI {primary['doi']}."
    date = "Another listing. Publication year 2005."
    primary["excerpt"] = f"{identity} {date}"
    contents = listings.format(identity=identity, date=date)
    Path(primary["path"]).write_bytes(contents.encode())
    primary["digest"] = fixture_digest(contents.encode())
    with pytest.raises(ValueError, match="primary excerpt is absent"):
        validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize("prefix", ["<article>", "<article><ul><li>Previous listing</ul>"])
def test_primary_fields_can_span_paragraphs_within_one_article(tmp_path: Path, prefix: str) -> None:
    original, _verified, resolution, _capture = _scholarly_fixture(tmp_path)
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    contents = prefix + "<p>" + primary["excerpt"].replace(" Publication year", "</p>\n\n<p>Publication year") + "</p></article>"
    Path(primary["path"]).write_bytes(contents.encode())
    primary["digest"] = fixture_digest(contents.encode())
    validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize(("local", "expected"), [("123-2020", True), ("123-2020.1", False)])
def test_ieee_local_edition_requires_the_complete_designation(local: str, expected: bool) -> None:
    doi = "10.1234/standard"
    assert _issuer_anchor({"local_claims": f"IEEE Std {local}."}, {"publication_year": "2020"}, f"IEEE 123-2020. Published 2020. {doi}", {doi}, doi) is expected


@pytest.mark.parametrize(
    ("date_text", "supported"),
    [
        ("Published 2021", False),
        ("Published online: 12 March 2020", True),
        ("Publication Date: March 12, 2020", True),
        ("Publication year 2020. Publication date 2021.", False),
        ("Published online 2020. Published online 2021.", False),
        ("Published online 2020. Published in print 2021.", True),
        ("Publication year 2020. Publication date March 12, 2020.", True),
        ("Journal of Surveys, 2020.", True),
        ("Journal of Surveys 18(3):305-363, October 2020.", True),
        ("Journal of Surveys, pp. 2020-2021.", False),
        ("Journal of Surveys, pp. 42, 2020.", False),
        ("Journal of Surveys, 2021.", False),
        ("Journal of Surveys, submitted 2020. Published 2021.", False),
        ("Tome 11 (2020).", True),
        ("Volume 11 • Issue 3 • July 2020", True),
        ("Journal of Surveys, 2021. Volume 11 • Issue 3 • July 2020", False),
        ("Journal of Surveys, 2020. Volume 11 • Issue 3 • July 2021", False),
        ("Journal of Surveys 18(3):305-363, May 2021. Volume 11 • Issue 3 • July 2020", False),
        ("Journal of Surveys, 2019. Volume 11 • Issue 3 • July 2019. Published online 2020.", True),
        ("Journal of Surveys, 2020. Tome 11 (2021).", False),
        ("Journal of Surveys, 2020 - 2021.", False),
        ("Journal of Surveys 11, 3, Article 7 (July 2021). Volume 11 • Issue 3 • July 2020", False),
        ("Journal of Surveys 11, 3, Article 7 (July 2020). Volume 11 • Issue 3 • July 2020", True),
        ("Journal of Surveys 11, 3, Article 7 (July 2019). Volume 11 • Issue 3 • July 2019. Published online 2020.", True),
        ("Volume 11 • Issue 3 • July 2020\u20132021", False),
        ("Volume 11 • Issue 3 • July 2020. Volume 12 • Issue 1 • May 2021.", False),
        ("Volume 11 • Issue 3 • July 2019. Volume 12 • Issue 1 • May 2021. Published online 2020.", False),
        ("Volume 11 • Issue 3 • pp. 2020\u20132021", False),
        ("In: Proceedings of the 2020 Conference.", False),
        ("In: Proceedings of the Conference (2020).", False),
    ],
)
def test_publication_date_has_evidence_outside_title_and_doi(date_text: str, supported: bool) -> None:
    primary = {"title": "The 2020 Survey", "authors": ["Author"], "publication_year": "2020"}
    excerpt = f"Author. The 2020 Survey. {date_text} DOI 10.1234/work.2020."
    assert _primary_publication_year(excerpt, primary, "Journal of Surveys") is supported


def test_added_title_mismatch_changes_a_family_name_disposition() -> None:
    original = {"status": "MISMATCH", "mismatched_fields": ["authors"]}
    followup = {**original, "mismatched_fields": ["title", "authors"]}
    assert _scholarly_discrepancy(original, {}) != _scholarly_discrepancy(followup, {})


def test_primary_excerpt_cannot_end_partway_through_the_retained_doi(tmp_path: Path) -> None:
    original, _verified, resolution, _capture = _scholarly_fixture(tmp_path)
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    altered = primary["excerpt"] + "2"
    Path(primary["path"]).write_bytes(altered.encode())
    primary["digest"] = fixture_digest(altered.encode())
    with pytest.raises(ValueError, match="primary excerpt is absent"):
        validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize(
    ("url", "accepted"),
    [
        ("https://publisher.example/article/15", True),
        ("https://publisher.example?article=15&edition=2", True),
        ("https://publisher.example/article/a%2Fb?edition=%2f", True),
        ("https://alice:reader@publisher.example/article/%7Bdraft%7D?next=/a?b#part:2", True),
        ("https://publisher.example/article/{draft}", False),
        ("https://publisher.example/article?revision=[2]", False),
        ("https://publisher.example/article#part#two", False),
        ("https://bad|name@publisher.example/article", False),
        ("https://publisher.example/étude", False),
        ("https://publisher.example/article/%ZZ", False),
        ("https://publisher.example/article?edition=%2", False),
        ("https://publisher.example/article#%", False),
        ("https://[2001:db8::1]:443/article", True),
        ("https://[:::]/article", False),
        ("https://publisher.example\n", False),
        ("https://publisher.example/article\x00", False),
        ("https:///article", False),
        ("https://?article=15", False),
        ("https://:443/article", False),
        ("https://.../", False),
    ],
)
def test_primary_and_edition_records_require_https_hostname(tmp_path: Path, url: str, accepted: bool) -> None:
    _original, _verified, resolution, _capture = _scholarly_fixture(tmp_path)
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    primary["url"] = url
    primary["edition_record"] = {**{key: primary[key] for key in ("path", "digest", "url", "excerpt")}, "authority": "publisher"}
    root = load_schema(SCHEMA_ROOT / "synthesis-payload.schema.json")
    row = root["properties"]["validation_reconciliation"]["items"]
    schema = {"$defs": root["$defs"], **row["properties"]["scholarly_doi_resolution"]}
    paths = [item.path for item in schema_diagnostics(resolution, schema)]
    prefix = "$.checks[0].occurrences[0].primary_record."
    assert paths == ([] if accepted else [prefix + "edition_record.url", prefix + "url"])


def test_missing_resolver_field_cannot_clear_publication_disagreement(tmp_path: Path) -> None:
    original, _verified, resolution, _capture = _scholarly_fixture(tmp_path)
    occurrence = resolution["checks"][0]["occurrences"][0]
    root = load_schema(SCHEMA_ROOT / "synthesis-payload.schema.json")
    row = root["properties"]["validation_reconciliation"]["items"]
    schema = {"$defs": root["$defs"], **row["properties"]["scholarly_doi_resolution"]}
    assert not schema_diagnostics(resolution, schema)
    occurrence["resolver_field"] = "created"
    assert any(item.path.endswith(".resolver_field") and item.code == "enum" for item in schema_diagnostics(resolution, schema))
    primary = occurrence.pop("primary_record")
    assert any(item.path.endswith(".primary_record") and item.code == "required" for item in schema_diagnostics(resolution, schema))
    occurrence["primary_record"] = primary
    occurrence.update(resolver_field="published-online", resolver_value=None)
    assert schema_diagnostics(resolution, schema)
    with pytest.raises(ValueError, match="exact local/resolver disagreement"):
        validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize(("given", "deposited"), [("A. B.", "B. Example"), ("Alice Bob", "Bob Example")])
def test_family_name_disposition_keeps_the_full_author_before_the_title(given: str, deposited: str) -> None:
    author = f"Example, {given}".rstrip(".")
    occurrence = {
        "primary_record": {"authors": [f"{given} Example"], "title": "A study", "publication_year": "2020"},
        "field": "family-name",
        "disposition": "retain-local-family-name",
        "resolver_value": deposited,
    }
    row = {
        "local_claims": f'{author}. "A study." Journal, 2020.',
        "status": "MISMATCH",
        "resolved_authors": [deposited],
        "mismatched_fields": ["authors"],
        "title_score": 1.0,
        "author_score": 0.0,
        "resolved_year": "2020",
        "local_years": ["2020"],
    }
    _verify_primary_author(row, occurrence)
    journal = {**row, "resolved_container": "Journal of Studies", "local_years": ["2019", "2020"]}
    citation = f'{author}. "A study." *J. Studies* 18 (2020), 1-5. Updated, 2019.'
    _verify_primary_author({**journal, "local_claims": citation}, occurrence)
    _verify_primary_author({**journal, "resolved_container": "J. Studies", "local_claims": citation}, occurrence)
    with pytest.raises(ValueError, match="same local title and publication year"):
        _verify_primary_author({**journal, "local_claims": citation.replace("(2020)", "(2019)").replace("Updated, 2019", "Updated, 2020")}, occurrence)
    with pytest.raises(ValueError, match="captured citation"):
        _verify_primary_author({**row, "local_claims": row["local_claims"].replace("Example", "Other", 1)}, occurrence)
