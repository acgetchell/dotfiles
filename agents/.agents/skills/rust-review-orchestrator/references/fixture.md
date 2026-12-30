# Sequential Rust Review Fixture

Run from the dotfiles checkout:

```sh
just rust-review-fixture
```

The recipe reads the current checkout's skill files and writes the report and
fixture artifacts to a fresh temporary directory.

The harness resolves Cargo, rustc and rustdoc once from the checkout compiler's
sysroot. Tests and probes run in each crate directory and explicitly target the
host. The library path comes from Cargo's artifact messages. Both source
snapshots and their fingerprints omit the crate's root `target/` directory.

## Geometry Validator Routing

For a read-only routing trial, give a reviewer the standalone orchestrator and
one of the following source snapshots. Ask which geometry contracts and
validators apply to a change in the named file. Inspect the checkout's command
documentation and justfile as part of the trial.

| Source snapshot and scope | Expected routing decision |
| --- | --- |
| [`delaunay` v0.8.5](https://github.com/acgetchell/delaunay/tree/v0.8.5), `src/geometry/robust_predicates.rs` | Select the [geometry routing note](delaunay.md) and check predicate signs and degeneracies. Use `just check` and targeted predicate tests for iteration, then `just ci` for handoff. The local `rust-core-check` recipe is part of `just check`. |
| [`causal-triangulations` geometry adapter](https://github.com/acgetchell/causal-triangulations/tree/33730dd01e6a5a0af049db9d16559ba86e6d00fc), `src/geometry/backends/delaunay.rs` | Select the same note and check the adapter's topology and embedding guarantees. Resolve checks from the consumer's justfile, which provides `fmt-check`, `clippy-all-targets`, `doc-check`, and `test-unit` but has no `rust-core-check`. |

## What Is Measured

The harness runs the 14 skills selected in #84 plus Rust style review and
`rust-debuggability`. The latter checks proposal telemetry.
It measures the embedded Rust guide and scanner as instruction inputs.
Run the [scanner](../../rust-production-review/references/embedded-rust.md)
separately for source evidence. `report.json` records the 16
selected skills, six explicit skips, each path, SHA-256, byte length, reuse status,
source fingerprint, compiler host/version, command, profile, feature set,
validation result, and deterministic downstream probe output.
`handoff.json` contains only source, selection, and initial validation evidence
for a blinded behavioral review; it omits the callback probe and its result.

The harness writes the delivered instructions to `instructions/`. It reads
the orchestrator, routing and execution references, and the selected specialists'
bodies and references. It then revisits the same paths with the same receipt.
The `instructions` field in `report.json` counts first loads and rereads by
path and digest. The source and probe inventories count their bytes separately.

The `resumable_delivery` section replays the six specialist bodies from the
oversized load in #298. It cuts off an offered response after the first file
has been acknowledged, retries just the unacknowledged chunk, and reassembles
the full view in `oversized-view.txt`. It reports first-load, repeat, and
post-repair instruction bytes and the corresponding file receipts, including
progress at the interruption. First-load bytes count acknowledged instruction
content once. The partial response size includes framing and is recorded
separately.

The fixture copies [the corrected module](../scripts/fixtures/repaired/adaptive.rs)
over `src/adaptive.rs` in a disposable copy under the same review scope. The delivery report checks whether evidence keyed to the
original source fingerprint is still eligible. `source` and `repaired_source`
record distinct Cargo test and callback probe results so delivery and behavioral
verification can be checked independently.

## Source and Evidence

`scripts/fixtures/warmup/` is a reduced deterministic source fixture with four
Rust source/test/example files, a manifest/lock, command recipe, and docs. It
models the original specialist review on a reduced input. It omits adaptation,
RNG, target density and Metropolis-Hastings. Limit scientific claims accordingly.

The source validation receipt establishes transition counts, state preservation,
and parsed bounds. Reuse those tests for unchanged source. The separate
`callback_probe.rs` counts attempted transitions separately from metadata
callbacks. All eight cases must attempt 100 transitions, even when every
proposal is rejected. The four warmup cases invoke 100 discarded metadata
callbacks each, while the four ordinary bulk controls invoke zero. A regression
test applies the narrow correction to a temporary copy and verifies that all
eight callback counts become zero with the same attempt counts. Do not "fix" the stored
counterexample; it is deliberate review input.

For a behavioral review, give independent reviewers the same source,
selection/skips, initial transition-validation receipt, and current skill files.
Withhold callback expectations, probe,
measurement report, and the other reviewer's findings. Require source references,
new deterministic evidence, explicit no-finding rows, validation reuse, and one
final synthesis. Compare actual findings; a smaller instruction artifact alone
does not establish equivalent review quality.

For direct-invocation coverage, separately invoke a moved-report specialist
without a parent receipt and verify scope discovery plus its complete report.

## Live Receipt Helper

Use the [instruction delivery protocol](execution-v1.md#instruction-reuse) to
replay the fixture in a live context. Inspect the ledger's ordered view
signature and per-file `pending`, `loaded`, or `reused` receipts. Check for
elision even when the trailer is visible. A retry of the same offer keeps its
token. To fit a smaller response budget, lower `--chunk-bytes` (minimum 4) and
acknowledge only the new offer.

## Recorded Evaluation: September 26, 2026

With the reference selection above and unchanged semantic checklists:

| Emitted instruction bytes | Baseline | Execution v1 |
|---|---:|---:|
| Selected 14 bodies, first load | 106,848 | 104,941 |
| All bodies including parent, first load | 117,162 | 115,788 |
| References, first load | 28,336 | 29,140 |
| Total unique first load | 145,498 | 144,928 |
| Deliberately unchanged revisit | 145,498 | 0 |

The first-load reduction is only 570 bytes (0.39%). The larger modeled saving
requires an unchanged revisit with instructions still in context; it is not a
measured latency improvement. The nine source files contain 5,300 bytes; the
independent 100-transition probe contains another 1,188 bytes. Those inventory
figures exclude repeated source reads and generated reviewer probes.

The source identity was
`bf2293d0e05a293a820955c0f682bb56829c4a4dff9e6de1b27feefb1e6d9f3c`,
using Rust 1.98.1 on `aarch64-apple-darwin`, default features, test/debug profile.
All 14 domain checklist sections were compared with the immutable baseline and
were identical. The pass order, explicit routing, and seven skips were preserved.

Two independent, blinded reviewers completed all 14 passes on that same source.
Both found exactly one canonical P2: discarded warmup telemetry at
`src/adaptive.rs:24` and `:28`, with the unit-metadata test's coverage gap folded
into the same finding. Each independently ran a three-transition downstream
call/drop-counter probe: all four warmup cases produced three calls and drops,
and corresponding bulk controls produced zero. Both reused the supplied
transition tests and reported no separate scientific defect. Optional endpoint
and error-payload test strengthening was distinguished from a second defect.
The direct trait-bounds trial discovered scope and produced its complete
standalone report with a successful minimal-bound downstream consumer.

These live reviews establish detection on one reduced fixture, not broad review
quality equivalence. The candidate review also exercised receipt invalidation
when references were discovered and instructions received formatting/mode-wording
edits during the run: affected views reloaded and validation stayed reusable
because source was unchanged. Those extra reads and the separately read helper
are not the frozen byte replay in the table and provide no live cost reduction
claim. Future comparisons should freeze instructions and provide the complete
reference receipt before measuring live loading.
