# TypeSafe Routing Experiment

## Current Disposition

The completed [shadow evaluation](../../../../../docs/typesafe-shadow-evaluation.md)
and [threshold evaluation](../../../../../docs/typesafe-threshold-evaluation.md)
did not justify adoption. [#74](https://github.com/acgetchell/dotfiles/issues/74)
is closed as not planned. The opt-in harness and records remain available for
a future pinned model or question revision under
[#75](https://github.com/acgetchell/dotfiles/issues/75); the upstream TypeSafe
agent skill is no longer vendored.

Existing cases and their original split labels are historical regression and
development data. For a new adoption evaluation, freeze the candidate, questions,
thresholds, budgets, and comparative success rule before collecting fresh source
scopes and independently reviewed held-out labels. Freeze ordinary coordinator
decisions before candidate inference, compare the same source and catalog, and
disclose differences in instruction context. Ordinary CI stays offline; live
calls require explicit authorization. Semantic evidence acceptance needs its
own evaluation before any model judgment can influence acceptance.

## Experiment Workflow

Use this workflow when a TypeSafe applicability comparison is requested. Jev
runs in shadow mode: ordinary routing, mandatory nodes, validation, and proof
acceptance continue to control execution. No experimental response is a routing
override or proof of semantic correctness.

## Run The Pilot

From the dotfiles checkout, inspect the synthetic development inputs offline:

```sh
just review-routing-experiment
```

Make the three development requests with an injected credential:

```sh
just typesafe-local 'op://<vault>/<item>/<field>' \
  just review-routing-experiment --live
```

In a cloud environment that already supplies `TYPESAFE_API_KEY`, use
`just review-routing-experiment --live` directly. The client honors the HTTPS
proxy. It neither follows redirects nor persists credentials or raw responses.
Each invocation gets a new external artifact directory. Retries default to zero;
a failed attempt is recorded and ordinary graph routing continues.

Live runs reserve their worst-case budget before sending any request. Configure
`--max-requests`, `--max-retries` (0–3 per case), `--max-input-tokens`, and
`--max-cost-usd`; defaults are 12 attempts, zero retries, 768,000 input tokens,
and $1. The token reservation uses the published 64,000-token request maximum,
including every possible retry. It is not a tokenizer estimate or a smaller
per-request context limit. Over-budget suites fail before inference. Each
failed/interrupted attempt retains its reservation because billing may be unknown.
`budget.json` retains limits and the dated rate card. Limits apply to one
invocation; account for earlier invocations separately when sharing a budget.

Optional retries apply only to timeouts, connection failures, rate limits, and
HTTP 500/502/503/504, with bounded exponential waits. Every attempt has its own
result and ledger entry. The final result never erases failed attempts. Protocol
errors, malformed/partial answers, or a changed model are not retried.

The portable skill entrypoint is
`uv run python "$SKILLS_ROOT/review-graph/scripts/review_graph_routing_experiment.py"`.
Use the graph's [Python environment](python-environment.md) and sibling modules.

The default model is pinned to `jev-1.13.0`. The dated rate card estimates input
cost from provider-reported usage; output is currently free. A different returned
model fails the comparison and leaves cost unavailable. Check [TypeSafe models](https://docs.typesafe.ai/models)
before updating the model and rate card together.

## Compare A Real Scope

Use `--input <case.json>` with the shape in
[`routing_pilot.json`](../scripts/fixtures/routing_pilot.json). Supply the actual
review request, source text, relevant dependency context, and explicit completeness
flags. Record the current selector's decisions before examining Jev's answers.
The same frozen scope should be available to both methods; document extra context
seen by either method. Never silently truncate or omit dependencies to fit a limit.
The pilot rejects scopes above 32 KiB and requests above 96 KiB; these conservative
byte limits are not token estimates.

Use `--plan <plan.json>` to import the existing graph's routing decisions instead
of manually entering a baseline. The input may be a plan or bootstrap bundle.
The plan digest is retained, but importing a plan does not independently verify
that its source capture matches the supplied text. Establish that correspondence
before treating the comparison as controlled evidence. Unconsulted, blocked, and
excluded baseline entries remain unknown, not negative labels.

Every catalog leaf receives its own Noul question in one request, including leaves
outside path-matched language surfaces. Source context is shared; questions contain
the skill name and catalog semantic triggers. Syntheses, routers, and independent
review remain graph-owned. The packet retains catalog and skill digests, prompt
version, exact request, baseline, labels, and response model. Baseline judgments
and expected answers are never sent to Jev.

The primary report includes every candidate at or above
`--inclusion-threshold` (default **0.5**) and lists selected catalog IDs and
disagreements with known baseline decisions. It separately retains a descriptive
probability band: at/below 0.2, at/above 0.8, or ambiguous between them. The band
does not override the inclusion cutoff. Neither is calibrated or correctness
evidence. Incomplete context, stale response bindings, failed or partial answers
leave all selections unknown, including in threshold sweeps; unknown is not a
negative selection. Failure reasons distinguish timeouts, rate limits, transport,
protocol, and response-validation problems without exposing response text.

The comparison includes a stable 20% agreement sample for adjudication. Omitted
or null expected labels are unknown; null labels retain unresolved ownership.
The original synthetic pilot labels and baseline share an author and remain
provisional. Later independent labels must retain their provenance separately
instead of rewriting the original evidence or claiming held-out accuracy.

Quality counts separately compare Jev, the supplied baseline, and deterministic
path projection alone against available labels. Unknown expected labels are excluded.
A missing prediction for a known positive stays in the denominator and lowers
the recall bound when there are true positives. These pilot metrics cover only
available labels. Path projection is one component of the ordinary selector.

## Evaluate A Coordinator Assessment Band

Use an explicit candidate policy when evaluating higher inclusion thresholds:

```sh
just review-routing-experiment --input <frozen-suite.json> --split held-out \
  --inclusion-threshold 0.7 --coordinator-floor 0.5
```

This prepares an offline experiment. Add `--live` only for an authorized service
run with the desired budget limits. Scores at or above 0.7 are advisory
suggestions; scores at or above 0.5 and below 0.7 require coordinator assessment.
The lower boundary is inclusive and the upper boundary exclusive. Other scores
are not suggested by this experimental policy. Ordinary routing remains
authoritative for every required reviewer, regardless of these scores.

The primary selection and quality fields still report the pure inclusion cutoff.
`coordinator_assessment` separately records the combined advisory decisions,
pending IDs, and label-relative quality. Pending or explicitly unresolved
coordinator decisions remain null, never negative. Unusable service evidence
leaves every advisory decision unknown; coordinator input cannot rehabilitate a
failed, stale, or partial response.

After the call, give a fresh coordinator the frozen source, relevant skill
context, and borderline candidate identities. Withhold expected labels and model
probabilities until its decisions are frozen. Preserve its reads, elapsed work,
reasoning, and unavailable token/cost measurements. The assessment JSON must copy
the exact `packet_digest`, `result_digest`, `inclusion_threshold`, and
`coordinator_floor` from the report's `coordinator_assessment.binding`. It must
include `decisions` mapping every borderline ID to true, false, or null, and
`reasons` mapping those same IDs to nonempty explanations. Extra or omitted IDs,
changed bindings, and changed thresholds are rejected.

Apply those judgments offline into a new report:

```sh
just review-routing-experiment --replay-case <saved-case> \
  --inclusion-threshold 0.7 --coordinator-floor 0.5 \
  --coordinator-assessment <frozen-assessment.json>
```

Changing a threshold after inspecting labels is tuning. Freeze the new policy
before collecting fresh cases and labels, retain the original development
results, and evaluate the candidate once on the reserved cases. Report accuracy,
precision, missed applicable concerns, unnecessary selections, and unresolved
labels separately. A high accuracy dominated by irrelevant candidates does not
demonstrate useful coverage; threshold changes do not reduce the cost of already
batched API questions. Promotion still requires evidence of complete review value.

## Replay And Threshold Sweeps

The report also sweeps inclusion cutoffs of 0.1, 0.2, 0.35, 0.5, 0.65, and 0.8.
Each cutoff includes every skill at or above that probability. Compare selection
counts and labeled errors; a missing specialist generally costs more than an extra
review, but extra reviews still contribute to the total budget. These alternatives
do not alter the shadow execution policy. Reassess stored probabilities for free:

```sh
just review-routing-experiment --replay-case <experiment-case-directory>
```

Replay verifies the saved input digest, writes a new comparison, and records no
new API usage. It does not modify prior reports or relabel the held-out split.

`--split held-out --live` runs only the reserved split. Freeze prompts and
thresholds before using it; inspecting or tuning against its outcomes consumes
that holdout. Expand with independently labeled real cases before promoting Jev
to routing control. This runner deliberately provides no promotion switch.

## Account For The Whole Graph

Set `REVIEW_GRAPH_USAGE_LEDGER` to `<proof-store>/usage.jsonl` for graph runtime
commands. Keep the ledger outside the reviewed checkout. In stateless shells,
set `"environment": {"REVIEW_GRAPH_USAGE_LEDGER": "/tmp/example-proof/usage.jsonl"}`
in the bootstrap `--python-runner` policy alongside any existing cache settings.
The frozen runner includes the assignment in generated commands. Execute
and record those commands verbatim. A separate export, another variable,
a changed destination or an added shell operation loses that binding.
Only instrumented runtime operations write timings. For standalone inputs
that do not identify the reviewed checkout, set `REVIEW_GRAPH_REPOSITORY_ROOT`
to its absolute path if the proof store is in another Git worktree.
The ledger stores timestamped `started` and `finished` events. Each completion
contains the full measurement fields, with unknown values recorded as JSON null.
Use a fresh ledger when a saved file contains unsupported event fields.
Its totals cover only new attempts. Combined accounting is incomplete for
attempts recorded in the excluded file.
Each operation records a start and completion with measured wall time;
failure and interruption do not erase earlier work. Its zero model cost applies
only to the deterministic process and excludes coordinator inference and compute.

For coordinator/model stages, use `review_graph_usage.py start` before work and
`finish` afterward. Use stages such as `routing-baseline`, `specialist:<node-id>`,
`validation:<node-id>`, `synthesis:<node-id>`, and `proof-coordination`. Keep the
returned attempt ID. Supply actual provider/tool usage when exposed; otherwise
use null counts and `measurement_source: "provider usage unavailable"`.
Do not derive request tokens from account-wide allowance changes or byte counts.
Each retry or fallback needs its own attempt; imported baseline measurements are
reference data and must not be counted as new requests when replaying comparisons.

`finish --usage JSON_FILE` requires a UTF-8 JSON **file path**, not inline JSON.
The file accepts `input_tokens`, `output_tokens`,
`cached_input_tokens`, `elapsed_seconds`, `cost_usd`, `cost_basis`
(`measured`, `estimated`, or `unavailable`), and required `measurement_source`.
Token counts must be nonnegative integers; elapsed time and cost must be
nonnegative finite numbers. Missing numeric fields remain null (unknown), not
zero. `cost_basis: "unavailable"` requires null cost; `measured` or `estimated`
requires a numeric cost. Estimated cost must identify its rate source;
subscription allowance is not an API invoice. Batched per-question costs are not
measured and are not allocated by this runner.

For unavailable provider measurements, save this complete minimal example as
`<proof-store>/usage.json`:

```json
{
  "input_tokens": null,
  "output_tokens": null,
  "cached_input_tokens": null,
  "elapsed_seconds": null,
  "cost_usd": null,
  "cost_basis": "unavailable",
  "measurement_source": "provider usage unavailable"
}
```

```sh
just review-usage finish --ledger <proof-store>/usage.jsonl --id <attempt-id> \
  --status succeeded --usage <proof-store>/usage.json
```

`just review-usage finish --help` includes the same example and field rules.
Retrying a completion with the same status and measurements preserves the
original record. A conflicting retry fails without changing the ledger.
Unreadable files, invalid JSON, and invalid fields produce distinct sanitized
diagnostics without printing submitted values or file contents. Invalid input
does not append a completion event.

```sh
just review-usage report <proof-store>/usage.jsonl <experiment-case>/usage.jsonl
```

Include the compact stage/provider totals, unknown measurements, and unfinished
attempt count in the graph's final report, even for blocked or abandoned work.
Compare total cost only when baseline, retries, fallback, and downstream review
coverage are accounted for. A cheap routing call alone does not establish savings.
