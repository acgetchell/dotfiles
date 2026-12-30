# delaunay Routing Notes

Use this reference when `rust-review-orchestrator` is running in the `delaunay`
crate or closely related computational-geometry code.

## Repository Guidance

- Read the checkout's `AGENTS.md` and command documentation. Confirm recipe
  names and what they cover in its justfile.
- For core Rust changes in `delaunay`, follow the matrix in `docs/dev/commands.md`.
  Run `just check` and the targeted tests for the changed behavior during
  iteration, then `just ci` for local handoff. The crate's `just rust-core-check`
  supplies the formatting, Clippy, rustdoc, and Semgrep portion of `just check`.
- In a geometry consumer, select its documented checks and affected tests. Use the
  [focused validator fallbacks](check-routing.md#focused-validators) for any
  uncovered behavior.
  Run the consumer's full gate when public API and core invariants change
  together, mutation/topology/numerical changes are broad, or its guidance
  requires it.

## Review Emphasis

- Preserve the validation hierarchy: local validity, combinatorial consistency,
  intrinsic topology, embedding validity, and geometric predicates are separate
  responsibilities.
- Keep intrinsic simplex dimension distinct from ambient embedding dimension.
- Treat robust predicate sign behavior, exact fallbacks, deterministic
  degeneracy handling, adjacency, manifold, Euler characteristic, and topology
  guarantees as correctness constraints.
- Prefer fixes that preserve typed errors and layer-specific diagnostics over
  fast boolean shortcuts.
- For diagnostic controls, select `rust-debuggability` and use its
  [Delaunay regression scenarios](../../rust-debuggability/references/delaunay.md)
  for the affected operation.
