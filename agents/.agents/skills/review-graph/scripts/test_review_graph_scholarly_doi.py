"""Primary publication records reconcile dates without excusing wrong identities."""

import base64
import errno
import json
import os
import re
import shutil
from copy import deepcopy
from dataclasses import replace
from email.message import Message
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError

import pytest
from capture_scope import _scope_data
from review_graph_citations import DoiPlan, DoiRequest
from review_graph_doi import (
    _compare_reports,
    _inventory,
    _issuer_anchor,
    _primary_excerpt,
    _primary_publication_year,
    _verify_primary,
    _verify_primary_author,
    accepted_doi_inputs,
    delivery_doi_review,
    validate_scholarly_doi_resolution,
)
from review_graph_doi_transport import _transport_failure
from review_graph_plan import plan_from_document
from review_graph_reuse import regular_file_fingerprint, snapshot_fingerprint, source_snapshot
from review_graph_runtime import JournalEventRequest, append_journal_event, build_synthesis_bundle, compile_review, main, materialize_dispatches
from review_graph_schema import load_schema, schema_diagnostics
from review_graph_synthesis import validate_synthesis
from test_support_review_graph import ROUTING_CATALOG, SCHEMA_ROOT, SKILL_ROOT, _captured_rust_repository, _json_plan, _materialize, _sparse_plan_document
from test_support_review_graph_doi import (
    CFF_CONTENT,
    _accept_report,
    _bind_plan,
    _compile_validator,
    _observed_row,
    _report_fixture_rows,
    _requirement,
    _save_report,
    _software_row,
    _source_capture,
    _validation_record,
)
from test_support_review_graph_evidence import _synthesis_payload
from test_support_review_graph_integrity import fixture_digest
from test_support_review_graph_lifecycle import _compile_repair_fixture_entry

from bibliography_context import Doi
from validate_reference_dois import DoiEntry, ResolvedDoi, extract_entries, validate_entries, validate_entry, verify_report_result


def _resolved(claims: str, metadata: dict[str, Any], doi: str = "10.1234/example") -> ResolvedDoi:
    result = validate_entry(DoiEntry(Doi.parse(doi), 1, claims), 1, lambda *_: metadata)
    assert isinstance(result, ResolvedDoi)
    return result


def _scholarly_fixture(
    tmp_path: Path, *, mixed: bool = False, first_doi: str = "10.24033/rhm.30", first_resolver_url: str | None = None, adjacent: bool = False
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Bind original and verified DOI records to a scholarly citation and its captured source."""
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
        metadata = {"title": title, "author": [{"family": name} for name in authors], "issued": {"date-parts": [[int(resolved)]]}}
        row = _observed_row(source, line, metadata)
        assert (row["status"], row["mismatched_fields"], row["local_years"]) == ("MISMATCH", ["year"], [local])
        rows.append({**row, "doi": doi})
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

    def report(name: str, *, verified: bool) -> dict[str, Any]:
        entries = list(rows)
        if mixed:
            entries.append({**_software_row(tmp_path, source, verified=verified), "line": 5})
        record = _validation_record(tmp_path / f"{name}.json", entries, capture, cff=CFF_CONTENT if mixed and verified else None)
        record.update(_accept_report(record, capture))
        return record

    original = report("original", verified=False)
    verified = report("verified", verified=True)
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
    with pytest.raises(ValueError, match="captured CFF bytes"):
        _accept_report(verified, capture)
    # Previously accepted digest bindings also require corroboration at synthesis.
    verified["captured_software_inputs"] = {citation["path"]: citation["digest"]}
    with pytest.raises(ValueError, match="captured CFF bytes"):
        validate_scholarly_doi_resolution(resolution, original, {verified["evidence_id"]: verified})
    # Even a matching plan digest cannot establish the claimed identity.
    _bind_plan(verified, rows[0]["source"], report, cff=cff)
    with pytest.raises(ValueError, match="invalid DOI result"):
        _accept_report(verified, capture)
    with pytest.raises(ValueError, match="invalid DOI result"):
        validate_scholarly_doi_resolution(resolution, original, {verified["evidence_id"]: verified})


@pytest.mark.parametrize(
    ("field", "defect"), [("source", "missing"), ("canonical_software", "wrong-bytes"), ("source", "invalid-base64"), ("canonical_software", "unknown-digest")]
)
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
    with pytest.raises(ValueError, match=r"capture|base64"):
        _accept_report(verified, capture)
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
    source = {"path": str(markdown), "digest": fixture_digest(content), "content_base64": base64.b64encode(content).decode()}
    row = _observed_row(source, 1, {"title": "Example"})
    row["doi"] = "10.1234/stra%C3%9Fe%2562"
    del row["source"]["content_base64"]
    request = DoiRequest(str(markdown), None, str(tmp_path / "report.json"))
    plan = DoiPlan(request, fixture_digest(content), None, (("10.1234/straße%62", 1),))
    captures = {source["digest"]: content}
    (checked,) = _inventory([row], plan, captures).values()
    assert checked.local_years == ()
    assert checked.entry == extract_entries(content.decode())[0]
    for other in ("10.1234/strasse%2562", "10.1234/stra%C3%9Feb", "10.1234/stra"):
        with pytest.raises(ValueError, match="DOI occurrence is absent"):
            _inventory([{**row, "doi": other}], plan, captures)


def _checker_report(markdown: str, rows: list[dict[str, Any]], source: dict[str, Any]) -> list[dict[str, Any]]:
    """Run the citation checker against fixture lookup results and attach the source to every row."""
    resolved = {
        row["doi"]: {
            **({"DOI": row["reported_doi"]} if row.get("reported_doi") is not None else {}),
            "title": row["resolved_title"],
            "author": row.get("author", [{"family": name} for name in row["resolved_authors"]]),
            "issued": {"date-parts": [[int(row["resolved_year"])]]},
            **{key: row[key] for key in ("edition", "edition-number", "version") if key in row},
            **{key: {"date-parts": [[int(value)]]} for key, value in row.get("date_provenance", {}).items()},
        }
        for row in rows
    }
    results = validate_entries(extract_entries(markdown), 1.0, lambda doi, _timeout: resolved[doi.value])
    return [{**result.to_json_object(), "source": source} for result in results]


def _save_captured_report(record: dict[str, Any], capture: dict[str, Any], rows: list[dict[str, Any]], references: bytes) -> None:
    """Bind the checker report to the fixture's exact README bytes and refreshed source state."""
    record["artifacts"] = [_save_report(Path(record["artifacts"][0]["path"]), rows)]
    capture["repository_path_fingerprints"]["README.md"] = regular_file_fingerprint("README.md", references)
    capture["repository_state_fingerprint"] = snapshot_fingerprint(capture)
    record["observed_source_state"] = list(source_snapshot(capture).source_state)
    _bind_plan(record, rows[0]["source"], Path(record["artifacts"][0]["path"]))
    record["captured_doi_inputs"] = {rows[0]["source"]["path"]: fixture_digest(references)}


def _publisher_title_fixture(tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str]:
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
    rows = _checker_report(text, [{"doi": doi, "resolved_title": deposited, "resolved_authors": ["Pachner"], "resolved_year": "1991"}], source)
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
        item.update(resolved_year=year, date_provenance={"issued": year})
    readme_rows = _checker_report(base64.b64decode(readme_source["content_base64"]).decode(), readme_rows, readme_source)
    assert all(item["status"] == "OK" for item in readme_rows)
    original["artifacts"] = [_save_report(bibliography, rows), _save_report(readme, readme_rows)]
    failed = original["executions"][0]
    _bind_plan(original, source, bibliography)
    original["executions"].append({**failed, "command": "second", "artifact_paths": [str(readme)], "result": "passed", "exit_code": 0})
    _bind_plan(original, readme_source, readme, index=1)
    original["captured_doi_inputs"] = {
        path: digest for index in (0, 1) for path, digest in _accept_report(original, capture, index)["captured_doi_inputs"].items()
    }
    assert original["captured_doi_inputs"] == {source["path"]: source["digest"], readme_source["path"]: readme_source["digest"]}
    return original, resolution, row, text


def test_unmatched_dispositions_do_not_hide_valid_ones(tmp_path: Path) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"compiled validator")
    path = Path(original["artifacts"][0]["path"])
    rows = _report_fixture_rows(path)
    rows[1] = _observed_row(
        rows[1]["source"], 3, {"title": "Matrix Computations", "author": [{"family": "Golub"}, {"family": "Van Loan"}], "issued": {"date-parts": [[2013]]}}
    )
    assert rows[1]["status"] == "OK"
    original["artifacts"] = [_save_report(path, rows)]
    occurrences = resolution["checks"][0]["occurrences"]
    occurrences.append({**occurrences[0], "line": 999})
    review = delivery_doi_review(original, resolution, {})
    assert not review["reconciled"]
    check = review["checks"][0]
    assert check["accepted_dispositions"] == occurrences[:1]
    assert [(row["line"], row["diagnostic"]) for row in check["unresolved_occurrences"]] == [
        (3, "This occurrence already passed."),
        (999, "No occurrence matches this DOI and line."),
    ]


@pytest.mark.parametrize("variant", ["title", "venue", "venue-year", "series", "imprint", "edition"])
def test_publisher_confirmed_variants_reach_delivery(tmp_path: Path, variant: str) -> None:
    original, _, resolution, capture = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"compiled validator")
    check = resolution["checks"][0]
    occurrence = check["occurrences"][0]
    check["occurrences"] = [occurrence]
    doi = occurrence["doi"]
    title = "A method for constructing Voronoi Diagrams"
    deposited = title.removesuffix(" Diagrams") if variant == "title" else title
    venue = "Example Press" if variant == "imprint" else "BIT Numerical Mathematics"
    resolver = "BIT" if variant.startswith("venue") else venue
    if variant == "series":
        resolver = "Lecture Notes in Computing"
        venue = f"Proceedings of Example Conference. {resolver}"
    year = 2005 if variant in ("title", "venue") else 2018
    authors = [{"family": "Lee", "given": "Avery"}, {"family": "Reed", "given": "Blair"}]
    raw: dict[str, Any] = {"title": deposited, "DOI": doi, "issued": {"date-parts": [[year]]}, "author": authors}
    if variant != "imprint":
        raw["container-title"] = resolver
    edition = ""
    if variant == "edition":
        raw["edition-number"] = "2"
        edition = "Second edition. "
    details = f"{venue}, 2005" if variant == "imprint" else f"{venue} 12, no. 1 (July 26, 2005): e1001745"
    content = f'Avery Lee and Blair Reed. "{title}." {edition}{details}. DOI: {doi}'.encode()
    source = {"path": str(tmp_path / "README.md"), "digest": fixture_digest(content), "content_base64": base64.b64encode(content).decode()}
    row = _observed_row(source, 1, raw)
    _save_captured_report(original, capture, [row], content)
    primary = occurrence["primary_record"]
    primary.update(title=title, authors=["Lee", "Reed"] if variant == "edition" else ["Avery Lee", "Blair Reed"], authority="publisher")
    if variant != "edition":
        primary["venue"] = venue
    if variant in ("title", "venue"):
        occurrence.update(field=variant, disposition="retain-local-" + variant, resolver_value=deposited if variant == "title" else resolver)
    excerpt = f"Avery Lee and Blair Reed. {title}. {edition}Venue: {venue}. Publication year 2005. DOI {doi}."
    for listing in (
        excerpt,
        excerpt.replace(edition or venue, "Third edition." if edition else "Different Journal"),
        excerpt.replace("Lee and", "Lee, Smith and"),
        excerpt.replace("Avery Lee", "Casey Lee"),
        excerpt.replace(title, title + " Part II"),
    ):
        primary.update(excerpt=listing, digest=fixture_digest(listing.encode()))
        Path(primary["path"]).write_bytes(listing.encode())
        if listing == excerpt:
            validate_scholarly_doi_resolution(resolution, original, {})
        assert delivery_doi_review(original, resolution, {})["reconciled"] == (listing == excerpt), row


@pytest.mark.parametrize("kind", ["edition", "subtitle", "imprint", "year", "catalog", "catalog-edition", "chapter", "page", "xml"])
def test_structured_publication_in_delivery_and_proof(tmp_path: Path, kind: str) -> None:
    """A complete publication can settle a dispute, but a different record cannot."""
    original, _, resolution, capture = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"compiled validator")
    check = resolution["checks"][0]
    occurrence = check["occurrences"][0]
    check["occurrences"] = [occurrence]
    raw, content, evidence = _structured_record(tmp_path, kind, occurrence)
    primary = occurrence["primary_record"]
    source = {"path": str(tmp_path / "README.md"), "digest": fixture_digest(content), "content_base64": base64.b64encode(content).decode()}
    _save_captured_report(original, capture, [_observed_row(source, 1, raw)], content)
    for text in (evidence.replace("2005", "2006", 1), evidence):
        _store_primary(primary, text)
        review = delivery_doi_review(original, resolution, {})
        assert review["reconciled"] == (text == evidence), review
        if text == evidence:
            validate_scholarly_doi_resolution(resolution, original, {})
        else:
            with pytest.raises(ValueError, match=r"publisher|year|date|page|XML|metadata"):
                validate_scholarly_doi_resolution(resolution, original, {})

    # Isolate each fault against the valid record, retaining all other evidence.
    _check_conflicting_evidence(kind, evidence, original, resolution)
    if kind == "edition":
        evidence += "\nSecond edition"
        expected = "The copyright page lists a conflicting edition."
    elif kind == "imprint":
        evidence = evidence.replace("2010 2005", "print 2010, online 2005")
        expected = "The visible dates disagree with the print and online years."
    elif kind == "year":
        _save_captured_report(original, capture, [_observed_row(source, 1, {**raw, "ISBN": None})], content)
        assert delivery_doi_review(original, resolution, {})["reconciled"]
        evidence = evidence.replace("ISBN: 0-8044-2957-X", "ISBN: 0-8044-2957-1")
        expected = "The visible ISBN differs."
    elif kind in {"catalog", "catalog-edition"}:
        evidence, expected = _invalid_catalog_edition(kind, evidence)
    elif kind == "xml":
        evidence = evidence.replace("2005-04-01", "sensitive-publisher-text")
        expected = "Invalid article XML cover date."
    elif kind == "page":
        Path(primary["registration"]["path"]).write_bytes(b"changed")
        expected = "Registration record digest mismatch."
    elif kind == "chapter":
        del primary["venue"]
        expected = "Structured publisher evidence requires a venue."
    else:
        return
    _store_primary(primary, evidence)
    review = delivery_doi_review(original, resolution, {})
    assert not review["reconciled"]
    assert review["checks"][0]["unresolved_occurrences"][0]["diagnostic"] == expected
    with pytest.raises(ValueError, match=re.escape(expected)) as failure:
        validate_scholarly_doi_resolution(resolution, original, {})
    assert str(failure.value) == expected


def _invalid_catalog_edition(kind: str, evidence: str) -> tuple[str, str]:
    if kind == "catalog-edition":
        return evidence.replace("<li>Edition number: 3</li>", ""), "The catalog is missing the cited edition."
    return evidence.replace("</ul>", "<li>Edition number: 2</li></ul>"), "The catalog edition conflicts with the cited book."


def _check_first_edition(primary: dict[str, Any], evidence: str, original: dict[str, Any], resolution: dict[str, Any]) -> None:
    first = evidence.replace("</ul>", "<li>Edition number: 1</li></ul>")
    _store_primary(primary, first)
    assert delivery_doi_review(original, resolution, {})["reconciled"]
    validate_scholarly_doi_resolution(resolution, original, {})
    for conflict in ("Edition: Third edition", "Edition number: 1", "Edition: unknown"):
        _store_primary(primary, first.replace("</ul>", f"<li>{conflict}</li></ul>"))
        assert not delivery_doi_review(original, resolution, {})["reconciled"]
        with pytest.raises(ValueError, match=r"(?i)edition"):
            validate_scholarly_doi_resolution(resolution, original, {})
    _store_primary(primary, first + "<ul><li>Edition number: 2</li></ul>")
    with pytest.raises(ValueError, match=r"(?i)edition"):
        validate_scholarly_doi_resolution(resolution, original, {})


def _check_conflicting_evidence(kind: str, evidence: str, original: dict[str, Any], resolution: dict[str, Any]) -> None:
    """Hold the underlying DOI report fixed while changing one source claim at a time."""
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    if kind == "catalog":
        _check_first_edition(primary, evidence, original, resolution)
        for other in (evidence.replace("1-79309-4", "1-79309-40"), evidence.replace("Hardcover ISBN", "Previous edition ISBN")):
            _store_primary(primary, other)
            assert not delivery_doi_review(original, resolution, {})["reconciled"]
            with pytest.raises(ValueError, match=r"^The catalog ISBN differs\.$"):
                validate_scholarly_doi_resolution(resolution, original, {})
        for fault in ("</ul><ul>", "<li>Edition: 3</li>", "<li>Publication date: 2004</li>"):
            split = evidence.replace("<li>Publisher:", fault + "<li>Publisher:")
            _store_primary(primary, split)
            assert not delivery_doi_review(original, resolution, {})["reconciled"], fault
    elif kind == "page":
        registration = primary["registration"]
        url = registration["url"]
        for other in (url.replace("api.crossref.org", "example.org"), url + "-other"):
            registration["url"] = other
            assert not delivery_doi_review(original, resolution, {})["reconciled"], other
        registration["url"] = url
    elif kind == "imprint":
        primary["kind"] = "publisher-chapter"
        chapter = evidence.replace("</head>", '<meta name="citation_inbook_title" content="Other"></head>')
        _store_primary(primary, chapter)
        assert not delivery_doi_review(original, resolution, {})["reconciled"]
        primary["kind"] = "publisher-metadata"
    elif kind == "year":
        ranged = evidence.replace("print 2005", "print 2005\u201306")
        _store_primary(primary, ranged)
        assert not delivery_doi_review(original, resolution, {})["reconciled"]
        _store_primary(primary, evidence)


def _store_primary(primary: dict[str, Any], text: str) -> None:
    content = text.encode()
    Path(primary["path"]).write_bytes(content)
    primary["digest"] = fixture_digest(content)


def _publisher_listing(kind: str, title: str, doi: str) -> str:
    head = {"title": title, "doi": doi, "author": "Avery Lee", "publication_date": "2005", "publisher": "Example Press"}
    if kind == "chapter":
        head.update(inbook_title="Proceedings", conference_abbrev="XYZ", firstpage="1", lastpage="8")
        body = f"<h2>Cite this paper</h2><p>Lee, A. (2005). {title}. In: Jones, B. (ed) Proceedings. XYZ 2005. Series, vol 17. Example Press. {doi}</p>"
    else:
        head.update(online_date="2010")
        dates, isbn = "2010 2005", "9780521793094"
        if kind == "year":
            dates, isbn = "print 2005, online 2010", "0-8044-2957-X"
            head.update(isbn=isbn)
        body = f"<li>Publisher: Example Press Publication date: {dates} ISBN: {isbn} DOI: {doi}</li>"
    return "<head>" + "".join(f'<meta name="citation_{key}" content="{val}">' for key, val in head.items()) + "</head>" + body


def _catalog_record(kind: str, title: str, doi: str) -> tuple[str, str, str]:
    evidence = (
        f"<h2>Bibliographic information</h2><ul><li>Book title: {title}</li><li>Authors: Avery Lee</li><li>DOI: {doi}</li>"
        "<li>Publisher: Example Press London</li><li>Copyright information: Example Press London 2005</li>"
        "<li>Hardcover ISBN: 978-0-521-79309-4 (hardcover)</li></ul>"
    )
    if kind == "catalog-edition":
        return "edition", "3rd ed. Example Press, 2005.", evidence.replace("</ul>", "<li>Edition number: 3</li></ul>")
    return "venue", "Example Press, 2005.", evidence


def _structured_record(tmp_path: Path, kind: str, occurrence: dict[str, Any]) -> tuple[dict[str, Any], bytes, str]:
    doi = occurrence["doi"]
    primary = occurrence["primary_record"]
    primary.pop("excerpt")
    title = "Computational Geometry"
    raw: dict[str, Any] = {"title": title, "DOI": doi, "author": [{"given": "Avery", "family": "Lee"}], "issued": {"date-parts": [[2005]]}}
    primary.update(venue="Example Press", authors=["Avery Lee"], authority="publisher", kind="publisher-book")
    details = "Example Press, 2005."
    field, value = "venue", None
    if kind in {"page", "xml"}:
        title = "A method for constructing Voronoi Diagrams"
        field, value = "title", title.removesuffix(" Diagrams") if kind == "page" else title.replace("Diagrams", "D1agrams")
        primary.update(venue="Journal", kind="article-" + kind)
        details = "Journal 4, no. 2 (2005): 74-123."
        raw.update(title=value, volume="4", issue="2", page="74-123", type="journal-article")
        raw["container-title"] = "Journal"
        path = tmp_path / "registration.json"
        path.write_bytes(json.dumps({"message": {**raw, "title": [value], "container-title": ["Journal"]}}).encode())
        primary["registration"] = {"path": str(path), "digest": fixture_digest(path.read_bytes()), "url": f"https://api.crossref.org/works/{doi}"}
        evidence = f"{title}\nAvery Lee\nJournal, Vol. 4, No. 2, April 2005, Pages 74-123."
        if kind == "xml":
            evidence = (
                f"<article><coredata><doi>{doi}</doi><title>{title}</title><publicationName>Journal</publicationName>"
                "<coverDisplayDate>April 2005</coverDisplayDate><coverDate>2005-04-01</coverDate></coredata></article>"
            )
    elif kind in {"catalog", "catalog-edition"}:
        field, details, evidence = _catalog_record(kind, title, doi)
    elif kind in {"edition", "subtitle"}:
        if kind == "edition":
            field = "edition"
            details = "3rd ed. " + details
        else:
            field, value = "title", title
            title += ": An Introduction"
        edition = "\nThird edition" if kind == "edition" else ""
        evidence = f"Avery Lee\n{title}{edition}\fDOI {doi}\n© 2005 Example Press"
    else:
        evidence = _publisher_listing(kind, title, doi)
        primary["kind"] = "publisher-metadata"
        if kind == "chapter":
            primary.update(kind="publisher-chapter", venue="Proceedings")
            value = raw["container-title"] = "Series"
            details = "In Proceedings, Series, vol. 17, Example Press, 2005, pp. 1-8."
        else:
            raw["published-online"] = {"date-parts": [[2010]]}
            field, value = "year", "2010"
            occurrence["resolver_field"] = "published-online"
            if kind == "year":
                raw.update(type="book", publisher="Example Press", ISBN="0-8044-2957-X")
    primary["title"] = title
    occurrence.update(field=field, resolver_value=value, disposition="retain-local-" + ("publication-year" if field == "year" else field))
    content = f'Lee, A. "{title}." {details} DOI: {doi}'.encode()
    if (isbn := {"year": "0-8044-2957-X", "catalog": "9780521793094"}.get(kind)) is not None:
        content += f" ISBN: {isbn}".encode()
    return raw, content, evidence


def test_publisher_title_disposition_binds_only_the_failed_bibliography(tmp_path: Path) -> None:
    original, resolution, row, text = _publisher_title_fixture(tmp_path)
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
        original["artifacts"] = [_save_report(bibliography, [{**row, **change}])]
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
    row = _resolved(
        f'{byline}. "{title}." Journal, 2020.', {"title": deposited, "author": [{"family": name} for name in resolved], "issued": {"date-parts": [[2020]]}}
    )
    if supported:
        _verify_primary_author(row, occurrence)
    else:
        with pytest.raises(ValueError, match="author disposition"):
            _verify_primary_author(row, occurrence)


@pytest.mark.parametrize("first_doi", ["10.1007/example", "10.12345/paper.2018"])
@pytest.mark.parametrize("adjacent", [False, True])
def test_checker_output_reconciles_doi_digits_and_adjacent_items(tmp_path: Path, first_doi: str, adjacent: bool) -> None:
    original, _verified, resolution, _capture = _scholarly_fixture(tmp_path, first_doi=first_doi, adjacent=adjacent)
    rows = _report_fixture_rows(Path(original["artifacts"][0]["path"]))
    source = rows[0]["source"]
    markdown = base64.b64decode(source["content_base64"]).decode()
    reported = _checker_report(markdown, rows, source)
    assert [row["local_years"] for row in reported] == [["2005"], ["2013"]]
    original["artifacts"] = [_save_report(Path(original["artifacts"][0]["path"]), reported)]
    validate_scholarly_doi_resolution(resolution, original, {original["evidence_id"]: original})


@pytest.mark.parametrize(("title", "observed_years"), [("Accurate Sum and Dot Product", ["2005"]), ("A survey of 1955\u20131988", ["1955", "1988", "2005"])])
def test_issue_year_reconciles_with_four_digit_pages(tmp_path: Path, title: str, observed_years: list[str]) -> None:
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
    rows = _checker_report(markdown, [resolver], source)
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
    tmp_path: Path, doi: str, title: str, authors: list[str], year: str, online: str, authority: str, url: str, listing: str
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
    rows = _checker_report(markdown, [resolver], source)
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


@pytest.mark.parametrize(
    ("ending", "byline", "authors", "years", "supported"),
    [
        (". DOI 10.1234/work.", "Brezinski", ["Brezinski"], ("2005", "2005"), True),
        (".", "Kalibera, Tomas, Jones, Richard E.", ["Kalibera", "Jones"], ("2005", "2005"), True),
        (";", "Kalibera, Tomas, Jones, Richard E.", ["Kalibera", "Jones"], ("2005", "2006"), False),
        (" on the Conf. on Methods.", "Brezinski", ["Brezinski"], ("2006", "2005"), False),
        (" at the Intl. Conf. on Methods.", "Kalibera, Tomas, Jones, Richard E.", ["Kalibera", "Jones"], ("2006", "2005"), False),
        (". DOI 10.1234/work.", "Brezinski", ["Brezinski"], ("2005", "2006"), False),
    ],
)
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
    assert not _primary_publication_year(excerpt + " Fixture Journal (2006).", primary, None)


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
    row = _resolved(excerpt, {"title": title, "container-title": "ACM Transactions on Mathematical Software"}, doi)
    if defect not in {"", "venue-comma", "repeated-title"}:
        with pytest.raises(ValueError, match="primary excerpt does not support"):
            _primary_excerpt(primary, row=row, field="year")
    else:
        _primary_excerpt(primary, row=row, field="year")


@pytest.mark.parametrize(
    ("style", "punctuation", "defect"),
    [
        ("escaped", "", None),
        ("wrapped-escaped", ".", None),
        ("angle-escaped", ".,;", None),
        ("wrapped-escaped", ",", "different-line"),
        ("escaped", ";", "different-target"),
        ("angle-escaped", ".", "different-line"),
    ],
)
def test_escaped_inline_doi_reconciles_only_its_retained_destination(tmp_path: Path, style: str, punctuation: str, defect: str | None) -> None:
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
    reported = _checker_report(markdown, rows, source)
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
        assert _accept_report(original, capture)["captured_doi_inputs"] == original["captured_doi_inputs"]
        validate_scholarly_doi_resolution(resolution, original, {original["evidence_id"]: original})
    else:
        with pytest.raises(ValueError, match="DOI occurrence is absent"):
            _accept_report(original, capture)
        with pytest.raises(ValueError, match="DOI occurrence is absent"):
            validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize(
    ("style", "defect"),
    [
        ("full", None),
        ("full-multiline", None),
        ("collapsed", None),
        ("shortcut", None),
        ("full", "different-target"),
        ("full-multiline", "different-line"),
        ("collapsed", "unresolved"),
        ("shortcut", "different-year"),
    ],
)
def test_reference_use_reconciles_only_its_retained_destination_and_claims(tmp_path: Path, style: str, defect: str | None) -> None:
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
    reported = _checker_report(markdown, rows, source)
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
        assert _accept_report(original, capture)["captured_doi_inputs"] == original["captured_doi_inputs"]
        validate_scholarly_doi_resolution(resolution, original, {original["evidence_id"]: original})
    else:
        message = "local publication year differs" if defect == "different-year" else "DOI occurrence is absent"
        with pytest.raises(ValueError, match=message):
            _accept_report(original, capture)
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
    execution.update(working_directory=str(subdirectory), artifact_paths=[declared])
    resolution["checks"][0]["original_report"] = declared
    before = deepcopy(original)
    assert _accept_report(original, capture)["captured_doi_inputs"] == original["captured_doi_inputs"]
    review = delivery_doi_review(original, resolution, {})
    assert review["reconciled"], review
    assert review["checks"][0]["original_report"] == declared
    assert original == before
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="software DOI reconciliation"):
        _accept_report(original, capture)
    assert not delivery_doi_review(original, resolution, {})["reconciled"]


@pytest.mark.parametrize("kind", ["source", "inconclusive"])
def test_report_must_cover_all_parsed_occurrences(tmp_path: Path, kind: str) -> None:
    original, _, resolution, capture = _scholarly_fixture(tmp_path)
    original.update(failure_kind=kind, artifact_digest=fixture_digest(b"failed"))
    path = Path(original["artifacts"][0]["path"])
    rows = _report_fixture_rows(path)
    rows.pop()
    resolution["checks"][0]["occurrences"].pop()
    original["artifacts"] = [_save_report(path, rows)]
    before = deepcopy(original), path.read_bytes()
    with pytest.raises(ValueError, match="software DOI reconciliation"):
        _accept_report(original, capture)
    delivery = delivery_doi_review(original, resolution, {})
    assert not delivery["reconciled"]
    assert "cover the captured bibliography" in delivery["error"]
    with pytest.raises(ValueError, match="cover the captured bibliography"):
        validate_scholarly_doi_resolution(resolution, original, {})
    assert (original, path.read_bytes()) == before


@pytest.mark.parametrize("ending", [" \u2014 a sequel", " 2", ": 3D grids"])
def test_extended_primary_title_cannot_settle_year(tmp_path: Path, ending: str) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"failed")
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    excerpt = primary["excerpt"].replace(primary["title"], primary["title"] + ending)
    Path(primary["path"]).write_bytes(excerpt.encode())
    primary.update(excerpt=excerpt, digest=fixture_digest(excerpt.encode()))
    assert not delivery_doi_review(original, resolution, {})["reconciled"]
    with pytest.raises(ValueError, match="title"):
        validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize("defect", ["unplanned", "wrong-kind", "unbound"])
def test_unbound_report_cannot_supply_evidence(tmp_path: Path, defect: str) -> None:
    original, _, resolution, capture = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"failed")
    if defect == "unplanned":
        original.pop("doi_plans")
    elif defect == "wrong-kind":
        original["artifacts"][0]["kind"] = "log"
    else:
        original["executions"][0]["artifact_paths"] = []
    before = deepcopy(original)
    with pytest.raises(ValueError, match="software DOI reconciliation"):
        _accept_report(original, capture)
    assert not delivery_doi_review(original, resolution, {})["reconciled"]
    assert original == before


@pytest.mark.parametrize("field", ["edition", "edition-number", "version"])
def test_single_issued_year_cannot_hide_resolver_edition(tmp_path: Path, field: str) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"failed")
    report = Path(original["artifacts"][0]["path"])
    rows = _report_fixture_rows(report)
    rows[0][field] = "2"
    source = rows[0]["source"]
    checked = _checker_report(base64.b64decode(source["content_base64"]).decode(), rows, source)
    original["artifacts"] = [_save_report(report, checked)]
    before = deepcopy(original), report.read_bytes()

    review = delivery_doi_review(original, resolution, {})
    assert not review["reconciled"]
    assert checked[0]["mismatched_fields"] == ["year", "edition"]
    assert checked[1]["mismatched_fields"] == ["year"]
    assert review["checks"][0]["accepted_dispositions"] == resolution["checks"][0]["occurrences"][1:]
    with pytest.raises(ValueError, match="year-only"):
        validate_scholarly_doi_resolution(resolution, original, {})
    assert (original, report.read_bytes()) == before


@pytest.mark.parametrize(
    ("index", "byline", "accepted", "title_first"),
    [
        (0, "Claude Brezinski", True, False),
        (0, "C. Brezinski", True, True),
        (0, "Anne\u2010Marie Brezinski", True, True),
        (0, "Anne\u2011Marie Brezinski", True, False),
        (0, "Anne—Marie Brezinski", False, True),
        (0, "Smith and Brezinski", False, True),
        (0, "Brezinski, Smith", False, False),
        (0, "Smith + Brezinski", False, False),
        (1, "Gene H. Golub and Charles F. Van Loan", True, True),
        (1, "Gene H. Golub, Jane Smith, and Charles F. Van Loan", False, False),
        (1, "Van Loan, Golub", False, True),
    ],
)
def test_surname_only_year_review_checks_entire_primary_byline(tmp_path: Path, index: int, byline: str, *, accepted: bool, title_first: bool) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"failed")
    occurrences = resolution["checks"][0]["occurrences"]
    primary = occurrences[index]["primary_record"]
    title = primary["title"]
    listing = f"{title}. {byline}" if title_first else f"{byline}. {title}"
    excerpt = primary["excerpt"].replace(f"{', '.join(primary['authors'])}. {title}", listing)
    Path(primary["path"]).write_bytes(excerpt.encode())
    primary.update(excerpt=excerpt, digest=fixture_digest(excerpt.encode()))
    report = Path(original["artifacts"][0]["path"])
    before = deepcopy(original), report.read_bytes()

    review = delivery_doi_review(original, resolution, {})
    assert review["reconciled"] is accepted
    assert review["checks"][0]["accepted_dispositions"] == (occurrences if accepted else [occurrences[1 - index]])
    if accepted:
        validate_scholarly_doi_resolution(resolution, original, {})
    else:
        with pytest.raises(ValueError, match="authors"):
            validate_scholarly_doi_resolution(resolution, original, {})
    assert (original, report.read_bytes()) == before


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
    rows[0]["raw_dates"] = {"published-print": {"date-parts": [[2005]]}, "issued": {"date-parts": [[2018]]}}
    rows[0]["message"] = "resolver publication date fields disagree; inspect primary publication records"
    occurrence = resolution["checks"][0]["occurrences"][0]
    occurrence["resolver_field"] = "issued"
    original["artifacts"] = [_save_report(path, rows)]
    validate_scholarly_doi_resolution(resolution, original, {})
    occurrence["resolver_field"] = "published-print"
    occurrence["resolver_value"] = "2005"
    with pytest.raises(ValueError, match="exact local/resolver disagreement"):
        validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize("inconclusive", [False, True])
def test_scholarly_resolution_final_proof_rechecks_primary_bytes(tmp_path: Path, *, inconclusive: bool) -> None:
    """Change the primary evidence after recording a DOI resolution and check that finalization detects the mismatch."""
    original, _verified, resolution, capture = _scholarly_fixture(tmp_path)
    if inconclusive:
        original["failure_kind"] = "inconclusive"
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
    _bind_plan(record, rows[0]["source"], report)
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


@pytest.mark.parametrize("scenario", ["ordinary", "unrelated"])
def test_routine_reconciliation_is_local_to_the_failed_doi_validator(tmp_path: Path, scenario: str) -> None:
    reports = tmp_path / "reports"
    reports.mkdir()
    original, _, resolution, _ = _scholarly_fixture(reports)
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
    diagnostic = {
        "partial": "No disposition submitted.",
        "wrong-author": "Primary evidence did not verify the submitted disposition.",
        "tampered-primary": "Primary record digest mismatch.",
    }[defect]
    assert check["unresolved_occurrences"] == [
        {"doi": second["doi"], "line": second["line"], "status": "MISMATCH", "mismatched_fields": ["year"], "diagnostic": diagnostic}
    ]


@pytest.mark.parametrize(
    "defect",
    [
        "none",
        "initial",
        "omitted",
        "wrong-author",
        "other-dispute",
        "shared-span",
        "distinct-spans",
        "structured",
        "given",
        "extra-printed",
        "suffix-printed",
        "initial-printed",
    ],
)
def test_author_listing_binds_each_display_name_to_the_captured_byline(tmp_path: Path, defect: str) -> None:
    doi = "10.1234/display"
    names = ["Osvaldo A Martin", "Oriol Abril-Pla", "Jordan Deklerk"]
    citation = 'Martin, O. A., Oriol Abril-Pla, and Jordan Deklerk. "Example Book." (2020).'
    if defect == "initial":
        citation = citation.replace("O. A.", "D. A.")
    if defect == "omitted":
        citation = citation.replace("Oriol Abril-Pla, ", "")
    if defect in {"shared-span", "distinct-spans"}:
        names = ["Ana Maria Cruz", "Maria Cruz"]
        citation = 'Cruz, A. M., and Maria Cruz. "Example Book." (2020).'
    key = "family" if defect == "structured" else "literal"
    authors = [{key: name} for name in names]
    if defect == "given":
        authors[0]["given"] = "Peter"
    row = _resolved(citation, {"title": "Example Book", "author": authors, "issued": {"date-parts": [[2019 if defect == "other-dispute" else 2020]]}}, doi)
    listed = ["Other Martin", *names[1:]] if defect == "wrong-author" else names
    printed = listed[:1] if defect == "shared-span" else listed
    if defect == "extra-printed":
        printed = [listed[0], "Jane Smith", *listed[1:]]
    if defect in {"suffix-printed", "initial-printed"}:
        printed = [listed[0] + " Jr" if defect == "suffix-printed" else "O. A. Martin", *listed[1:]]
    excerpt = f"{', '.join(printed)}. Example Book. Published 2020. DOI {doi}."
    path = tmp_path / "authors.txt"
    path.write_bytes(excerpt.encode())
    primary = {
        "title": "Example Book",
        "publication_year": "2020",
        "authors": listed,
        "authority": "author",
        "url": "https://example.org/authors",
        "retrieved_on": "2026-01-01",
        "doi": doi,
        "path": str(path),
        "digest": fixture_digest(path.read_bytes()),
        "excerpt": excerpt,
    }
    occurrence = {
        "field": "family-name",
        "disposition": "retain-local-family-name",
        "resolver_value": names[0],
        "primary_record": primary,
        "reviewer": "Reviewer",
        "reason": "Names independently confirmed.",
    }
    if defect in {"shared-span", "extra-printed", "suffix-printed", "initial-printed"}:
        with pytest.raises(ValueError, match="support authors"):
            _verify_primary(row, occurrence)
    elif defect in {"none", "distinct-spans"}:
        _verify_primary(row, occurrence)
    else:
        with pytest.raises(ValueError, match="author disposition"):
            _verify_primary(row, occurrence)


def _mixed_print_and_title_report(tmp_path: Path, *, complete_dates: bool) -> tuple[dict[str, Any], dict[str, Any], Path]:
    """Use the real checker on repeated print and online splits plus one independent title defect."""
    reports = tmp_path / "reports"
    reports.mkdir()
    original, _, resolution, _ = _scholarly_fixture(reports)
    path = Path(original["artifacts"][0]["path"])
    rows = _report_fixture_rows(path)
    dates = resolution["checks"][0]["occurrences"]
    for row, occurrence in zip(rows, dates, strict=True):
        printed = row["local_years"][0]
        online = str(int(printed) + 9)
        row.update(reported_doi=row["doi"], resolved_year=printed, date_provenance={"published-print": printed, "issued": printed, "published-online": online})
        if complete_dates:
            row["date_provenance"]["published"] = printed
        occurrence.update(resolver_field="published-online", resolver_value=online)
    doi = "10.1234/title"
    title = "An example of a corrected title"
    deposited = title.replace("corrected", "corected")
    citation = f'Doe, Jane. "{title}." Journal (2020). DOI: https://doi.org/{doi}'
    content = base64.b64decode(rows[0]["source"]["content_base64"]) + f"\n{citation}\n".encode()
    source = {**rows[0]["source"], "digest": fixture_digest(content), "content_base64": base64.b64encode(content).decode()}
    rows.append({"doi": doi, "reported_doi": doi, "resolved_title": deposited, "resolved_authors": ["Doe"], "resolved_year": "2020"})
    checked = _checker_report(content.decode(), rows, source)
    assert [item["status"] for item in checked] == ["OK" if complete_dates else "MISMATCH"] * 2 + ["INSUFFICIENT_CONTEXT"]
    assert checked[-1]["author_score"] == 1.0
    assert "title variant" in checked[-1]["message"]
    original["artifacts"] = [_save_report(path, checked)]
    excerpt = f"Jane Doe. {title}. Publication year 2020. DOI {doi}."
    publisher = reports / "title.txt"
    publisher.write_bytes(excerpt.encode())
    title_record = {
        **dates[0]["primary_record"],
        "authority": "publisher",
        "url": "https://example.org/article",
        "path": str(publisher),
        "digest": fixture_digest(excerpt.encode()),
        "excerpt": excerpt,
        "doi": doi,
        "title": title,
        "authors": ["Jane Doe"],
        "publication_year": "2020",
    }
    correction = {
        "doi": doi,
        "line": 5,
        "field": "title",
        "disposition": "retain-local-title",
        "resolver_value": deposited,
        "primary_record": title_record,
        "reviewer": "fixture reviewer",
        "reason": "Publisher verifies the spelling.",
    }
    resolution["checks"][0]["occurrences"] = [correction] if complete_dates else [*dates, correction]
    return original, resolution, path


def _print_year_report(
    tmp_path: Path, citation: str, *, complete_dates: bool, given: str | None = None
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], Path]:
    """Capture one publication with an attributed byline and a later online posting."""
    original, _, resolution, capture = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"failed")
    report = Path(original["artifacts"][0]["path"])
    row = _report_fixture_rows(report)[0]
    markdown = f"{citation}. (2005). DOI: https://doi.org/{row['doi']}"
    content = markdown.encode()
    source = {**row["source"], "digest": fixture_digest(content), "content_base64": base64.b64encode(content).decode()}
    dates = {"published-print": "2005", "issued": "2005", "published": "2005", "published-online": "2018"}
    if not complete_dates:
        del dates["published"]
    row.update(reported_doi=row["doi"], resolved_year="2005", date_provenance=dates)
    if given is not None:
        row["author"] = [{"family": "Brezinski", "given": given}]
    rows = _checker_report(markdown, [row], source)
    _save_captured_report(original, capture, rows, content)
    check = resolution["checks"][0]
    check["occurrences"] = check["occurrences"][:1]
    check["occurrences"][0].update(resolver_field="published-online", resolver_value="2018")
    return original, resolution, rows, report


def test_print_year_review_retains_the_resolver_initial(tmp_path: Path) -> None:
    original, resolution, rows, report = _print_year_report(tmp_path, "Brezinski, C. La méthode de Cholesky", complete_dates=False, given="Claude")
    assert rows[0]["mismatched_fields"] == ["year"]
    assert delivery_doi_review(original, resolution, {})["reconciled"]
    validate_scholarly_doi_resolution(resolution, original, {})
    rows[0]["resolved_given_names"] = ["Daniel"]
    original["artifacts"] = [_save_report(report, rows)]
    with pytest.raises(ValueError, match="year-only"):
        validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize(
    ("listing", "name", "accepted"),
    [
        ("metadata", "Claude Brezinski", True),
        ("author-first", "Brezinski, C.", True),
        ("title-first", "Claude Brezinski", True),
        ("metadata", "Daniel Brezinski", False),
        ("author-first", "Brezinski, Daniel", False),
        ("title-first", "Brezinski", False),
        ("metadata", "Brezinski Claude", False),
    ],
)
def test_publisher_byline_checks_the_deposited_given_name(tmp_path: Path, name: str, listing: str, *, accepted: bool) -> None:
    original, resolution, _, _ = _print_year_report(tmp_path, "Brezinski, C. La méthode de Cholesky", complete_dates=False, given="Claude")
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    if listing == "metadata":
        del primary["excerpt"]
        fields = {"title": primary["title"], "author": name, "doi": primary["doi"], "publication_date": "2005", "online_date": "2018"}
        tags = "".join(f'<meta name="citation_{key}" content="{value}">' for key, value in fields.items())
        content = f"<html><head>{tags}</head><body></body></html>".encode()
        primary["kind"] = "publisher-metadata"
    else:
        byline = name.rstrip(".")
        work = f"{primary['title']}. {byline}" if listing == "title-first" else f"{byline}. {primary['title']}"
        primary["excerpt"] = f"{work}. Publication year 2005. DOI {primary['doi']}."
        content = primary["excerpt"].encode()
    Path(primary["path"]).write_bytes(content)
    primary.update(authority="publisher", digest=fixture_digest(content))
    assert delivery_doi_review(original, resolution, {})["reconciled"] is accepted
    if accepted:
        validate_scholarly_doi_resolution(resolution, original, {})
    else:
        with pytest.raises(ValueError, match="authors"):
            validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize(
    ("citation", "dispute", "complete_dates"),
    [
        ("Brezinski. La méthode de Cholesky, Part II", "title", True),
        ('Brezinski. "La méthode de Cholesky, Part II"', "title", False),
        ("Brezinski and Smith. La méthode de Cholesky", "authors", False),
        ("Brezinski. La méthode de Cholesky. Third edition", "edition", True),
    ],
)
def test_date_evidence_cannot_clear_an_identity_dispute(tmp_path: Path, citation: str, dispute: str, *, complete_dates: bool) -> None:
    original, resolution, rows, report = _print_year_report(tmp_path, citation, complete_dates=complete_dates)
    before = report.read_bytes()
    review = delivery_doi_review(original, resolution, {})
    assert not review["reconciled"]
    assert rows[0]["mismatched_fields"] == ["year", dispute]
    assert review["checks"][0]["accepted_dispositions"] == []
    with pytest.raises(ValueError, match="year-only"):
        validate_scholarly_doi_resolution(resolution, original, {})
    assert report.read_bytes() == before
    # Earlier checker reports may have missed the identity conflict. Recheck captured claims.
    rows[0]["mismatched_fields"] = ["year"]
    original["artifacts"] = [_save_report(report, rows)]
    assert not delivery_doi_review(original, resolution, {})["reconciled"]
    with pytest.raises(ValueError, match="year-only"):
        validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize("complete_dates", [True, False])
def test_mixed_print_dates_and_title_require_independent_primary_support(tmp_path: Path, *, complete_dates: bool) -> None:
    original, resolution, path = _mixed_print_and_title_report(tmp_path, complete_dates=complete_dates)
    command = _routine_command(tmp_path, original)
    journal = Path(command[command.index("--journal") + 1])
    before = path.read_bytes(), journal.read_bytes()
    command, submission = _routine_submission(command, tmp_path, resolution)
    if not complete_dates:
        partial = deepcopy(submission)
        dispositions = partial["scholarly_doi_resolution"]["checks"][0]["occurrences"]
        title = dispositions.pop()
        report = _routine_report(command, partial, tmp_path / "partial.json")
        assert report["repository_readiness"] == "blocked"
        check = report["local_validation"][0]["scholarly_doi"]["checks"][0]
        assert check["accepted_dispositions"] == dispositions
        assert [item["doi"] for item in check["unresolved_occurrences"]] == [title["doi"]]
    invalid = deepcopy(submission)
    invalid["scholarly_doi_resolution"]["checks"][0]["occurrences"][-1]["primary_record"]["digest"] = "sha256:" + "0" * 64
    rejected = _routine_report(command, invalid, tmp_path / "invalid.json")
    assert rejected["repository_readiness"] == "blocked"
    report = _routine_report(command, submission, tmp_path / "verified.json")
    assert report["repository_readiness"] == "verification-complete"
    validation = report["local_validation"][0]
    assert validation["status"] == "failed"
    check = validation["scholarly_doi"]["checks"][0]
    assert check["exit_code"] == 1
    assert check["report_digest"] == fixture_digest(before[0])
    assert check["accepted_dispositions"] == resolution["checks"][0]["occurrences"]
    assert (path.read_bytes(), journal.read_bytes()) == before


def _three_disagreements(tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any], Path, list[dict[str, Any]]]:
    """Repeat a DOI on its own line to test that the two occurrences stay distinct."""
    reports = tmp_path / "reports"
    reports.mkdir()
    original, _, resolution, _ = _scholarly_fixture(reports)
    path = Path(original["artifacts"][0]["path"])
    rows = _report_fixture_rows(path)
    content = base64.b64decode(rows[0]["source"]["content_base64"])
    content += b"\n" + content.splitlines()[0] + b"\n"
    rows.append({**deepcopy(rows[0]), "line": 5})
    for row in rows:
        row["source"].update(content_base64=base64.b64encode(content).decode(), digest=fixture_digest(content))
    return original, resolution, path, rows


@pytest.mark.parametrize("partial", [True, False])
def test_independent_diagnostics_for_each_unresolved_occurrence(tmp_path: Path, *, partial: bool) -> None:
    original, resolution, path, rows = _three_disagreements(tmp_path)
    original["artifacts"] = [_save_report(path, rows)]
    command = _routine_command(tmp_path, original)
    initial = tmp_path / "initial.json"
    assert main([*command, "--output", str(initial)]) == 0
    doi = json.loads(initial.read_bytes())["local_validation"][0]["scholarly_doi"]
    occurrences = resolution["checks"][0]["occurrences"]
    first, second = occurrences
    second["primary_record"]["digest"] = "sha256:" + "0" * 64
    if not partial:
        third: dict[str, Any] = {**deepcopy(first), "line": 5}
        third["primary_record"]["excerpt"] = "private excerpt"
        occurrences.append(third)
    submission = {"evidence_id": doi["evidence_id"], "artifact_digest": doi["artifact_digest"], "scholarly_doi_resolution": resolution}
    before = path.read_bytes()
    report = _routine_report([*command, "--scholarly-doi-resolutions", str(tmp_path / "submitted.json")], submission, tmp_path / "blocked.json")
    assert report["repository_readiness"] == "blocked"
    check = report["local_validation"][0]["scholarly_doi"]["checks"][0]
    assert check["accepted_dispositions"] == [first]
    assert [(item["doi"], item["line"], item["diagnostic"]) for item in check["unresolved_occurrences"]] == [
        (second["doi"], 3, "Primary record digest mismatch."),
        (first["doi"], 5, "No disposition submitted." if partial else "Primary evidence did not verify the submitted disposition."),
    ]
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("defect", "diagnostic"),
    [
        ("row", "cover the captured bibliography"),
        ("authors", "complete resolver metadata"),
        ("missing-plan", "missing bound DOI plan"),
        ("kind", "completed source check"),
    ],
)
def test_synthesis_and_delivery_require_the_same_completed_lookup(tmp_path: Path, defect: str, diagnostic: str) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path)
    original.update(failure_kind="environment" if defect == "kind" else "inconclusive", artifact_digest=fixture_digest(b"failed"))
    path = Path(original["artifacts"][0]["path"])
    if defect == "missing-plan":
        original.pop("doi_plans")
    rows = _report_fixture_rows(path)
    if defect == "row":
        rows.pop()
        resolution["checks"][0]["occurrences"].pop()
    if defect == "authors":
        rows[1]["authors_complete"] = False
    original["artifacts"] = [_save_report(path, rows)]
    before = deepcopy(original), path.read_bytes()
    delivery = delivery_doi_review(original, resolution, {})
    assert delivery["reconciled"] is False
    assert diagnostic in delivery["error"]
    with pytest.raises(ValueError, match=diagnostic):
        validate_scholarly_doi_resolution(resolution, original, {})
    assert (original, path.read_bytes()) == before


@pytest.mark.parametrize(
    ("error", "eligible"),
    [
        (URLError(ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")), True),
        (URLError(ConnectionResetError("reset during request")), True),
        (URLError(TimeoutError("socket timeout")), True),
        (URLError("[Errno 111] Connection refused"), True),
        (URLError("bad metadata: Connection refused"), False),
        (URLError("malformed request"), False),
        (HTTPError("https://doi.org/10.1234/example", 404, "Not found", Message(), None), False),
        (ValueError("bad metadata"), False),
    ],
)
def test_wrapped_resolver_errors_keep_transport_classification(error: Exception, *, eligible: bool) -> None:
    def fail(_doi: Doi, _timeout: float) -> dict[str, Any]:
        raise error

    row = validate_entry(DoiEntry(Doi.parse("10.1234/example"), 1, "Example work"), 1, fail)
    assert _transport_failure(row) is eligible


def _transport_fixture(tmp_path: Path, *, only_transport: bool = False) -> tuple[Path, list[str], dict[str, Any]]:
    """Keep a primary dispute and a match alongside two timeouts for one DOI."""
    reports = tmp_path / "reports"
    reports.mkdir()
    original, _, resolution, capture = _scholarly_fixture(reports)
    path = Path(original["artifacts"][0]["path"])
    rows = _report_fixture_rows(path)
    source = rows[0]["source"]
    extra = b"\nAvery. Example work. (2005). DOI: https://doi.org/10.1234/example\n"
    content = base64.b64decode(source["content_base64"]) + extra * 2
    source.update(content_base64=base64.b64encode(content).decode(), digest=fixture_digest(content))
    rows[0]["source"] = source
    if only_transport:
        rows[0] = _observed_row(source, 1, {"title": "La méthode de Cholesky", "author": [{"family": "Brezinski"}], "issued": {"date-parts": [[2005]]}})
        assert rows[0]["status"] == "OK"
    rows[1] = _observed_row(
        source, 3, {"title": "Matrix Computations", "author": [{"family": "Golub"}, {"family": "Van Loan"}], "issued": {"date-parts": [[2013]]}}
    )
    assert rows[1]["status"] == "OK"
    rows.extend(_observed_row(source, line, TimeoutError("read timed out")) for line in (5, 7))
    _save_captured_report(original, capture, rows, content)
    original["failure_kind"] = "inconclusive"
    check = resolution["checks"][0]
    check["occurrences"] = [] if only_transport else check["occurrences"][:1]
    return path, _routine_command(tmp_path, original), resolution


def test_empty_dispositions_require_transport_evidence(tmp_path: Path) -> None:
    _, _, resolution, _ = _scholarly_fixture(tmp_path)
    root = load_schema(SCHEMA_ROOT / "synthesis-payload.schema.json")
    row = root["properties"]["validation_reconciliation"]["items"]
    schema = {"$defs": root["$defs"], **row["properties"]["scholarly_doi_resolution"]}
    check = resolution["checks"][0]
    check["occurrences"] = []
    assert any(item.path.endswith(".transport_recheck") and item.code == "required" for item in schema_diagnostics(resolution, schema))
    check["transport_recheck"] = {"path": "retained.json", "digest": fixture_digest(b"retained")}
    assert not schema_diagnostics(resolution, schema)


def _check_pending_disposition(delivery: list[str], submission: dict[str, Any], tmp_path: Path) -> None:
    """A successful transport observation still leaves the separate year discrepancy to review."""
    incomplete = deepcopy(submission)
    incomplete["scholarly_doi_resolution"]["checks"][0]["occurrences"] = []
    partial = _routine_report(delivery, incomplete, tmp_path / "partial.json")
    assert partial["repository_readiness"] == "blocked"
    pending = partial["local_validation"][0]["scholarly_doi"]["checks"][0]
    assert pending["transport_recheck"]["status"] == "verified"
    assert [item["line"] for item in pending["unresolved_occurrences"]] == [1]


def _remove_transport_record(command: list[str], tmp_path: Path) -> None:
    """Leave valid response bytes and a matching submission, but no coordinator completion."""
    lifecycle = json.loads(Path(command[command.index("--input") + 1]).read_bytes())
    control = Path(lifecycle["plan"]["review_lifecycle"]["run_control"]["identity"]["path"]).parent
    (completion,) = control.glob("doi-transport-*.completed.json")
    completion.unlink()
    output = tmp_path / "without-record.json"
    assert main([*command, "--output", str(output)]) == 0
    pending = json.loads(output.read_bytes())["local_validation"][0]["scholarly_doi"]["checks"][0]
    assert pending["transport_recheck"]["status"] == "unresolved"
    assert [item["line"] for item in pending["unresolved_occurrences"]] == [1, 5, 7]


def _check_transport_proof(command: list[str], submission: dict[str, Any], *, accepted: bool) -> None:
    """Exercise synthesis against the plan-bound run control, independently of routine delivery."""
    lifecycle = json.loads(Path(command[command.index("--input") + 1]).read_bytes())
    dispatches = json.loads(Path(command[command.index("--dispatches") + 1]).read_bytes())["dispatches"]
    validator = next(item for item in dispatches if item["result_contract"] == "compact-validation")
    source = {key: validator[key] for key in ("artifact_path", "metadata_path")}
    bundle = build_synthesis_bundle({**lifecycle, "sources": [source]})
    predecessors = (submission["evidence_id"],)
    payload = _synthesis_payload({"predecessor_evidence_ids": predecessors}, bundle)
    payload["validation_reconciliation"][0]["scholarly_doi_resolution"] = submission["scholarly_doi_resolution"]
    if accepted:
        validate_synthesis(payload, predecessors, bundle)
    else:
        with pytest.raises(ValueError, match="scholarly DOI resolution"):
            validate_synthesis(payload, predecessors, bundle)


def _change_transport_evidence(outcome: str, reference: dict[str, str], command: list[str], tmp_path: Path) -> None:
    evidence = Path(reference["path"])
    if outcome == "unrecorded":
        _remove_transport_record(command, tmp_path)
    elif outcome == "new-digest":
        evidence.write_bytes(evidence.read_bytes() + b" ")
        reference["digest"] = fixture_digest(evidence.read_bytes())
    elif outcome == "missing":
        partial = json.loads(evidence.read_bytes())
        partial["binding"]["occurrences"].pop()
        evidence.write_text(json.dumps(partial))
        reference["digest"] = fixture_digest(evidence.read_bytes())


def _deny_transport_file(monkeypatch: pytest.MonkeyPatch, retry: list[str], saved: Path) -> None:
    """Simulate an unwritable response directory while leaving coordinator storage available."""
    original_open = os.open
    denied = []

    def deny_response(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if flags & os.O_CREAT and isinstance(path, Path) and path.name.startswith("doi-transport-") and path.parent.name == "reports":
            denied.append(path)
            raise PermissionError
        return original_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", deny_response)
        assert main([*retry, "--output", str(saved)]) == 2
    assert len(denied) == 1
    assert not denied[0].exists()


@pytest.mark.parametrize("outcome", ["match", "only-transport", "timeout", "mismatch", "stale", "missing", "unrecorded", "new-digest", "denied"])
def test_transport_recheck_only_retries_failed_occurrences(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    path, command, resolution = _transport_fixture(tmp_path, only_transport=outcome == "only-transport")
    check = resolution["checks"][0]
    initial = tmp_path / "initial.json"
    assert main([*command, "--output", str(initial)]) == 0
    doi = json.loads(initial.read_bytes())["local_validation"][0]["scholarly_doi"]
    action = doi["checks"][0]["transport_recheck"]
    assert action["operation"] == "recheck-doi-transport"
    assert action["occurrences"] == [["10.1234/example", 5], ["10.1234/example", 7]]
    retry = [action["operation"], *command[1:], "--evidence-id", doi["evidence_id"], "--execution-index", "0"]
    calls = []

    def fetch(doi: Doi, timeout: float) -> dict[str, Any]:
        calls.append((doi.identity, timeout))
        if outcome == "timeout":
            msg = "still unavailable"
            raise TimeoutError(msg)
        return {
            "DOI": doi.value,
            "title": "Other work" if outcome == "mismatch" else "Example work",
            "author": [{"family": "Avery"}],
            "issued": {"date-parts": [[2005]]},
        }

    monkeypatch.setattr("review_graph_citations.fetch_csl_json", fetch)
    journal = Path(command[command.index("--journal") + 1])
    before = path.read_bytes(), journal.read_bytes()
    saved = tmp_path / "attempt.json"
    if outcome == "denied":
        _deny_transport_file(monkeypatch, retry, saved)
        assert calls == []
    if outcome == "stale":
        source = _report_fixture_rows(path)[0]["source"]
        Path(source["path"]).write_bytes(base64.b64decode(source["content_base64"]) + b"edit")
        assert main([*retry, "--output", str(saved)]) == 2
        assert calls == []
        return
    assert main([*retry, "--output", str(saved)]) == 0
    assert main([*retry, "--output", str(tmp_path / "again.json")]) == 2
    assert calls == [("10.1234/example", 20.0)]
    check["transport_recheck"] = json.loads(saved.read_bytes())["transport_recheck"]
    evidence = Path(check["transport_recheck"]["path"])
    _change_transport_evidence(outcome, check["transport_recheck"], command, tmp_path)
    submission = {"evidence_id": doi["evidence_id"], "artifact_digest": doi["artifact_digest"], "scholarly_doi_resolution": resolution}
    accepted = outcome in {"match", "only-transport", "denied"}
    _check_transport_proof(command, submission, accepted=accepted)
    delivery = [*command, "--scholarly-doi-resolutions", str(tmp_path / "submission.json")]
    report = _routine_report(delivery, submission, tmp_path / "result.json")
    validation = report["local_validation"][0]
    assert validation["status"] == "failed"
    review = validation["scholarly_doi"]
    assert review["checks"][0]["accepted_dispositions"] == check["occurrences"]
    assert review["reconciled"] is accepted, review
    assert report["repository_readiness"] == ("verification-complete" if accepted else "blocked")
    if outcome == "match":
        _check_pending_disposition(delivery, submission, tmp_path)
        evidence.write_bytes(evidence.read_bytes() + b" ")
        assert _routine_report(delivery, submission, tmp_path / "changed.json")["repository_readiness"] == "blocked"
    assert before == (path.read_bytes(), journal.read_bytes())
    assert calls == [("10.1234/example", 20.0)]


@pytest.mark.parametrize("scenario", ["complete", "transport", "missing", "ambiguous", "mixed"])
def test_completed_lookup_requires_verified_rows_before_correcting_inconclusive_classification(tmp_path: Path, scenario: str) -> None:
    original, resolution, path, rows = _three_disagreements(tmp_path)
    original["failure_kind"] = "inconclusive"
    occurrences = resolution["checks"][0]["occurrences"]
    occurrences.append({**deepcopy(occurrences[0]), "line": 5})
    source = rows[0]["source"]
    if scenario == "transport":
        rows[1] = _observed_row(source, 3, TimeoutError("resolver unavailable"))
        assert rows[1]["status"] == "FAIL"
    elif scenario == "missing":
        rows[1] = _observed_row(source, 3, {"title": "Matrix Computations", "issued": {"date-parts": [[2012]]}})
        assert rows[1]["resolved_authors"] == []
    elif scenario == "ambiguous":
        rows[1] = _observed_row(
            source, 3, {"title": "Matrix Computations", "author": [{"family": "Golub"}, {"family": "Van Loan"}], "issued": {"date-parts": [[2012, 19]]}}
        )
        assert rows[1]["resolved_year"] == "2012"
    elif scenario == "mixed":
        # Retain three independent observations. A repeated DOI would reuse the same resolver response.
        content = base64.b64decode(source["content_base64"]).splitlines(keepends=True)
        content[-1] = b"A and B. Example paper. (2005). DOI: https://doi.org/10.1234/mixed\n"
        updated = b"".join(content)
        source.update(content_base64=base64.b64encode(updated).decode(), digest=fixture_digest(updated))
        occurrences[2]["doi"] = "10.1234/mixed"
        rows[1] = _observed_row(
            source, 3, {"title": "Matrix Computations Revised", "author": [{"family": "Golub"}, {"family": "Van Loan"}], "issued": {"date-parts": [[2013]]}}
        )
        rows[2] = _observed_row(source, 5, {"title": "Example paper", "author": [{"family": name} for name in "ABC"], "issued": {"date-parts": [[2005]]}})
        assert rows[1]["status"] == "INSUFFICIENT_CONTEXT"
        assert rows[1]["author_score"] is None
        assert rows[2]["mismatched_fields"] == ["authors"]
        assert rows[2]["author_score"] == 2 / 3
    original["artifacts"] = [_save_report(path, rows)]
    command = _routine_command(tmp_path, original)
    journal = Path(command[command.index("--journal") + 1])
    before = path.read_bytes(), journal.read_bytes()
    command, submission = _routine_submission(command, tmp_path, resolution)
    report = _routine_report(command, submission, tmp_path / "delivery.json")
    result = report["local_validation"][0]
    assert result["status"] == "failed"
    doi = result["scholarly_doi"]
    assert doi["checks"][0]["exit_code"] == 1
    assert doi["checks"][0]["report_digest"] == fixture_digest(before[0])
    assert doi.get("verified_failure_kind") == ("source" if scenario in {"complete", "mixed"} else None)
    assert doi["reconciled"] is (scenario == "complete")
    assert report["repository_readiness"] == ("verification-complete" if scenario == "complete" else "blocked")
    assert (path.read_bytes(), journal.read_bytes()) == before


def _publisher_body(defect: str, primary: dict[str, Any]) -> str:
    body = "<h1>Matrix Computations</h1><p>2013</p>"
    if defect in {"navigation", "foreign-navigation", "navigation-date"}:
        destination = "10.1234/other" if defect == "foreign-navigation" else primary["doi"]
        label = "Read full text. Published 2009" if defect == "navigation-date" else "Read full text"
        body += f'<p><a href="https://doi.org/{destination}">{label}</a></p>'
    if defect == "separate-articles":
        body = "<article>Matrix Computations</article><article>2013</article>"
    if defect.startswith("body-"):
        date_claim = "Print publication date: 2007" if defect == "body-print" else "Published online 2011"
        body = f"<article>Golub, Van Loan. Matrix Computations. {date_claim}. DOI {primary['doi']}.</article>"
    return body


class _TagDefect(StrEnum):
    """Structural changes to the publisher's citation tags."""

    REVERSED = "reversed"
    TEMPLATE = "template"
    NOSCRIPT = "noscript"
    MISSING_AUTHOR = "missing-author"
    DUPLICATE = "duplicate"
    MIXED = "mixed"


def _publisher_document(defect: str, primary: dict[str, Any]) -> bytes:
    fields = [
        ("title", "Matrix Computations"),
        ("author", "Gene H. Golub"),
        ("author", "Van Loan, Charles F."),
        ("doi", primary["doi"]),
        ("publication_date", "2013/10"),
        ("online_date", "2012/06"),
    ]
    tags = [f'<meta name="citation_{name}" content="{value}">' for name, value in fields]
    replacements = {
        "different-author": (1, "Golub", "Other"),
        "given-only": (1, "Gene H. Golub", "Smith, Golub"),
        "combined": (1, "Gene H. Golub", "George Smith and Gene Golub"),
        "partial-doi": (3, primary["doi"], primary["doi"] + ".2"),
        "title": (0, "Matrix", "Vector"),
        "dates": (4, "2013", "2012"),
        "unexplained-online": (5, "2012", "2019"),
        "year-range": (4, "2013/10", "2013-2014"),
    }
    if defect in replacements:
        index, old, new = replacements[defect]
        tags[index] = tags[index].replace(old, new)
    elif isinstance(defect, _TagDefect):
        match defect:
            case _TagDefect.REVERSED:
                tags[1], tags[2] = tags[2], tags[1]
                primary["authors"].reverse()
            case _TagDefect.TEMPLATE | _TagDefect.NOSCRIPT:
                tags[1] = f"<{defect}>{tags[1]}</{defect}>"
            case _TagDefect.MISSING_AUTHOR:
                tags.pop(1)
            case _TagDefect.DUPLICATE:
                tags.append(tags[3].replace(primary["doi"], "10.1234/other"))
            case _TagDefect.MIXED:
                tags.insert(0, "</head><body><article>")
                tags.insert(3, "</article><article>")
    boundaries = {"outside": "</head><body>", "duplicate-head": "</head><head>", "overlap": "<body>", "extra-end": "</head>"}
    tags.insert(4, boundaries.get(defect, ""))
    body = _publisher_body(defect, primary)
    return ("<html><head>" + "".join(tags) + "</head><body>" + body + "</body></html>").encode()


def test_publisher_metadata_is_one_complete_digest_bound_record(
    tmp_path: Path, routine_review: tuple[list[str], dict[str, Any]], subtests: pytest.Subtests
) -> None:
    """Reuse the unchanged journal while keeping every publisher source and submission independent."""
    base_command, original = routine_review
    defects = [
        "none",
        "navigation",
        "foreign-navigation",
        "navigation-date",
        "unexplained-online",
        *_TagDefect,
        "digest",
        "different-author",
        "given-only",
        "combined",
        "partial-doi",
        "title",
        "dates",
        "year-range",
        "body-print",
        "body-online",
        "outside",
        "duplicate-head",
        "overlap",
        "extra-end",
        "separate-articles",
    ]
    for defect in defects:
        with subtests.test(defect=defect):
            directory = tmp_path / defect
            directory.mkdir()
            submission = deepcopy(original)
            primary = submission["scholarly_doi_resolution"]["checks"][0]["occurrences"][1]["primary_record"]
            del primary["excerpt"]
            primary.update(kind="publisher-metadata", path=str(directory / "primary.html"))
            content = _publisher_document(defect, primary)
            Path(primary["path"]).write_bytes(content)
            if defect != "digest":
                primary["digest"] = fixture_digest(content)
            command = [*base_command[:-1], str(directory / "resolutions.json")]
            report = _routine_report(command, submission, directory / "delivery.json")
            assert report["repository_readiness"] == ("verification-complete" if defect in {"none", "navigation"} else "blocked")


@pytest.mark.parametrize("suffix", ["⟩", "⟩-other", "-other⟩", "⟩⟩", ";⟩", ".⟩", ",⟩", ")⟩"])
def test_mathematical_doi_pair_in_delivery_requires_complete_identity(tmp_path: Path, suffix: str) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path, first_doi="10.1234/a(2).b")
    original["artifact_digest"] = fixture_digest(b"failed")
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    excerpt = primary["excerpt"].replace(primary["doi"], f"⟨{primary['doi']}{suffix}")
    Path(primary["path"]).write_bytes(excerpt.encode())
    primary.update(excerpt=excerpt, digest=fixture_digest(excerpt.encode()))
    assert delivery_doi_review(original, resolution, {})["reconciled"] is (suffix == "⟩")


@pytest.mark.parametrize(
    ("issue", "accepted"),
    [
        ("Volume 58, 2005 - Issue 301", True),
        ("Brezinski. Volume 58, 2005 - Issue 301", True),
        ("Volume 58, 2005 - Issue 301. Published in print 2006", False),
        ("Volume 58, 2004 - Issue 301", False),
        ("Related article in Volume 58, 2005 - Issue 301", False),
        ("Volume 58, 2005 - Issue 301/302", False),
        ("Elsewhere 2005", False),
    ],
)
def test_numbered_issue_year_requires_a_single_print_date(tmp_path: Path, issue: str, *, accepted: bool) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path, first_doi="10.1234/2005")
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    excerpt = primary["excerpt"].replace("Publication year 2005", issue + ". Published online 2018")
    if issue.startswith("Brezinski."):
        excerpt = excerpt.removeprefix("Brezinski. ")
    content = f"<article>{excerpt}</article><article>Unrelated Volume 1, 2005 - Issue 2</article>".encode()
    Path(primary["path"]).write_bytes(content)
    primary.update(excerpt=excerpt, digest=fixture_digest(content), authority="publisher")
    original["artifact_digest"] = fixture_digest(b"failed")
    assert delivery_doi_review(original, resolution, {})["reconciled"] is accepted


@pytest.mark.parametrize(
    ("listing", "accepted"),
    [
        ("Comment on {title}. {issue}", False),
        ("Erratum to {title}. {issue}", False),
        ("A review of {title}. {issue}", False),
        ("{issue}. {title}, Part II", False),
        ("{issue}. {title}: a sequel", False),
        ("{issue}. {title}", True),
    ],
)
def test_numbered_issue_requires_the_whole_primary_title(tmp_path: Path, listing: str, *, accepted: bool) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"failed")
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    work = listing.format(title=primary["title"], issue="Volume 58, 2005 - Issue 301")
    excerpt = primary["excerpt"].replace(f"{primary['title']}. Publication year 2005", work)
    Path(primary["path"]).write_bytes(excerpt.encode())
    primary.update(excerpt=excerpt, digest=fixture_digest(excerpt.encode()), authority="publisher")
    assert delivery_doi_review(original, resolution, {})["reconciled"] is accepted
    if accepted:
        validate_scholarly_doi_resolution(resolution, original, {})
    else:
        with pytest.raises(ValueError, match="publication year"):
            validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize("suffix", [": a sequel", " and its applications", ", Part II", " (Part II)"])
def test_print_year_cannot_use_a_longer_primary_title(tmp_path: Path, suffix: str) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path)
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    excerpt = primary["excerpt"].replace(primary["title"], primary["title"] + suffix)
    Path(primary["path"]).write_bytes(excerpt.encode())
    primary.update(excerpt=excerpt, digest=fixture_digest(excerpt.encode()))
    with pytest.raises(ValueError, match="title"):
        validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize("conflict", ["published-print", "published", "issued", "range"])
def test_online_disposition_leaves_competing_print_claims_blocked(tmp_path: Path, conflict: str) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"failed")
    path = Path(original["artifacts"][0]["path"])
    rows = _report_fixture_rows(path)
    dates = {"published-print": "2005", "published": "2005", "issued": "2005", "published-online": "2018"}
    if conflict != "range":
        dates[conflict] = "2007"
    rows[0]["raw_dates"] = {key: {"date-parts": [[int(year)]]} for key, year in dates.items()}
    rows[0]["message"] = "resolver publication date fields disagree; inspect primary publication records"
    if conflict == "range":
        rows[0]["raw_dates"]["published-print"]["date-parts"].append([2007])
        rows[0]["message"] = "resolver publication date is ambiguous; inspect primary publication records"
    elif conflict == "published-print":
        rows[0]["message"] = "reconcile the cited publication years with the resolver and primary publication records; " + rows[0]["message"]
    rows[0].update(resolved_year=dates["published-print"], date_provenance=dates)
    original["artifacts"] = [_save_report(path, rows)]
    resolution["checks"][0]["occurrences"][0].update(resolver_field="published-online", resolver_value="2018")
    before = path.read_bytes()
    assert not delivery_doi_review(original, resolution, {})["reconciled"]
    with pytest.raises(ValueError, match="publication"):
        validate_scholarly_doi_resolution(resolution, original, {})
    assert path.read_bytes() == before


@pytest.mark.parametrize("field", [None, "issued", "resolved_year", "published-online"])
def test_print_requirement_is_independent_of_selected_resolver_field(tmp_path: Path, field: str | None) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"failed")
    path = Path(original["artifacts"][0]["path"])
    rows = _report_fixture_rows(path)
    rows[0]["date_provenance"] = {"issued": "2018", "published-online": "2018"}
    rows[0]["raw_dates"]["published-online"] = {"date-parts": [[2018]]}
    original["artifacts"] = [_save_report(path, rows)]
    occurrence = resolution["checks"][0]["occurrences"][0]
    if field is not None:
        occurrence["resolver_field"] = field
    primary = occurrence["primary_record"]
    excerpt = primary["excerpt"].replace("Publication year 2005", "Volume 58, 1999 - Issue 301. Published online 2005")
    Path(primary["path"]).write_bytes(excerpt.encode())
    primary.update(excerpt=excerpt, digest=fixture_digest(excerpt.encode()), authority="publisher")
    assert not delivery_doi_review(original, resolution, {})["reconciled"]
    with pytest.raises(ValueError, match="publication year"):
        validate_scholarly_doi_resolution(resolution, original, {})


def test_online_dispute_requires_the_cited_print_date(tmp_path: Path) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"failed")
    path = Path(original["artifacts"][0]["path"])
    rows = _report_fixture_rows(path)
    rows[0].update(resolved_year="2005", date_provenance={"published-print": "2005", "published-online": "2018"})
    rows[0]["raw_dates"] = {"published-print": {"date-parts": [[2005]]}, "published-online": {"date-parts": [[2018]]}}
    rows[0]["message"] = "resolver publication date fields disagree; inspect primary publication records"
    original["artifacts"] = [_save_report(path, rows)]
    occurrence = resolution["checks"][0]["occurrences"][0]
    occurrence.update(resolver_field="published-online", resolver_value="2018")
    primary = occurrence["primary_record"]
    excerpt = primary["excerpt"].replace("Publication year 2005", "Volume 58, 1999 - Issue 301. Published online 2005")
    Path(primary["path"]).write_bytes(excerpt.encode())
    primary.update(excerpt=excerpt, digest=fixture_digest(excerpt.encode()), authority="publisher")
    review = delivery_doi_review(original, resolution, {})
    assert not review["reconciled"]
    assert "publication year" in review["error"]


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
    # Fabricated results now fail before compilation. Also exercise delivery with genuine incomplete observations.
    original["artifact_digest"] = fixture_digest(b"failed")
    invalid = delivery_doi_review(original, resolution, {})
    assert not invalid["reconciled"]
    assert invalid["error"] == "The retained DOI evidence could not be verified."
    with pytest.raises(ValueError, match="invalid DOI result"):
        validate_scholarly_doi_resolution(resolution, original, {})
    metadata = {"title": "La méthode de Cholesky", "issued": {"date-parts": [[2018]]}, "author": [{"family": "Other"}]}
    if field == "resolved_title":
        metadata["title"] = None
    elif field == "resolved_authors":
        metadata["author"] = [None]
    rows[0] = _observed_row(rows[0]["source"], 1, metadata)
    assert rows[0]["status"] != "OK"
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
    source = {"path": str(markdown), "digest": fixture_digest(content), "content_base64": base64.b64encode(content).decode()}
    metadata: dict[str, Any] = {"title": title}
    if not corporate:
        metadata.update(
            author=[{"family": "Richard Shewchuk"}], issued={"date-parts": [[int(year)]]}, **{"container-title": "Discrete &amp; Computational Geometry"}
        )
    row = _observed_row(source, 2, metadata)
    assert row["local_years"] == years
    assert row["status"] == ("INSUFFICIENT_CONTEXT" if corporate else "MISMATCH")
    assert row["mismatched_fields"] == ([] if corporate else ["authors"])
    _save_captured_report(original, capture, [row], content)
    for failure_kind in ("source", "inconclusive"):
        original["failure_kind"] = failure_kind
        original.update(_accept_report(original, capture))
        assert original["doi_lookup_complete"] is not corporate
        assert original["failure_kind"] == ("inconclusive" if corporate else failure_kind)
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
    assert report["local_validation"][0]["status"] == "failed"
    check = report["local_validation"][0]["scholarly_doi"]["checks"][0]
    assert check["exit_code"] == 1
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


@pytest.mark.parametrize("extra", ["repeat", "transport", "missing-year", "missing-authors"])
def test_author_disposition_cannot_cover_another_occurrence(
    tmp_path: Path, author_citation: tuple[dict[str, Any], dict[str, Any], dict[str, Any]], extra: str
) -> None:
    original, resolution, row = author_citation
    original["artifact_digest"] = fixture_digest(b"failed")
    source = row["source"]
    content = base64.b64decode(source["content_base64"])
    second = content if extra == "repeat" else b'10. Lee, A. "A different work." (2000).\n    [DOI](https://doi.org/10.1234/other)\n'
    line = content.count(b"\n") + 3
    content += b"\n" + second
    source.update(content_base64=base64.b64encode(content).decode(), digest=fixture_digest(content))
    if extra == "repeat":
        other = {**row, "line": line}
    else:
        observation: dict[str, Any] = {"title": "A different work"}
        if extra == "missing-year":
            observation["author"] = [{"family": "Lee"}]
        if extra == "missing-authors":
            observation["issued"] = {"date-parts": [[2000]]}
        other = _observed_row(source, line, TimeoutError("resolver unavailable") if extra == "transport" else observation)
    capture = _source_capture(tmp_path / "reports")
    _save_captured_report(original, capture, [row, other], content)
    original.update(_accept_report(original, capture))
    assert not delivery_doi_review(original, resolution, {})["reconciled"]
    with pytest.raises(ValueError, match="DOI reconciliation"):
        validate_scholarly_doi_resolution(resolution, original, {})
    if extra == "repeat":
        occurrences = resolution["checks"][0]["occurrences"]
        occurrences.append({**occurrences[0], "line": line})
        validate_scholarly_doi_resolution(resolution, original, {})
        assert delivery_doi_review(original, resolution, {})["reconciled"]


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
    if not corporate:
        _verify_family_split_evidence(original, resolution, row)
    for change in ({"authors": ["Other"]}, {"doi": doi + "2"}, {"authority": "journal-archive"}):
        invalid = deepcopy(resolution)
        invalid["checks"][0]["occurrences"][0]["primary_record"].update(change)
        with pytest.raises(ValueError, match="DOI reconciliation"):
            validate_scholarly_doi_resolution(invalid, original, {})
    if corporate:
        excerpt = _check_standard_evidence(original, resolution)
    wrong_title = content.decode().replace(title, title + ": Implementation Guide", 1)
    (entry,) = extract_entries(content.decode())
    result = verify_report_result(entry, row, None)
    with pytest.raises(ValueError, match="same local title"):
        _verify_primary(replace(result, entry=replace(entry, claims=wrong_title)), occurrence)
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
    assert _issuer_anchor(f"IEEE Std {local}.", {"publication_year": "2020"}, f"IEEE 123-2020. Published 2020. {doi}", {doi}, doi) is expected


@pytest.mark.parametrize(
    ("date_text", "supported"),
    [
        ("Published 2021", False),
        ("Published online: 12 March 2020", True),
        ("Publication Date: March 12, 2020", True),
        ("Publication year 2020\u20132022", False),
        ("Publication date 2020/2021", False),
        ("Publication date 2020-03-04", True),
        ("Published online 2020. Published online 2021.", False),
        ("Published online 2020. Published in print 2021.", True),
        ("Journal of Surveys, 2020.", True),
        ("Journal of Surveys 18(3):305-363, October 2020.", True),
        ("Journal of Surveys, pp. 2020-2021.", False),
        ("Journal of Surveys, pp. 42, 2020.", False),
        ("Journal of Surveys, submitted 2020. Published 2021.", False),
        ("Tome 11 (2020).", True),
        ("Volume 11 • Issue 3 • July 2020", True),
        ("Journal of Surveys, 2020. Volume 11 • Issue 3 • July 2021", False),
        ("Journal of Surveys, 2019. Volume 11 • Issue 3 • July 2019. Published online 2020.", True),
        ("Journal of Surveys, 2020 - 2021.", False),
        ("Journal of Surveys 11, 3, Article 7 (July 2021). Volume 11 • Issue 3 • July 2020", False),
        ("Journal of Surveys 11, 3, Article 7 (July 2020). Volume 11 • Issue 3 • July 2020", True),
        ("Volume 11 • Issue 3 • July 2020. Volume 12 • Issue 1 • May 2021.", False),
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
    row = _resolved('Wrong. "Title." (2020).', {"title": "Title", "author": [{"family": "Lee"}], "issued": {"date-parts": [[2020]]}})
    assert row.mismatched_fields == ("authors",)
    key = (row.doi, row.line)
    with pytest.raises(ValueError, match="changed scholarly"):
        _compare_reports({key: row}, {key: replace(row, mismatched_fields=("title", "authors"))}, scholarly={key})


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
        ("https://publisher.example/article/a%2Fb?edition=%2f", True),
        ("https://alice:reader@publisher.example/article/%7Bdraft%7D?next=/a?b#part:2", True),
        ("https://publisher.example/article/{draft}", False),
        ("https://publisher.example/article#part#two", False),
        ("https://bad|name@publisher.example/article", False),
        ("https://publisher.example/étude", False),
        ("https://publisher.example/article/%ZZ", False),
        ("https://publisher.example/article#%", False),
        ("https://[2001:db8::1]:443/article", True),
        ("https://[:::]/article", False),
        ("https://publisher.example/article\x00", False),
        ("https:///article", False),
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
    metadata = {"title": "A study", "author": [{"family": deposited}], "issued": {"date-parts": [[2020]]}}
    text = f'{author}. "A study." Journal, 2020.'
    row = _resolved(text, metadata)
    _verify_primary_author(row, occurrence)
    _verify_primary_author(_resolved(text, {**metadata, "author": [{"family": deposited, "given": "Alice"}]}), occurrence)
    for authors in ([{"family": deposited, "given": "Bobby"}], [{"family": deposited}, {}]):
        with pytest.raises(ValueError, match="resolver defect"):
            _verify_primary_author(_resolved(text, {**metadata, "author": authors}), occurrence)
    citation = f'{author}. "A study." *J. Studies* 18 (2020), 1-5. Updated, 2019.'
    for journal in ("Journal of Studies", "J. Studies"):
        listed = replace(row, entry=replace(row.entry, entry=citation), metadata=replace(row.metadata, container=journal), local_years=("2019", "2020"))
        _verify_primary_author(listed, occurrence)
    with pytest.raises(ValueError, match="same local title and publication year"):
        _verify_primary_author(
            _resolved(citation.replace("(2020)", "(2019)").replace("Updated, 2019", "Updated, 2020"), {**metadata, "container-title": "Journal of Studies"}),
            occurrence,
        )
    with pytest.raises(ValueError, match="captured citation"):
        _verify_primary_author(_resolved(text.replace("Example", "Other", 1), metadata), occurrence)


@pytest.mark.parametrize(
    "variant",
    [
        "part",
        "edition",
        "sequel",
        "issue-first",
        "issue-last",
        "issue-range",
        "print-label",
        "truncated",
        "inline",
        "template",
        "script",
        "noscript",
        "css-hidden",
    ],
)
def test_review_requires_one_complete_visible_publication(tmp_path: Path, variant: str) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"failed")
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    excerpt = primary["excerpt"]
    if variant in {"part", "edition", "sequel"}:
        suffix = {"part": ". Part II", "edition": ". Second edition", "sequel": "; a sequel"}[variant]
        excerpt = excerpt.replace(primary["title"], primary["title"] + suffix)
    if variant in {"issue-range", "print-label"}:
        excerpt += " Volume 58, 2006\u20132007 - Issue 301." if variant == "issue-range" else " Print year: 2007."
    if variant in {"issue-first", "issue-last"}:
        labels = ["Volume 58, 2006 - Issue 301", "Published in print 2005"]
        if variant == "issue-last":
            labels.reverse()
        excerpt = excerpt.replace("Publication year 2005", ". ".join(labels))
    tag = variant if variant in {"template", "script", "noscript"} else "article"
    rest = " Published in print 2017." if variant == "truncated" else ""
    if variant == "inline":
        excerpt, rest = excerpt.rstrip("."), "<span>-SUPPLEMENT</span>."
    content = f"<{tag}>{excerpt}{rest}</{tag}>".encode()
    if variant == "css-hidden":
        content = f'<p style="display: none">{excerpt}</p>'.encode()
    path = Path(primary["path"])
    path.write_bytes(content)
    primary.update(excerpt=excerpt, digest=fixture_digest(content), authority="publisher")
    before = deepcopy(original)
    assert delivery_doi_review(original, resolution, {})["reconciled"] is False
    with pytest.raises(ValueError, match="primary"):
        validate_scholarly_doi_resolution(resolution, original, {})
    assert original == before
    assert path.read_bytes() == content


def test_primary_doi_split_by_inline_markup_is_one_name(tmp_path: Path) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"failed")
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    content = ("<article>" + primary["excerpt"].replace(primary["doi"], primary["doi"][:-2] + "<em>" + primary["doi"][-2:] + "</em>") + "</article>").encode()
    Path(primary["path"]).write_bytes(content)
    primary.update(digest=fixture_digest(content), authority="publisher")
    assert delivery_doi_review(original, resolution, {})["reconciled"] is True
    validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize("value", ["!", "YQ=="])
def test_delivery_does_not_echo_untrusted_capture_keys(tmp_path: Path, value: str) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"failed")
    path = Path(resolution["checks"][0]["original_report"])
    report = json.loads(path.read_bytes())
    report["captures"]["sensitive-capture-name"] = value
    original["artifacts"] = [_save_report(path, report)]
    delivery = delivery_doi_review(original, resolution, {})
    assert delivery["reconciled"] is False
    assert "sensitive-capture-name" not in json.dumps(delivery)


@pytest.mark.parametrize("blocked", ["primary", "report"])
def test_delivery_read_errors_do_not_expose_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked: str) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"failed")
    check = resolution["checks"][0]
    target = Path(check["occurrences"][0]["primary_record"]["path"] if blocked == "primary" else check["original_report"])
    read = Path.read_bytes

    def guarded(path: Path) -> bytes:
        if path == target:
            raise PermissionError(13, "Permission denied", str(path))
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", guarded)
    delivery = delivery_doi_review(original, resolution, {})
    assert delivery["reconciled"] is False
    assert delivery["error"] == "The retained DOI evidence could not be read."
    result = delivery["checks"][0]
    # The report path is part of the original execution identity. No diagnostic may repeat it.
    assert result["original_report"] == check["original_report"]
    assert json.dumps(delivery).count(json.dumps(str(target))[1:-1]) == int(blocked == "report")
    if blocked == "primary":
        assert result["accepted_dispositions"] == [check["occurrences"][1]]
        assert result["unresolved_occurrences"][0]["diagnostic"] == "The retained primary record could not be read."
    else:
        assert result["error"] == delivery["error"]


@pytest.mark.parametrize(
    "claim",
    [
        "Volume 58, 2006 - Issue 301-302",
        "Volume 58, 2006 - Issue 301/302",
        "Year of print publication: 2006",
        "Publication year 2005\u201306",
        "linked",
        "same",
    ],
)
def test_whole_primary_listing_must_agree(tmp_path: Path, claim: str) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"failed")
    primary = resolution["checks"][0]["occurrences"][0]["primary_record"]
    excerpt = primary["excerpt"]
    if claim in {"linked", "same"}:
        doi = primary["doi"]
        destination = doi if claim == "same" else doi + "-SUPPLEMENT"
        listing = excerpt.replace(doi, f'<a href="https://doi.org/{destination}">{doi}</a>')
    else:
        listing = f"{excerpt} {claim}."
    content = f"<article>{listing}</article>".encode()
    path = Path(primary["path"])
    path.write_bytes(content)
    primary.update(digest=fixture_digest(content), authority="publisher")
    assert delivery_doi_review(original, resolution, {})["reconciled"] is (claim == "same")
    if claim == "same":
        validate_scholarly_doi_resolution(resolution, original, {})
    else:
        with pytest.raises(ValueError, match="primary"):
            validate_scholarly_doi_resolution(resolution, original, {})
    assert path.read_bytes() == content


def _verify_family_split_evidence(original: dict[str, Any], resolution: dict[str, Any], row: dict[str, Any]) -> None:
    """Check the same personal name at both delivery and final certification."""
    record = deepcopy(original)
    record["artifact_digest"] = fixture_digest(b"failed")
    path = Path(record["artifacts"][0]["path"]).with_name("given-name.json")
    _bind_plan(record, row["source"], path)
    record["executions"][0]["artifact_paths"] = [str(path)]
    check = deepcopy(resolution)
    check["checks"][0]["original_report"] = str(path)
    for given in ("Jonathan", "Bobby"):
        record["artifacts"] = [_save_report(path, [{**row, "resolved_given_names": [given]}])]
        before = path.read_bytes()
        assert delivery_doi_review(record, check, {})["reconciled"] is (given == "Jonathan")
        if given == "Jonathan":
            validate_scholarly_doi_resolution(check, record, {})
        else:
            with pytest.raises(ValueError, match="resolver defect"):
                validate_scholarly_doi_resolution(check, record, {})
        assert path.read_bytes() == before


@pytest.mark.parametrize(("defect", "kind"), [("preferred", "source"), ("edition", "inconclusive"), ("raw", "inconclusive"), ("outcome", "source")])
def test_failed_observations_must_reproduce_before_any_disposition(tmp_path: Path, defect: str, kind: str) -> None:
    original, _, resolution, capture = _scholarly_fixture(tmp_path)
    original.update(failure_kind=kind, artifact_digest=fixture_digest(b"failed"))
    report = Path(original["artifacts"][0]["path"])
    rows = _report_fixture_rows(report)
    if defect == "preferred":
        rows[0].update(raw_dates={"issued": {"date-parts": [[2005]]}}, date_provenance={"issued": "2005"})
    elif defect == "edition":
        rows[0]["has_edition"] = True
    elif defect == "raw":
        rows[0]["raw_dates"] = {}
    else:
        rows[0]["mismatched_fields"] = ["authors"]
    artifact = _save_report(report, rows)
    original["artifacts"] = [artifact]
    plan = DoiPlan.from_document(next(iter(original["doi_plans"].values())))
    before = report.read_bytes(), deepcopy(original)
    with pytest.raises(ValueError, match="invalid DOI result"):
        accepted_doi_inputs(original, source_snapshot(capture), plan, artifact["artifact_digest"])
    assert not delivery_doi_review(original, resolution, {})["reconciled"]
    with pytest.raises(ValueError, match="invalid DOI result"):
        validate_scholarly_doi_resolution(resolution, original, {})
    assert (report.read_bytes(), original) == before


@pytest.mark.parametrize(
    ("statement", "supported"),
    [
        ("Volume 58, 2005 - Issue 301. Published online 2018", True),
        ("Volume 58, 2005 - Issue 301. Published online 2011", False),
        ("Volume 58, 2005 - Issue 301. Published online 2018. Original publication: 2006.", False),
        ("Volume 58, 2005 - Issue 301. Published online 2018. Original publication: 2018.", False),
        ("Published 2005", True),
        ("Publication date 2005-02-28", True),
        ("Publication date 2005-02-29", False),
        ("Published in print: 2005 to 2006", False),
    ],
)
def test_primary_dates_explain_the_exact_disagreement(tmp_path: Path, statement: str, *, supported: bool) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path)
    occurrence = resolution["checks"][0]["occurrences"][0]
    primary = occurrence["primary_record"]
    excerpt = primary["excerpt"].replace("Publication year 2005", statement)
    Path(primary["path"]).write_bytes(excerpt.encode())
    primary.update(excerpt=excerpt, digest=fixture_digest(excerpt.encode()), authority="publisher")
    original["artifact_digest"] = fixture_digest(b"failed")
    assert delivery_doi_review(original, resolution, {})["reconciled"] is supported
    if supported:
        validate_scholarly_doi_resolution(resolution, original, {})
    else:
        with pytest.raises(ValueError, match="publication year"):
            validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize(
    ("body", "accepted"),
    [
        ("<article>Smith, Van Loan. Matrix Computations. DOI {doi}.</article>", False),
        ("<article>Golub, Van Loan. Matrix Computations. Second edition. DOI {doi}.</article>", False),
        ("<article><p>Golub, Van Loan. Matrix Computations. DOI {doi}.</p><p>Authors: Golub; Van Loan</p></article>", True),
        ("<article><p>Golub, Van Loan. Matrix Computations. DOI {doi}.</p><p>Title: Matrix Computations</p></article>", True),
        ("<article><p>Golub, Van Loan. Matrix Computations. DOI {doi}</p><p>  Authors: Smith; Jones</p></article>", False),
        ("<article><p>Golub, Van Loan. Matrix Computations. DOI {doi}</p><p>  Title: Another work</p></article>", False),
        ("<article><p>Golub, Van Loan. Matrix Computations. DOI {doi}.</p><p>Byline: Smith | Jones</p></article>", False),
        ("<article>Published in print 2013. DOI {doi}.</article>", True),
        ("<article> DOI {doi}.</article>", True),
        ('<article><img hidden src="image">Published in print 2006. DOI {doi}.</article>', False),
        ('<article><br style="display:none">Published in print 2006. DOI {doi}.</article>', False),
        ("<article><span hidden>Published in print 2006.</span>Published in print 2013. DOI {doi}.</article>", True),
        ("<article>Smith. Unrelated work. Publication year 2013.</article>", False),
        ("<article>Smith. Unrelated work. DOI 10.1234/other.</article>", False),
        ("<header><h1>Example Publishing</h1></header><p>DOI {doi}</p>", True),
        ("<header><h1>Example Digital Library</h1></header><p>DOI {doi}</p>", True),
        ("<header><h1>The Printing Press</h1></header><p>DOI {doi}</p>", False),
        ("<h1>Example Publishing</h1><p>DOI {doi}</p>", False),
        ("<header><h1>Unrelated work</h1></header><p>DOI {doi}</p>", False),
        ("<header><h1>Title: Example Publishing</h1></header><p>DOI {doi}</p>", False),
        ("<header><h1>Example Publishing</h1></header><h1>Unrelated work</h1>", False),
        ("<article><header><h1>Unrelated work</h1></header></article>", False),
        ("<h1>Unrelated work</h1><p>DOI {doi}</p>", False),
        ("<h1>Matrix Computations</h1><p>DOI {doi}</p>", True),
        ("<nav>Home</nav><h1>Matrix Computations</h1><p>Download PDF</p><p>Abstract</p>", True),
        ("<article>Golub, Van Loan. Matrix Computations. 2006. DOI {doi}.</article>", False),
        ("<article>Golub, Van Loan. Matrix Computations. 2013. DOI {doi}.</article>", True),
    ],
)
def test_publisher_head_and_visible_listing_must_agree(tmp_path: Path, body: str, *, accepted: bool) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"failed")
    primary = resolution["checks"][0]["occurrences"][1]["primary_record"]
    del primary["excerpt"]
    primary["kind"] = "publisher-metadata"
    fields = [
        ("title", "Matrix Computations"),
        ("publisher", "Example Publishing"),
        ("author", "Gene H. Golub"),
        ("author", "Van Loan, Charles F."),
        ("doi", primary["doi"]),
        ("publication_date", "2013/10"),
        ("online_date", "2012/06"),
    ]
    tags = "".join(f'<meta name="citation_{name}" content="{value}">' for name, value in fields)
    tags += '<meta property="og:site_name" content="Example Digital Library">'
    content = f"<html><head>{tags}</head><body>{body.format(doi=primary['doi'])}</body></html>".encode()
    Path(primary["path"]).write_bytes(content)
    primary["digest"] = fixture_digest(content)
    assert delivery_doi_review(original, resolution, {})["reconciled"] is accepted
    if accepted:
        validate_scholarly_doi_resolution(resolution, original, {})
    else:
        with pytest.raises(ValueError, match="visible publication listing"):
            validate_scholarly_doi_resolution(resolution, original, {})


@pytest.mark.parametrize(
    ("conflict", "layout"),
    [
        ("head", "<p>{}</p>"),
        ("Authors: Smith and Jones", "<ul><li>{}</li></ul>"),
        ("Authors: Smith; Jones", "<table><tr><td>{}</td></tr></table>"),
        ("Title: Another work", "<article><p>{}</p></article>"),
        ("Second edition", "<p>{}</p>"),
        ("DOI: 10.1234/other", "<ul><li>{}</li></ul>"),
        ("Original publication: 2006", "<table><tr><td>{}</td></tr></table>"),
        (None, "<article><p>{}</p></article>"),
    ],
)
def test_evidence_presentation_cannot_hide_publisher_contradictions(tmp_path: Path, conflict: str | None, layout: str) -> None:
    original, _, resolution, _ = _scholarly_fixture(tmp_path)
    original["artifact_digest"] = fixture_digest(b"failed")
    primary = resolution["checks"][0]["occurrences"][1]["primary_record"]
    excerpt = primary.pop("excerpt")
    title = "Other work" if conflict == "head" else primary["title"]
    fields = [
        ("title", title),
        ("author", "Gene H. Golub"),
        ("author", "Van Loan, Charles F."),
        ("doi", primary["doi"]),
        ("publication_date", "2013/10"),
        ("online_date", "2012/06"),
    ]
    head = "".join(f'<meta name="citation_{key}" content="{value}">' for key, value in fields)
    claim = conflict if conflict is not None and conflict != "head" else "Authors: Golub and Van Loan"
    body = f"<nav>Home</nav><h1>Matrix Computations</h1><p>{excerpt}</p>" + layout.format(claim) + "<p>Download PDF</p>"
    path = Path(primary["path"])
    content = f"<html><head>{head}</head><body>{body}</body></html>".encode()
    path.write_bytes(content)
    primary["digest"] = fixture_digest(content)
    report = Path(original["artifacts"][0]["path"])
    before = report.read_bytes()
    for presentation in ({"kind": "publisher-metadata"}, {"excerpt": excerpt}):
        submitted = deepcopy(resolution)
        submitted["checks"][0]["occurrences"][1]["primary_record"].update(presentation)
        delivery = delivery_doi_review(original, submitted, {})
        assert delivery["reconciled"] is (conflict is None)
        if conflict is None:
            validate_scholarly_doi_resolution(submitted, original, {})
        else:
            assert delivery["checks"][0]["accepted_dispositions"] == submitted["checks"][0]["occurrences"][:1]
            with pytest.raises(ValueError, match=r"metadata|visible publication"):
                validate_scholarly_doi_resolution(submitted, original, {})
        assert (path.read_bytes(), report.read_bytes()) == (content, before)


@pytest.mark.parametrize(
    "statement", ["Published: 2019-06-30. Published in print 2020.", "Published online 2019. Published in print 2020.", "Issued 2019. Publication year 2020."]
)
def test_issuer_requires_agreement_across_all_date_labels(statement: str) -> None:
    primary = {"title": "IEEE Standard for Floating-Point Arithmetic", "authors": ["IEEE Computer Society"], "publication_year": "2019"}
    excerpt = f"IEEE 754-2019. {primary['title']}. {statement} Society: IEEE Computer Society. DOI 10.1109/IEEESTD.2019.8766229."
    assert not _primary_publication_year(excerpt, primary, None, require_label=True)
