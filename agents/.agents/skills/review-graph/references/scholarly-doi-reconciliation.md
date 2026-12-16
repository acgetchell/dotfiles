# Scholarly DOI Reconciliation

Use this workflow for discrepancies in completed DOI checks. A conflicting
publication year requires matching title and authors. A deposited family-name
error requires a primary author or publisher record confirming the complete
local title and author. Missing issuer and year for a standard requires
edition-specific evidence from the standards body.
This is a reviewer judgment backed by retained evidence, not automatic publisher
authentication. Inspect the primary URL, DOI, edition, title, authors, and date
before recording the disposition. Network failures and identity mismatches
remain blockers. Do not change correct dates merely to match resolver metadata.

Before running `validate_reference_dois.py` with `--json > /proof-store/dois.json`,
declare the destination in `allowed_artifacts` with `kind: report`. Use a
single terminal stdout redirect to a literal path. Leave stderr to the
executor. Additional redirects prevent binding the report to the check.
External paths must be absolute. Ignored outputs may be relative to the repository
root. The shell resolves a relative redirect from its working directory.
Use the exact declared spelling in the execution's `artifact_paths` and
in the resolution. Use `kind: log` for separate
text logs. Give each command its own destination, such as `references.json`
and `readme.json`. Keep all other redirects away from both reports.
Use literal output paths, with absolute paths if the shell's working
directory is uncertain. A literal `cd reports && command > log.txt` writes
to `reports/log.txt`.
Initial preflight and late validation requests reject
unbound JSON output. Interactive use outside the graph can still print JSON
to stdout. A completed
check with a misclassified report cannot be relabeled for reconciliation.

Keep the exit-1 validator and its original JSON artifact intact. Both delivery
profiles use the same [resolution schema](schemas/synthesis-payload.schema.json)
and the bibliography bytes bound to the original validation record.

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
uv run --locked python "$RUNTIME" report-delivery \
  --input "$STORE/lifecycle.json" --dispatches "$STORE/dispatches.json" \
  --journal "$STORE/execution.jsonl" --current-capture "$STORE/capture.json" \
  --scholarly-doi-resolutions "$STORE/resolutions.json" \
  --output "$STORE/reconciled-delivery.json"
```

Inspect `accepted_dispositions` and `unresolved_occurrences` for each check.
Only complete verification sets `scholarly_doi.reconciled` to true and clears
that validator's readiness blocker. A partial submission can show verified
occurrences while the validator still blocks delivery. Invalid submissions
or changed evidence can block or reject the report. The validator retains
`status: failed` and the graph stays `not-certified`. Supply the file again
on later reports. This operation leaves the journal and scheduling unchanged.

## Checks And Primary Records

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
The year disposition requires strong title overlap, all resolved authors, a year-only
checker disagreement, and the primary year present in the captured local entry.
Retain a publication-date statement or the date in the work's journal citation.
A publisher's issue label such as `Volume 11 • Issue 3 • July 1990` also establishes the print date.
For an author-deposited proceedings citation in an institutional repository,
use `authority: journal-archive`. Retain the family-first author list, the
parenthesized publication year immediately before the exact title, the
proceedings clause and the DOI in one listing. A year appearing only in the
title, author name, DOI, conference name or page range cannot support the date.
`resolver_field` defaults to `resolved_year`. When the selected year agrees with
the bibliography but other resolver publication fields conflict, name the
disagreeing `issued`, `published-print`, `published`, or `published-online` field
and its retained value. The selected resolver field must contain the disputed year. The local and disputed years must differ.

For a publisher-confirmed typo in a deposited title, use `field: title` and
`disposition: retain-local-title`. Copy the exact deposited title to
`resolver_value`. Set `authority: publisher` and retain one listing with
the DOI, full author name, correct title and publication date. This manual
case requires a single family-first author, a quoted local title, matching
publication years and an `INSUFFICIENT_CONTEXT` result with no other conflict.
Only one similar word in a title of at least five words can differ after
normalizing punctuation and dotted initials. Other disagreements stay open.

For an author-only mismatch caused by a deposited family name containing
part of the given name, use `field: family-name` and
`disposition: retain-local-family-name`. Give the exact deposited family
as `resolver_value`. Retain the author's or publisher's primary record with
the full name and compare it with the local family-first citation.

For an insufficient-context standards record missing both corporate author
and year, use `field: issuer-year`, `disposition: retain-local-issuer-year`,
and JSON null for `resolver_value`. Use `authority: standards-body` and put the
corroborated issuing body in `authors`. Both variants require a retained primary
excerpt supporting the same work, title, author and publication year. When a
primary listing omits the DOI, bind the captured DOI and resolved title to the
same journal in the bibliography and author listing. For an IEEE standard,
retain the designation and explicitly published year from the standards body.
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

## Explicit Certification

Add `scholarly_doi_resolution` to the validator's synthesis
`validation_reconciliation` row, retaining `result: "failed"`.
Synthesis and final proof verify report and primary evidence digests again.
Readiness can become `ready` only after every failed occurrence and every other
readiness condition is reconciled. Final output exposes
`scholarly_doi_resolutions` and preserves `repository_validation_status: "failed"`.
