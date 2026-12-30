# Scholarly DOI Reconciliation

Use this workflow for discrepancies in completed DOI checks. A conflicting
publication year requires matching title and authors. A deposited family-name
error requires a primary author or publisher record confirming the complete
local title and author. Missing issuer and year for a standard requires
edition-specific evidence from the standards body.
This is a reviewer judgment backed by retained evidence, not automatic publisher
authentication. Inspect the primary URL, DOI, edition, title, authors, and date
before recording the disposition. Unresolved network failures and identity
mismatches remain blockers. For a timeout, check whether a
[transport recheck](#one-transport-recheck) is available.
Do not change correct dates merely to match resolver metadata.

A completed exit-1 report with a print-year disagreement is a `source`
failure. A failed lookup, such as a resolver connection error, is
`inconclusive`. If a completed report was already sealed as `inconclusive`,
routine delivery and final proof both verify the classification from the
captured bibliography and the bound JSON report. Routine delivery records
`verified_failure_kind: source` only when every lookup supplied a title,
authors and an unambiguous publication year.

For a standard missing both issuer and year, the lookup stays
`inconclusive` and `doi_lookup_complete` stays false. Submit
[`retain-local-issuer-year`](#checks-and-primary-records) for each affected DOI
and line, including repeated citations. The verifier checks the issuer,
publication date and exact edition for each occurrence. Missing just one
field, conflicting dates, an unsupported edition or an unresolved transport error
still blocks delivery and final proof.
The original failure, exit code, digests and journal remain unchanged.
Each disagreement still needs its own verified disposition.

Submit a [structured DOI request](../../scientific-citation-audit/references/doi-validation.md#review-graph-requests)
for each Markdown input. The planner binds each report to one execution.
Use the exact declared path in the execution's `artifact_paths` and the
resolution. The verifier compares the complete DOI and line inventory in
the retained source with both the plan and report for every failure kind.
Missing, duplicate or additional occurrences block reconciliation. A log
cannot be relabeled as a report.

Keep the exit-1 validator and its original JSON artifact intact. Both delivery
profiles use the same [resolution schema](schemas/synthesis-payload.schema.json)
and the bibliography bytes bound to the original validation record.

## One Transport Recheck

Timeouts and connection failures qualify even when urllib wraps the cause.
An HTTP status or invalid citation metadata does not qualify.
For a journal-accepted failure with an external report, `report-delivery`
lists eligible DOI and line pairs under
`local_validation[].scholarly_doi.checks[].transport_recheck`. With
`status: available` and permission to send those DOIs to the resolver,
run the frozen runtime with the same lifecycle, current capture and journal.
Use the validation evidence ID and the check's zero-based index.

```sh
"$REVIEW_PYTHON" -E -s "$RUNTIME" recheck-doi-transport \
  --input "$STORE/lifecycle.json" --dispatches "$STORE/dispatches.json" \
  --journal "$STORE/execution.jsonl" --current-capture "$STORE/capture.json" \
  --evidence-id "$EVIDENCE_ID" --execution-index 0 \
  --output "$STORE/transport-receipt.json"
```

The coordinator reserves one attempt in the review's control directory before
the first request. It saves the responses beside the original report and records
their digest against the evidence ID and execution index in that control directory.
Preserve the reservation and completion record for delivery and proof replay.
If response-file creation fails before lookup, restore write access and rerun
the same command. The runtime rolls back that provisional reservation.
The operation contacts the original resolver once per distinct failed DOI
with the same timeout and verifies every affected line separately. Existing
successful lookups and primary-record decisions stay intact. A second timeout,
new mismatch, incomplete response or interrupted attempt remains unresolved.
Preserve both reports and the original failed validation.

Copy the receipt's `transport_recheck` object with its `path` and `digest` into
the corresponding check in the scholarly resolution. Keep the original
`occurrences` dispositions for other disagreements. Use an empty array only
when the transport evidence resolves the entire check. Both delivery and
certification replay the observations offline against the original source,
policy, report digest and exact failed occurrence list.

## Routine Delivery

Run `report-delivery` first. In the failed `local_validation` row, inspect
`scholarly_doi.checks`. Each check identifies its zero-based execution index,
exit code, original report path and report digest. Read the report and verify
each disputed occurrence against retained primary evidence.

Save a separate JSON file outside the checkout. Copy `evidence_id` and
`artifact_digest` from the row's `scholarly_doi` object. The latter identifies
the compiled validator artifact, which includes the report digest. Use one
entry per validator and replace the example's empty array with the
[checks described below](#checks-and-primary-records).

```json
{
  "resolutions": [{
    "evidence_id": "validation:original-node",
    "artifact_digest": "sha256:<compiled validator digest>",
    "scholarly_doi_resolution": {
      "reason": "The journal archive confirms the local publication year.",
      "checks": []
    }
  }]
}
```

Repeat the frozen runtime's delivery command with the same lifecycle,
dispatches and journal, a full current capture, and a fresh output path.
Let `RUNTIME` point to the run's retained `review_graph_runtime.py`.

```sh
"$REVIEW_PYTHON" -E -s "$RUNTIME" report-delivery \
  --input "$STORE/lifecycle.json" --dispatches "$STORE/dispatches.json" \
  --journal "$STORE/execution.jsonl" --current-capture "$STORE/capture.json" \
  --scholarly-doi-resolutions "$STORE/resolutions.json" \
  --output "$STORE/reconciled-delivery.json"
```

Inspect `accepted_dispositions` and `unresolved_occurrences` for each check.
Each unresolved DOI and line has a `diagnostic` distinguishing missing evidence
from a failed verification. Remove submissions for unknown DOI and line
pairs or occurrences that already passed. Keep verified dispositions in
the next submission.
Only complete verification sets `scholarly_doi.reconciled` to true and clears
that validator's readiness blocker. A partial submission can show verified
occurrences while the validator still blocks delivery. Invalid submissions
or changed evidence can block or reject the report. The validator retains
`status: failed` and the graph stays `not-certified`. Supply the file again
on later reports. This operation leaves the journal and scheduling unchanged.

## Checks And Primary Records

An excerpt must identify one complete, visible listing. The checker reads the
entire listing for competing dates, identifiers and title continuations.
Scripts, templates, the HTML hidden attribute and inline styles that hide
text cannot supply evidence. The reader does not render external stylesheets.
For a year disposition, the primary record must establish the print year.
An online date is optional. When present, it must agree with the resolver's
online date. If the resolver supplied only an issued year, a different online
year introduces a third date that this disposition cannot explain. A publisher
citation in the document head cannot override a contradictory visible
publication date for that work. Date ranges require further evidence.
A page header's heading counts as a masthead only when it matches the
unambiguous `citation_publisher` or `og:site_name` in the document head.
Article headings remain publication evidence.

Each failed execution needs exactly one check. Provide one disposition per
scholarly DOI and line. The following example covers a publication year.

```json
{
  "execution_index": 0,
  "original_report": "/proof-store/original-dois.json",
  "occurrences": [{
    "doi": "10.24033/rhm.30",
    "line": 17,
    "field": "year",
    "resolver_field": "resolved_year",
    "resolver_value": "2018",
    "disposition": "retain-local-publication-year",
    "reviewer": "reviewer identity",
    "reason": "The journal record agrees with the captured bibliography.",
    "primary_record": {
      "path": "/proof-store/numdam-record.txt",
      "digest": "sha256:<actual content digest>",
      "url": "https://www.numdam.org/articles/10.24033/rhm.30/",
      "authority": "journal-archive",
      "retrieved_on": "2026-10-07",
      "doi": "10.24033/rhm.30",
      "title": "La méthode de Cholesky",
      "authors": ["Brezinski"],
      "publication_year": "2005",
      "excerpt": "<retained primary text supporting DOI, title, authors, and year>"
    }
  }]
}
```

The enclosing resolution requires `reason` and `checks`. Paths and excerpts in
this example are placeholders. Save actual primary text or HTML outside the
repository; the digest binds its exact bytes. The excerpt must occur in those
bytes after HTML decoding and whitespace normalization and support all the extracted fields.
Choose one listing containing the identifying facts and the publication date.
The verifier keeps separate plain-text paragraphs, HTML articles, list entries,
and table rows apart. Inspect ambiguous publisher layouts before selecting a passage.
For a year-only disagreement, delivery checks the complete title, edition
and ordered byline against the captured entry, even for older reports.
The primary print year must appear in that entry. Where the resolver
supplies given names, check the publisher's byline against them in both
text and HTML evidence. A matching initial is sufficient. A different
given name leaves the identity disputed.
Retain a publication-date statement or the date in the work's journal citation.
A publisher's issue label such as `Volume 11 • Issue 3 • July 1990` also establishes the print date.
The form `Volume 58, 1963 - Issue 301` must adjoin the title, allowing
the matching byline or journal between them. A related article's issue
cannot establish this work's print year. Keep
matched mathematical angle brackets around printed DOIs in the excerpt.
For an author-deposited proceedings citation in an institutional repository,
use `authority: journal-archive`. Retain the family-first author list, the
parenthesized publication year immediately before the exact title, the
proceedings clause and the DOI in one listing. A year appearing only in the
title, author name, DOI, conference name or page range cannot support the date.
`resolver_field` defaults to `resolved_year`. If that year agrees with the
bibliography, name the field containing the disputed year and retain its
value. The verifier checks all recorded publication dates. A competing
print year, an ambiguous date range or another unexplained year blocks
the disposition regardless of the selected field.

For a later online release that still requires review, retain the cited print
edition's primary record and use `field: year`, `resolver_field: published-online`,
the recorded online year as `resolver_value`, and
`disposition: retain-local-publication-year`. Set `publication_year` to the
verified print year. An online date alone cannot support the print year.
See the [automatic date checks](../../scientific-citation-audit/references/doi-validation.md#comparing-citations).

For a record with a venue, follow the [structured publication records](#structured-publication-records)
table. A proceedings chapter needs `kind: publisher-chapter` and the proceedings
name as venue. Retain the visible online date when reconciling a date split.

For a year alone without a venue, use `field: year`, `kind: publisher-metadata`
and `authority: publisher` in `primary_record`. For this form, omit `excerpt`
and retain the same identity fields, URL, date, absolute HTML path and digest. The document head must contain one `citation_doi`,
`citation_title`, `citation_publication_date` and `citation_online_date`,
plus one `citation_author` per person in order. Metadata inside `template`
or `noscript` elements cannot supply these fields. For a comma-separated
name, the family name comes first. The verifier checks the
print and online years independently. For unstructured text, omit `kind`
and supply one complete excerpt.

Both presentations use the same retained document. A publisher head with
citation fields must be complete and agree with the visible record. The
verifier checks bibliographic assertions in adjacent paragraphs, list items
and table rows for conflicting authors, editions, dates and identifiers
even when the assertion omits the title. A separate listing
can neither complete the selected record nor supply a missing date.

For a publisher-confirmed typo in a deposited title, use `field: title` and
`disposition: retain-local-title`. Copy the exact deposited title to
`resolver_value`. Set `authority: publisher` and retain one listing with
the DOI, full author name, correct title and publication date. This manual
case requires a single family-first author, a quoted local title, matching
publication years and an `INSUFFICIENT_CONTEXT` result with no other conflict.
Only one similar word in a title of at least five words can differ after
normalizing punctuation and dotted initials. Other disagreements stay open.

A publisher can also confirm a missing final word in a deposited title of
at least five words. Use the same title disposition and include the exact
resolved container in `primary_record.venue`. This case supports multiple
authors. The quoted local title and the publisher listing must agree on
the entire title, ordered byline, venue, DOI and publication year.

For a longer venue name or an imprint missing from the deposit, use
`field: venue`, `disposition: retain-local-venue` and the exact resolved
container as `resolver_value` (`null` when absent). Put the complete
printed name in `primary_record.venue`. If the publication year is also
disputed, use the year disposition with that same venue field. Retain
a publisher excerpt that labels the venue directly after the title and
any edition, for example `Venue: Example Journal. Publication year 2005.`
Include the byline and DOI in that listing. When the deposit specifies
an edition or version, the listing must confirm it too.

For an author-only mismatch caused by a deposited family name containing
part of the given name, use `field: family-name` and
`disposition: retain-local-family-name`. Give the exact deposited family
as `resolver_value`. Retain the author's or publisher's primary record with
the full name and compare it with the local family-first citation.
For a multi-author record with an abbreviated first given name, supply the
first deposited display name as `resolver_value` and the complete byline
in order in `authors`. The first author's initials must agree and every
other name must match a separate contributor in both the citation and
the retained primary listing.

For an insufficient-context standards record missing both corporate author
and year, use `field: issuer-year`, `disposition: retain-local-issuer-year`,
and JSON null for `resolver_value`. Use `authority: standards-body` and put the
corroborated issuing body in `authors`. Both variants require a retained primary
excerpt supporting the same work, title, author and publication year. When a
primary listing omits the DOI, bind the captured DOI and resolved title to the
same journal in the bibliography and author listing. For an IEEE standard,
retain the designation and explicitly published year from the standards body.
Every date label in the issuer record must agree with that year.
If that excerpt omits the DOI, include an additional publisher or standards-body
citation under `primary_record.edition_record`. Set its `authority` to `publisher`
or `standards-body`. Provide its HTTPS `url`, absolute `path`, SHA-256 `digest`,
and a verbatim `excerpt` pairing the complete DOI
with the exact IEEE designation and edition. Obtain this record independently
of the local bibliography. A missing cross-reference leaves the occurrence open.

The `doi-report-v2` capture table retains the Markdown bytes. Compilation binds
those bytes to the source capture. Reconciliation reads the structured
`mismatched_fields` and checks the reported years against the captured text.

For mixed scholarly/software failures, plan canonical CFF checking initially.
If a follow-up is needed, use the existing
[source-preserving expansion](software-doi-reconciliation.md#add-a-canonical-follow-up).
Add `software_verification` to the scholarly check with the accepted follow-up's
`evidence_id`, zero-based `execution_index`, and JSON `report` path. It must use
the same source and DOI occurrences, with unchanged resolved identity; only
software pointers may become `OK` through captured canonical CFF metadata.
The follow-up may retain exit 1 for the same scholarly date disagreements.
Attach a scholarly resolution to that failed validator as well, without a
software verification when its software rows are already `OK`.

## Structured Publication Records

Use one retained publisher record with `authority: publisher`, a `kind` below
and a `venue` instead of an excerpt. Supply the complete printed title, ordered
authors, DOI and print year. Keep the digest of the exact retained bytes.
The same verification runs during routine delivery and final proof.

| Kind | Evidence and disposition |
| --- | --- |
| `publisher-metadata` | Use the printed imprint as venue. Retain the book's citation head and its visible publisher, format dates, ISBNs and DOI. Use the year disposition for a later online date or the venue disposition for an imprint alone. |
| `publisher-book` | Retain one bibliographic information list or UTF-8 text of the adjacent title and copyright pages separated by a form feed. Use the imprint as venue. For an omitted edition use `field: edition`, a null resolver value and `retain-local-edition`. For an omitted subtitle use the title disposition with the exact registered main title. |
| `publisher-chapter` | Use the proceedings name as venue. Retain the publisher's citation head and its complete “Cite this paper” entry, including editors, series and volume. For a date split, retain the visible `First Online:` or `Published:` passage with the registered online year and use the year disposition. Otherwise use the venue disposition with the registered series. |
| `article-page` | Retain the original first page as UTF-8 text with its complete title, ordered byline and journal footer. The year, volume, issue and pages must match the registration. |
| `article-xml` | Retain one publisher XML article core with the exact DOI, title, journal and date when the byline is absent. |

Both partial article forms require the title disposition, the exact journal
as venue and a separate `primary_record.registration` containing an absolute
`path`, SHA-256 `digest` and HTTPS `url` for the Crossref work response at `https://api.crossref.org/works/{doi}`.
The complete registration must match the byline and journal coordinates.
Only the existing single-word typo and missing final word cases qualify.
Inspect the originals before attesting to any extracted pages.

When neither the citation nor the deposit claims an edition, a single
publisher catalog may omit the edition or confirm the first edition. All
other book and imprint checks still apply. Explicit edition claims require
matching evidence. Ambiguous or contradictory catalog fields block verification.

## Explicit Certification

Add `scholarly_doi_resolution` to the validator's synthesis
`validation_reconciliation` row, retaining `result: "failed"`.
Synthesis and final proof verify report and primary evidence digests again.
Readiness can become `ready` only after every failed occurrence and every other
readiness condition is reconciled. Final output exposes
`scholarly_doi_resolutions` and preserves `repository_validation_status: "failed"`.
