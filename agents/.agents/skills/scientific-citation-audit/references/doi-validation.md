# DOI Metadata Validation

Read this reference only when auditing Markdown DOI labels or verifying DOI
metadata.

## Before External Lookups

Apply the [research confidentiality rules](../SKILL.md#before-external-lookups)
to the identifiers each request would send. For a focused manual check,
inspect just the queries you intend to make. Before proposing or executing a
graph check, inspect every DOI in the specified Markdown file, including
project DOIs and any private or reserved identifiers. The resolver receives
each queried DOI. Keep the report and captured source bytes in private storage.

If any lookup is outside scope or lacks disclosure permission, withhold the
batch. Check in-scope public citations individually where permitted and use
local records for the rest. Report gaps without exposing private identifiers.
A manual check cannot satisfy a required graph operation. Leave that operation
blocked until authorized. Recheck the inventory if inputs change.

## Review-graph requests

Use `doi_check` only for Markdown inputs. Substitute the project's actual
path for the example `REFERENCES.md`. For BibTeX or other formats inspect
the cited records directly and request the project's applicable checks.

Complete the [lookup preflight](#before-external-lookups) first.
For initial `review_graph_bootstrap.py --input`, use these fields in a
`validation_requirements` entry alongside its normal planning policy.
Choose a fresh absolute directory outside the repository for `isolation_root`.

```json
{
  "doi_check": {"markdown": "REFERENCES.md"},
  "commands": [],
  "working_directories": ["."],
  "isolation_root": "/tmp/example-proof/doi",
  "allowed_artifacts": []
}
```

Bootstrap supplies the empty command list and repository root when omitted.
The planner owns the report path. The Python checker runs directly without
a shell script.

For an audit payload, supply `doi_check` in place of `commands`.
Use the reviewed repository as the working directory. For a bibliography,
the field is `"doi_check": {"markdown": "REFERENCES.md"}`. For a project
software citation, include the canonical metadata file in the same request.

```json
{
  "requirement_id": "readme-software",
  "owner": "review-validator",
  "reason": "Check the project DOI against its canonical citation.",
  "working_directory": "/path/to/repository",
  "environment": "locked uv project with PyYAML",
  "dependency_policy": "stop-on-failure",
  "expected_evidence": "DOI JSON report for README.md",
  "doi_check": {"markdown": "README.md", "citation_cff": "CITATION.cff"}
}
```

The Python parser reads the named files and identifies each DOI and source
line. The planner reserves an exclusive report path in the proof directory.
Both inputs must be distinct regular files within the reviewed repository.
Use paths without symbolic links or parent traversal components. Write approval
binds the submission bytes, input digests, ordered DOI inventory and destination.
Publication and compilation require the same snapshot. If either source
changes, review the new source state before proceeding. Expansion consumes
the accepted snapshot without reopening the files.
At expansion, supply the requirement ID and planning policy. Omit `commands`,
`working_directories`, `isolation_root` and `allowed_artifacts`. The graph
derives them from the accepted request.

The resulting `doi_plan` contains absolute file paths, source digests and the
ordered occurrence inventory. The runner verifies the launch bytes against the digest supplied by the
approved dispatch before creating the receipt. The executor verifies the
input snapshot before any lookup. It compares each entry against CSL JSON from the resolver and
writes a single report directly in Python. The timing receipt binds the plan,
exit status and report digest. Preserve the original submission and receipt.
A worker cannot provide an output path, executable or shell fragment.
Only the planner can supply a DOI plan. Compilation and reload require the
timed attempt, the matching report and the captured Markdown and CFF bytes
for every completed lookup. The checker is a Python library. Direct script
and module execution are disabled. For every resolved row, including mismatches and insufficient context,
the reader repeats the same comparison from the captured source and resolver
facts. No network request is needed. The reader derives date provenance and
the preferred year from the raw date fields. Print-year review requires a
reproduced disagreement and a complete citation identity, including publisher
confirmation of any disputed venue. A failed lookup cannot carry resolved metadata.

The plan protects submissions, receipts and source files against every
validator's declared artifacts and workspace effects. Expansion and
preflight reserve each report and its parent directories against other
writers. Existing reports remain protected through filesystem aliases,
including hard links. The planner checks declarations and the executor
enforces them. A read-only validator may name these files as inputs.

## Comparing citations

An explicit DOI in link text must agree with its destination. A disagreement
reports both identifiers and the referring line alongside the metadata checks.

A plain declaration such as `DOI: 10.1234/example` and a name enclosed in
mathematical angle brackets enter the same inventory as linked identifiers.
This includes emphasized declarations and visible labels on unrelated links.
The parser reads across inline formatting and link boundaries. A link to
a shorter identifier inside a longer declaration retains its destination
and the complete printed DOI, including their respective source lines.
Separate trailing prose links with whitespace. If a bare name runs directly
into an unrelated word link, enclose the complete identifier in angle
brackets to make its boundary explicit. An ambiguous join blocks clearance.
In a publisher listing, the displayed DOI and any DOI link must agree.
A competing print date or an unresolved date range blocks reconciliation.
Explicit author, title, edition and publication claims must agree whether
the resolver supplies a single date or separate print and online dates.

For a scholarly `OK`, both the entry and the resolver must supply a publication
year. Every resolver author record must have a usable family or entity name
that appears separately in the author list before the title. Short names count.
Each match uses a distinct span of text. Hyphens inside a name cannot
separate contributors. A title prefix alone cannot settle a year dispute. If overlapping names exceed the
search budget, verify the authors manually. A partial assignment cannot
establish that an author is missing.
Keep the deposited order and include each contributor once, even when the
resolver supplies only surnames. The first contributor may appear family
first. Structured family names keep their original meaning. A single quoted title can establish
the author boundary even when the deposited title differs. Verify the title
variant with a primary record before accepting it. Mathematical operators,
grouping, primes, argument separators, factorials and combining marks distinguish titles even when all
their words match. Slashes, plus signs and their Unicode variants can
indicate a contributor boundary. It cannot be discarded to make one person match.
Live comparisons and report verification use the same fixed title policy.
A caller or a report cannot override the similarity threshold.
An explicit list that omits or replaces a resolved name yields `MISMATCH`,
even when other names match. An abbreviated list such as “Adams et al.”,
an unclear title boundary, mixed contributor roles such as “Translated by”,
or missing author or publication year evidence yields `INSUFFICIENT_CONTEXT`
and exit status 1 for manual verification. A definite contradiction still
takes precedence as `MISMATCH`.

Publication years prefer `published-print`, `published`, `published-online`, then
`issued`. JSON retains all these date fields and deposit/index dates in
`date_provenance`. The `raw_dates` object also retains the original date
fields. Deposit, index and update dates never supply the publication year.
When available, `resolved_given_names` preserves given names in byline order
so delivery can check initials against the same evidence. For multiple
contributors, `resolved_display_names` records whether the resolver supplied
the entire list as display names. Structured author fields retain their
meaning through manual verification.

A later online posting is informational when the single local year,
`published-print`, `published` and `issued` agree, each publication field
has a single date, and the resolver DOI, full title and authors match.
The citation must identify its publication year separately from page,
volume and issue numbers. For example, `15 (2002): 2004` supplies a year
while `15, pp. 2002` supplies only a page.
The complete byline must agree in order. Extra contributors, a qualifier
missing from the resolved title, and ambiguous publication details still
need review even when both overlap scores are 1.0.
Incomplete dates still require the same identity checks. A year-only
disposition cannot resolve a disputed title, author list or edition.
The report retains `resolved_subtitle` and the original `edition`,
`edition-number` and `version` fields in `resolved_editions` when present.
Compare the complete title including the subtitle. When the year agrees,
the citation may omit a single resolver edition. Explicit editions and
software versions must agree. If the year is disputed and the citation
omits a resolver edition or version, both `year` and `edition` block
reconciliation. Verify the edition against the publisher listing, add
it to the citation and rerun the check. Retain the listing to resolve
any remaining year disagreement. A separate “Full version” report link
after the DOI does not qualify the cited work. This includes an autolink and
a named research report such as `Full version: INRIA Research Report RR-6823, <https://example.org/report>`.

Book reports retain the publisher and format identifiers in `resolved_publisher`
and `resolved_isbns`. The journal container stays separate. After the complete
title, a simple imprint can give the full deposited publisher and year, with
an optional place such as `Genève:`. Periods within a publisher's name are
part of the imprint. Publisher initials require a registered ISBN.
An adjacent appendix link can point to a page within that edition. A journal
reference can use `16.4 (1971): 360–361` and a separate linked `Full text`
label after the DOI. Keep edition claims, extra titles and other qualifiers
visible for comparison.

If the title agrees but the imprint remains unconfirmed, open the institutional
catalog record linked from the DOI. Compare the byline, complete title, place,
publisher and year with the digitized title page. Check the appendix link
against that same edition. Retain the catalog URL, record identifier and the
relevant pages. For example, the [ETH Zürich record](https://www.e-rara.ch/zut/content/titleinfo/1233318)
identifies the copy and links to its scan. Use the
[book evidence requirements](../../review-graph/references/scholarly-doi-reconciliation.md#structured-publication-records)
when the pages support a documented disposition. If the deposit lacks a
publisher or conflicts with the catalog, record the unresolved imprint and
request verification from the holding institution. An identical title alone
cannot verify the edition or justify a title correction.

Named proceedings introduced by `In` or `In:` after a quoted chapter title
are venue claims. Keep complete titles, series and print dates when requesting
[publisher review](../../review-graph/references/scholarly-doi-reconciliation.md#structured-publication-records).

The checker keeps the original Markdown and line for each occurrence,
including fenced examples. In `Avery Example. 2024. Suite. Zenodo.`, the
year and archive are separate from the byline and title. Journal details
can include a full date and electronic locator such as
`12, no. 1 (July 26, 2010): e1001745`. Confirm an unresolved venue or
imprint against the publisher listing before accepting the citation.

A verified 2002 print citation posted online in 2011 can remain `OK`. An online-first date,
competing print years, or incomplete support for a print and online split
still requires [primary evidence](../../review-graph/references/scholarly-doi-reconciliation.md#checks-and-primary-records).
Rows retain `mismatched_fields` and `local_years`. DOI and arXiv identifiers
are excluded from year evidence, including visible link labels. In
`(2024). arXiv:2206.01726`, only 2024 counts.
A resolver year alone is insufficient grounds to change a bibliography. For example,
[NUMDAM](https://www.numdam.org/articles/10.24033/rhm.30/) records 2005 for
10.24033/rhm.30, and
[Hopkins Press](https://www.press.jhu.edu/books/title/10678/matrix-computations)
records 2013 for 10.56021/9781421407944.

A resolved badge or bare DOI link without a conflict or enough canonical
evidence reports `INSUFFICIENT_CONTEXT` and exits with status 1. Compare the
resolved identity with primary metadata. Matching `CITATION.cff` evidence
can establish `OK` for a software link. Conflicting resolver dates or DOI
values require investigation and remain `MISMATCH` even with a matching project record.
A failed lookup records the original diagnostic in `lookup_error`. The checker derives
`FAIL` and any visible label conflicts from that observation and the captured source.
Contradictory reference text on a completed lookup produces `MISMATCH`.

For project software links, provide `citation_cff` in the same request and
use the reviewed project's locked PyYAML dependency.
The parser reads the root software `doi`, `title`, `authors`, and
`date-released` according to the
[CFF schema guide](https://github.com/citation-file-format/citation-file-format/blob/main/schema-guide.md).
It does not substitute `preferred-citation` or a DOI from `references` or
`identifiers`. Missing or malformed canonical fields produce exit 2.
Plan this option initially when a bibliography points to `CITATION.cff` and a
software concept DOI, including prose about tagged releases archived on Zenodo.

Only links without bibliographic claims can use canonical identity. A small
set of citation-pointer words, including `CITATION.cff`, is recognized; unknown
prose keeps the ordinary bibliography checks. Scholarly references and local
author/title/year claims retain those checks. Canonical comparison requires the
linked and resolved DOI, full title including operators, all author family
or entity names, and release year to match. When both records give personal
names, those names or their initials must agree for the same contributor.
Missing required fields still need review.

JSON reports use `format: "doi-report-v2"`. The `results` array holds one
row per occurrence with its line, resolved metadata, and Markdown `source`
path and digest. Canonical rows also record `local_status` and
`canonical_software` with the CFF path, digest, and checked identity.
The `captures` object maps each distinct `sha256:<hex>` input digest to its
base64-encoded bytes. To reconstruct either file, look up its digest, decode
the value and verify SHA-256 before using the bytes.
A successful canonical check is a new execution; it never rewrites an earlier
nonzero result. In review-graph, preserve both reports as declared validation
artifacts and follow
[software DOI reconciliation](../../review-graph/references/software-doi-reconciliation.md)
to reconcile readiness without deleting badges or duplicating citation metadata.
For a standard missing both issuer and year, keep the failed report as
`inconclusive`. A reviewer needs the issuing body's publication date and
an exact link between the standard's edition and DOI for every occurrence.
For this case and scholarly disagreements supported by primary publication records,
use [scholarly DOI reconciliation](../../review-graph/references/scholarly-doi-reconciliation.md).

Live resolution requires network access. For permitted lookups blocked by the
environment, request network access and explain which metadata service is needed.

A passing network check is not enough. Manually inspect low-confidence matches,
primary algorithm references, and every citation supporting a scientific or
implementation claim.
