# Software DOI Reconciliation

Load only when an executed DOI validator needs canonical software metadata, or
when synthesizing that validator and its canonical follow-up. For project
software links, include the CFF file in the initial
[DOI request](../../scientific-citation-audit/references/doi-validation.md#review-graph-requests)
so the planner binds both inputs to a single report.

A canonical follow-up can supply missing context for an
`INSUFFICIENT_CONTEXT` software pointer. A conflicting DOI, publication
date, title or byline remains a failure. The original execution, report,
resolver fields and source capture must remain intact. Reconciliation binds
a separate check of the same source to that history.
Mixed scholarly and software reports follow the [scholarly path](scholarly-doi-reconciliation.md).

## Add A Canonical Follow-Up

Keep the original JSON report as a declared validator artifact with a
`content-sha256-v1` digest and an absolute path in its execution's
`artifact_paths`. If the original execution did not retain verifiable JSON,
this reconciliation is unavailable; do not manufacture a historical report.
Keep the native evidence, metadata, journal, and original report intact.

After workers finish, call `reconcile-validation-requirements` with its normal
`plan`, `source_state`, `artifact_store`, journal, dispatches, and current capture.
Supply a new required `validation_requirements` object using the full planning
schema and an additional binding:

```json
{
  "software_doi_rechecks": [{
    "requirement_id": "software-doi-canonical",
    "evidence_id": "validation:original-node",
    "execution_index": 0,
    "original_report": "/proof-store/original-dois.json"
  }]
}
```

Indices are zero-based within the accepted validator's `executions`. For
an initial or canonical check, set `doi_check` to the original Markdown and
canonical CFF paths. Provide a single absolute working directory and a
fresh external `isolation_root` in the planning requirement. Leave `commands`
and `allowed_artifacts` empty and `canonical_recipe` null. The planner
allocates the report and generates the complete `doi_plan`. Both checks
must bind the same Markdown digest and ordered DOI occurrences.
Keep both inputs in the captured source state.
The canonical checker report retains the CFF bytes. `compile-node` binds those
bytes to the regular-file identity in its source capture and retains that capture
for evidence reloads. Reports without retained bytes or a matching capture cannot
justify readiness; rerun the canonical check to obtain that evidence.

Use `doi-report-v2` for both the original and the follow-up. Each result names
its Markdown and applicable CFF capture by digest.
The reader verifies the capture table and its references before reconciliation
and checks the Markdown identity against the recorded source snapshot.

Follow the returned continuation paths. Accepted audits and validators remain;
only the additional check and downstream syntheses run. A reported `MISMATCH`
may justify a recheck, but cannot by itself justify readiness. No readiness
decision is made during this expansion.

When the failed validator is in the pre-review gate, the continuation binds the
new validator to that exact accepted failed execution. Only this follow-up can
run past that failure; unrelated early failures still block it. Semantic work
remains blocked until accepted canonical evidence satisfies the complete
reconciliation below. An exit-zero command alone is insufficient. The journal
retains the original failed status and binds the follow-up's compiled evidence;
replay and final proof verify both identities and reports again.

Start a fresh run when the original failed execution lacks this binding.

## Synthesis And Final Proof

Use the accepted reports to add `software_doi_resolution` to the original
validator's `validation_reconciliation` item, retaining `result: "failed"`:

```json
{
  "reason": "The links contain no bibliographic claims; canonical software identity matches.",
  "checks": [{
    "execution_index": 0,
    "original_report": "/proof-store/original-dois.json",
    "verification_evidence_id": "validation:canonical-node",
    "verification_execution_index": 0,
    "verification_report": "/proof-store/canonical-dois.json"
  }]
}
```

Account for every failed execution exactly once. The verifier checks both
reports against their accepted artifact digests, the same observed source
state and Markdown input, every DOI/line occurrence, unchanged resolved metadata,
and passing canonical identity whose CFF digest matches the captured bytes.
Reconciliation never compares that digest with the current CFF file.
A formerly failed occurrence must now have
`local_status: "INSUFFICIENT_CONTEXT"`, never a contradictory bibliography.
Missing metadata, wrong identities, resolution failures, other failed commands,
unexecuted commands, changed report bytes, and stale state cannot be excused.

Synthesis may inspect these specific DOI JSON artifacts; it still must not run
validators or reload complete predecessor review artifacts. The proof verifier
rechecks the binding at finalization. Final output preserves
`repository_validation_status: "failed"` and exposes `software_doi_resolutions`;
`repository_readiness` may be `ready` only when this reconciliation and all other
readiness conditions hold. Neither history nor source state is rewritten.

For synthesis, when the same report also contains primary-supported scholarly
date disagreements, use [scholarly DOI reconciliation](scholarly-doi-reconciliation.md).
This does not release the pre-review gate. That gate requires a passing
canonical recheck before semantic work can begin. The scholarly review's typed
mixed-report path can bind canonical software rows from an exit-1 follow-up
whose remaining failures are scholarly dates. Reconcile those remaining dates
for both validators; retain both failed executions.
