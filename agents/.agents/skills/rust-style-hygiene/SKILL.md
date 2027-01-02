---
name: rust-style-hygiene
description: "Review Rust module layout, file ownership, naming, imports and paths in focused or orchestrated reviews, including private code."
---

# rust-style-hygiene

Use this pass directly or in every orchestrated Rust code or example review.
Apply repository conventions to private implementations too. Flag cross-module
[DRY](../review-graph/references/dry.md) candidates for `rust-simplification-review`.
Distinguish optional preferences from correctness and release blockers.

## Scope

Run the [production check for embedded Rust](../rust-production-review/references/embedded-rust.md)
on scoped code and its generators, including fixture-only changes. Trace
literals, interpolation and patches to their compiler inputs. Return source
and consumer locations, risks, dispositions, coverage and limits for synthesis.

### Scope Modes

Default mode:

- Audit naming, imports, and path clarity in newly added or modified Rust code,
  including private implementation changes and code examples.
- Check [module layout](#module-layout-and-file-ownership) on both sides of
  additions, edits, deletions, moves and renames. For a child-only change,
  inspect its unchanged parent and crate root outside the diff as context.
  Ignore unrelated files.

Whole-repo baseline mode:

- Use when the user explicitly says "whole repo", "entire repo", "baseline audit", or similar.
- Audit naming, import placement, import grouping, redundant prefixes, and path clarity across every captured `.rs` file,
  including nested workspace members, build scripts, and fixtures.
- Check [file conventions](#repository-file-conventions) and
  [module layout](#module-layout-and-file-ownership) in each applicable crate
  and target in the captured inventory.
- Prioritize findings that affect public API names, repeated import/path friction, generated warnings, or readability in core modules.
- Do not require fixing every historical style issue in one pass; group low-risk cleanup separately.

### Repository File Conventions

Identify required file conventions from applicable repository guidance or a
maintained checker. Use the Rust inventory already captured for the review,
including selected fixtures and other files outside Cargo targets where the
rule applies. Prefer the repository's own checker. Reuse results that already
cover the applicable paths under the same rule and source state. Inspect paths
that lack matching checker evidence. Cite the repository rule and each affected
path.

Cargo and crate-root lints establish effective compiler policy. Require a
per-file declaration such as `#![forbid(unsafe_code)]` only where the repository
specifies it. Repeated headers in nearby files can guide discovery of a local
rule.

### Module Layout and File Ownership

Start at Cargo target roots, including explicit manifest paths, binaries,
examples and integration tests. Follow actual `mod` declarations, visibility,
`#[path]`, `cfg` and `cfg_attr` through each relevant configuration. Trace
generated sources to their owner. Confirm ownership before flagging matching
file and directory names. For example, `tests/chain.rs` can be a separate crate root
using helpers in `tests/chain/`.

Follow explicit project conventions. Rust permits both `foo.rs` with
`foo/` children and `foo/mod.rs`. Prefer the Delaunay layout where it fits.
Keep single-file modules as leaves. When a module gains children, declare the
group inline in the crate root or owning parent and keep implementations
together in purpose-named files. Avoid empty forwarding modules.

For example, private `src/chain.rs`
owns the model and step types and declares `src/chain/step_serde.rs`.
Move the types to `src/chain/model.rs` and `src/chain/step.rs`. In
`src/lib.rs`,
replace `mod chain;` with a private `mod chain { ... }` declaring those leaves
and the `#[cfg(feature = "serde")]` sibling. Re-export the types inside
the group so `pub use chain::{Chain, Step};` still works at the crate root.

Check sibling access, relative paths and restricted visibility after a move.
Preserve privacy, re-exports, feature gates, test coverage and doc links.
Update the owning file map. Route public import questions to
`rust-prelude-exports` and build combinations to `rust-build-portability`.

Cite the target, declaration and affected paths. Show the smallest safe
change and how to verify it. Cite a binding local rule for a violation.
Otherwise label a concrete navigation improvement optional. Keep intentional
exceptions and report unresolved ownership when evidence is incomplete.

---

## Requirements

### 1. Function Naming (Concise and Idiomatic)

Function names must be:

- concise
- descriptive
- idiomatic (snake_case)

Flag:

- overly long names (e.g., `compute_the_total_sum_of_all_elements`)
- redundant prefixes (e.g., `get_`, `process_`, `handle_` unless meaningful)
- names that repeat module context unnecessarily

Prefer:

- `sum` over `compute_sum`
- `normalize` over `normalize_data_values`
- `insert` over `insert_item_into_collection`

---

### 2. Path Usage (Short and Readable)

Prefer short imported paths when repetition harms readability, while preserving qualification when it disambiguates names, documents an uncommon origin, or keeps a one-off use clearer.

Flag repeated fully qualified paths inside functions when they obscure the operation or duplicate the same importable prefix.

Prefer:

- `use` statements + short names
- local clarity over global explicitness

---

### 3. Import Placement

Prefer imports at the narrowest module scope that remains clear and avoids repetition.

Flag repeated function-local imports, production-scope test imports, or broad module imports that create ambiguity or unused names.

Accept localized imports when they avoid namespace pollution, clarify trait-method activation, or isolate conditional compilation.

---

### 4. Import Organization

Imports should be:

- grouped logically (std, external crates, local modules)
- deduplicated
- minimal (no unused imports)

---

### 5. Performance-Sensitive Code (if applicable)

Avoid unnecessary imports or abstractions that obscure:

- hot paths
- tight loops
- numeric kernels

Clarity must not degrade performance reasoning.

---

## Output Format

### Summary

- PASS
- NEEDS IMPROVEMENT
- FAIL

### Findings

- Concrete, actionable issues with file and line or symbol references

### Suggested Fixes

- Specific renames
- Suggested `use` statements
- Suggested path simplifications

### Optional Improvements

- Non-critical cleanup suggestions

Review outcomes: [typed contract](../review-graph/references/typed-results.md); read on rejection. Missing evidence stays blocked.
