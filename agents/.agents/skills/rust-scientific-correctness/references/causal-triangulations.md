# causal-triangulations Scientific Correctness

Use this reference when applying `rust-scientific-correctness` to `causal-triangulations` or related CDT simulation code. Always read applicable `AGENTS.md`, required reviewer guidance, and relevant scientific-basis assumptions and model limitations; current repository contracts override stale details here. Load foliation/topology guidance for slice or connectivity changes, move guidance for local edits and action deltas, and Metropolis/ensemble guidance for proposal probabilities, acceptance, or sampling claims. Follow nearby dependencies across those boundaries; local moves that affect proposal-site counts require both move and Metropolis context. Broaden uncertain scope while retaining the complete scientific checklist and independent evidence.

## Scientific Contracts

- Review the currently documented 1+1-dimensional model without generalizing its identities or guarantees to future 2+1 or 3+1 work.
- Preserve topology, boundaries, slice structure, foliation labels, adjacent-slice causality, strict Up/Down simplex classification, and toroidal spatial/time wrap-around.
- Preserve the documented count changes of local `(2,2)`/`EdgeFlip`, `(1,3)`, and `(3,1)` moves, and require planned and reported action deltas to agree with full recomputation.
- Preserve proposal-before-mutation ordering, the actual proposal-site universe, inverse-family probability corrections, self-loop handling, and failure-atomic rollback.
- Treat the Delaunay backend as an initialization and checked-edit substrate rather than a sampled physical constraint; evolved CDT states need not retain the empty-circumsphere property unless the model explicitly changes.
- Identify the ensemble from the selected run's action configuration and the checkout's `docs/scientific-basis.md` (Volume Fixing).
  The default has zero bias and samples the grand-canonical, unfixed-volume ensemble. Periodic 1+1 chains can opt into a quadratic
  triangle-count bias, including the finite-volume benchmark and external validation runner. Check their configured target and strength.
  Both ensembles allow volume-changing proposals. Interpret volume drift against the selected action; a finite bias permits excursions from the target.
- Apply closed-torus count identities and critical-coupling conversions only under their documented closed 1+1 convention; open strips have boundary corrections.

## Independent Evidence

- Independently traverse vertices, edges, faces, labels, and slice subgraphs to check counts, Euler characteristic, connectivity, causality, and strict simplex classification.
- Compare each move's recorded counts and action delta with full before/after recomputation. For a biased chain, check the physical term and
  the fixing term `strength * (N2 - target_n2)^2` separately, then check their combined delta. A volume-preserving move has zero fixing
  delta. A move from the target to two triangles above it adds four times the strength to the fixing action.
- Apply a move and valid inverse on small fixtures and compare canonical combinatorial state, topology, foliation, action, and cached summaries.
- On enumerable small triangulations, independently construct proposal-site sets and transition probabilities; verify multiplicities, self-loops, target invariance, and detailed balance where claimed.
- Compare local eligibility and invariant checks with independent full-state validation across repeated mixed moves.

## Adversarial Regimes

- Minimum legal slices and volumes, nonuniform profiles, open boundaries, and spatial or temporal toroidal seams.
- Sites editable by the geometry backend but invalid under topology, foliation, causality, or simplex-classification constraints.
- Missing labels, stale proposal or invariant caches, zero reverse-site counts, empty move families, and failure after partial mutation or refresh.
- Extreme finite couplings or temperatures and long unfixed-volume runs near shrinkage or growth regimes.

## Reproducibility And Claim Checks

- Compare chunked continuation with uninterrupted seeded runs when checkpoints preserve triangulation, sampler state, proposal and acceptance RNGs, counters, and action configuration.
- Keep no-site self-loops, invalid-site rejections, Metropolis rejections, hard failures, and accepted transitions distinct in traces and claims.
- Do not infer detailed balance, ergodicity, mixing, continuum scaling, or physical validity from one seeded valid run.
- State topology, boundary conditions, couplings, temperature, move weights, seed policy, sweep definition, and volume-bias mode in scientific comparisons.
  For the finite-volume benchmark, distinguish the biased sampling run from measurements conditioned on an exact triangle count.
- Do not describe the evolved ensemble as Delaunay or fixed-volume unless those constraints are explicitly added to the sampled model.
