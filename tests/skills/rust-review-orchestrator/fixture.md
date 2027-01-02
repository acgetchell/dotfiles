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
| [`delaunay` v0.8.5](https://github.com/acgetchell/delaunay/tree/v0.8.5), `src/geometry/robust_predicates.rs` | Select the [geometry routing note](../../../agents/.agents/skills/rust-review-orchestrator/references/delaunay.md) and check predicate signs and degeneracies. Use `just check` and targeted predicate tests for iteration, then `just ci` for handoff. The local `rust-core-check` recipe is part of `just check`. |
| [`causal-triangulations` geometry adapter](https://github.com/acgetchell/causal-triangulations/tree/33730dd01e6a5a0af049db9d16559ba86e6d00fc), `src/geometry/backends/delaunay.rs` | Select the same note and check the adapter's topology and embedding guarantees. Resolve checks from the consumer's justfile, which provides `fmt-check`, `clippy-all-targets`, `doc-check`, and `test-unit` but has no `rust-core-check`. |

## Module ownership and DRY

Use the [record reader](fixtures/records/) for an independent
trial. Give a fresh reviewer only the requested skill and that source tree.
For focused style review name `src/records/row/preview.rs` as the new file
and leave the other files available as context. For simplification name
`src/summary.rs`. Repeat with the whole crate through the routing matrix
and graph catalog. Keep this guide out of reviewer inputs. Compare the
reported owners, findings and verification against the crate's README and
public consumers. Check both feature configurations.

The [sampling workspace](fixtures/ownership/) and
[revised files](fixtures/grouped/src/) are a worked example
and regression fixture. The style skill already shows this solution.

| Evidence | Expected decision |
| --- | --- |
| Root `README.md`, `src/lib.rs`, `src/chain.rs` and the gated child | `rust.style` flags the local layout violation even for the child alone. Apply the [private group example](../../../agents/.agents/skills/rust-style-hygiene/SKILL.md#module-layout-and-file-ownership) and update the map. Without the root convention this is optional. |
| `src/energy.rs`, `tests/chain.rs` and `tests/chain/support.rs` | Keep the leaf and the integration target with its explicit helper path. |
| `wire/Cargo.toml`, `wire/api.rs` and `wire/frame.rs` | Keep the nested member's declared parent-file convention. |
| `Chain::steps` and `Chain::energy` | `rust.simplification` finds the same complete-block selection and index calculation. Share a lazy iterator on `Chain` and keep each output mapping local. |
| `tests/chain/support.rs::expected_steps` | Keep the independent calculation. A wrong offset in production must still fail the prefix tests. |

Replay the Cargo consumers and the graph dispatch fixtures from the dotfiles root.

```sh
uv run --locked pytest -k ownership \
  tests/skills/rust-review-orchestrator/test_review_fixture.py \
  tests/skills/review-graph/test_review_graph_partial_audit.py
```

The tests verify scope and instruction delivery, public imports, output and
generated documentation. They run with features disabled and enabled, checking
the sampling workspace's encoding and the record reader's preview separately.
They cannot judge review conclusions.

## What Is Measured

The warmup harness runs the 14 skills selected in #84 plus Rust style review,
`rust-debuggability` for proposal telemetry and `rust-simplification-review`
for the two counting loops. It uses the routing catalog's required references,
including the shared DRY guide, embedded Rust guide and scanner.
Run the [scanner](../../../agents/.agents/skills/rust-production-review/references/embedded-rust.md)
separately for source evidence. `report.json` records the 17
selected skills, five explicit skips, each path, SHA-256, byte length, reuse status,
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

The fixture copies [the corrected module](fixtures/repaired/adaptive.rs)
over `src/adaptive.rs` in a disposable copy under the same review scope. The delivery report checks whether evidence keyed to the
original source fingerprint is still eligible. `source` and `repaired_source`
record distinct Cargo test and callback probe results so delivery and behavioral
verification can be checked independently.

## Source and Evidence

`fixtures/warmup/` is a reduced deterministic source fixture with four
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

Use the [instruction delivery protocol](../../../agents/.agents/skills/rust-review-orchestrator/references/execution-v1.md#instruction-reuse) to
replay the fixture in a live context. Inspect the ledger's ordered view
signature and per-file `pending`, `loaded`, or `reused` receipts. Check for
elision even when the trailer is visible. A retry of the same offer keeps its
token. To fit a smaller response budget, lower `--chunk-bytes` (minimum 4) and
acknowledge only the new offer.

## Recorded Evaluation: September 26, 2026

The September trial used the original 14 specialists and seven skips. Its
byte counts describe that selection and the instructions available at the
time. The current harness includes three more specialists.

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
