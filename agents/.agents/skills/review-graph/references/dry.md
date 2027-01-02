# DRY across languages

Use this guide directly or in a coordinated review. Ask which decisions
would need to change together if a requirement changed.

## Find the owner

Before adding logic, look for an existing implementation, a supported
standard library facility or shared project tooling. Trace callers across
files and language boundaries. Compare decisions, transformations, traversal
and indexing, defaults, error mapping and configuration even when names,
syntax or control flow differ.

In a focused change, follow the affected behavior to unchanged owners and
consumers. For a whole-repository review, compare implementations across the
captured inventory, including tests, examples, benchmarks, scripts and docs.
Use the supplied scope. Record relevant context and any gaps in evidence.

## Share only what changes together

Reuse the existing owner or extract the smallest common operation. Leave
different policies at the call sites. For example, two reports take the
middle sample of each complete triple and retain its original index. Share
one iterator over those index/value pairs. Let one caller format the value
and the other square it. Test multiple triples and an incomplete tail.

**Keep** an independent test that calculates expected indices from the
specification. Calling the production iterator to build expectations would
let the same indexing defect pass on both sides. Preserve regression inputs,
distinct contracts, error order, side effects and measured hot paths. Explain
a `Keep` when sharing would weaken correctness, clarity or performance.

When a Python CLI, a shell installer and a setup guide repeat the same
version pins, have both programs read the project's version manifest
and link the guide to it. Check defaults and overrides. Preserve deliberately
different compatibility floors.

## Verify the decision

For each finding, name the repeated behavior, cite the affected paths and
symbols, recommend one owner and the smallest safe change, and explain how
to validate each consumer. Check the resulting diff for new duplication,
including helpers that recreate an existing operation. In routed reviews,
report through the assigned owner and reuse accepted evidence in synthesis.
