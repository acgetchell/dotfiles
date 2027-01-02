---
name: scientific-citation-audit
description: "Verify scientific citations, DOI metadata, algorithm provenance, and credit when references or scientific attribution are in scope."
---

# Scientific Citation Audit

Identify the authoritative bibliography for each claim from project guidance,
build inputs, citation keys and generator sources. It may be a BibTeX database,
a Markdown bibliography or references maintained in the document itself.
Treat generated lists as outputs. A working DOI can still credit the wrong paper.

## Before External Lookups

Treat unpublished research as confidential until the user confirms publication.
Check what each query or URL would disclose. Look up public citation metadata
without including unpublished context. Keep private or uncertain identifiers,
links and research details local unless the user explicitly authorizes their
disclosure. Network access alone grants no such permission. Use local evidence
and report any unresolved checks.

## Audit Workflow

1. Read agent, documentation, paper and release guidance. For a focused
   request, inspect the named citations, their claims and relevant bibliography
   entries. For a repository audit, include bibliography sources, `CITATION.cff`,
   manuscripts, README, active documentation and public API docs. Include
   archives only when requested.
2. Trace each in-scope method from code or docs to its nearest provenance
   pointer and the cited entry. Prefer primary sources for algorithmic credit.
   Flag missing credit or a missing required bibliography. If the project
   requires a shared list such as `REFERENCES.md`, check it even when the
   manuscript also lists references. Report conflicting ownership evidence.
3. Verify links, title, authors, venue, year and whether the cited work supports
   the claim. Distinguish missing credit, misplaced pointers and incorrect or
   dead citations. Call a reference orphaned only after checking all relevant
   active code and documentation.

## DOI Metadata Check

Read [`references/doi-validation.md`](references/doi-validation.md) only when
auditing Markdown DOI labels or verifying DOI metadata. A live link alone is
not evidence that the citation identifies the claimed work.

## Domain References

Read [`references/computational-geometry.md`](references/computational-geometry.md) only when auditing computational geometry, triangulation, mesh/topology, spatial-index, or robust-predicate credit. Do not load it for unrelated scientific fields.

## Editing Guidance

When citation fixes are explicitly authorized, read
[`references/editing-workflow.md`](references/editing-workflow.md) before
editing. Do not load it for review-only work.

When invoked directly without an exact parent result contract, read
[`references/standalone-report.md`](references/standalone-report.md).
Review-graph and documentation-orchestrator dispatches already own reporting.

Review outcomes: [typed contract](../review-graph/references/typed-results.md); read on rejection. Missing evidence stays blocked.
