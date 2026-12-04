---
name: jupyter-notebook-review
description: "Review or fix notebook reproducibility, cell identity, outputs, environments, and artifacts, including notebook tooling exercised by generated fixtures."
---

# Jupyter Notebook Review

Review notebooks as reproducible computational artifacts rather than scratchpads. Keep production logic in importable modules, CLIs, or examples; let notebooks orchestrate those APIs and interpret artifacts.

## Workflow

For notebook tooling exercised through [runtime-generated notebook fixtures](references/shared-notebooks.md#runtime-generated-notebook-fixtures), follow the fixture tests. For notebooks in the checkout, use the following steps.

1. Locate the named notebooks or use `rg --files -g '*.ipynb'`.
2. Inspect structure with `notebooks inspect`; follow [the shared workflow](references/shared-notebooks.md) for invocation and environment setup.
3. Read code through previews or `jq`, avoiding large outputs. Use `inspect --no-preview` to omit source text.
4. Review fresh-kernel order, paths, inputs, outputs, secrets, environments, and generated artifacts.
5. Edit with the consumer's notebook tools or `nbformat`, preserving existing IDs.
6. Run structured lint after changes. Execute only when runtime behavior or a generated artifact is in scope.
7. Give every code, markdown, and raw cell a unique, stable, descriptive ID following repository rules or lowercase kebab-case.
8. Clear outputs and execution counts unless the repository intentionally tracks rendered results.

## Conditional References

Load only references that match the notebook:

- Read [`references/dataframes-and-plotting.md`](references/dataframes-and-plotting.md) when reviewing dataframe pipelines, tabular I/O, Matplotlib, Plotly, or saved figures.
- Read [`references/hpc-and-headless.md`](references/hpc-and-headless.md) for remote servers, CI execution, Slurm, Open OnDemand, scratch storage, or notebook dependency setup.
- Read [`references/experiment-tracking.md`](references/experiment-tracking.md) only for MLflow, model training, hyperparameter sweeps, or comparable tracked experiments.
- Read [`references/binary-frontends.md`](references/binary-frontends.md) when cells invoke external binaries, wrap a library API as an engine, parse subprocess output, or must discover the repository root portably.
- In the `delaunay` repository, read [`references/delaunay.md`](references/delaunay.md) after repository instructions.

## Related Python Skills

Select focused skills independently when notebook cells contain substantial owned behavior:

- `python-parse-dont-validate` for invariant-bearing config, structured inputs, dataframe schemas, or subprocess results
- `python-scientific-review` for mathematical, numerical, statistical, geometric, or scientific validation logic
- `python-support-scripts` when notebook helpers become reusable release, benchmark, fixture, CI, or diagnostic scripts
- `python-cli-review` for a material user-facing argument or output contract
- `python-test-quality` for notebook-checker tests, fixture notebooks, or notebook-adjacent helper evidence
- `python-build-portability` for notebook dependency groups, optional extras, installed imports, or supported runtime/platform claims

Do not load every related skill merely because a notebook contains imports, assertions, or a subprocess call.

## Core Review

### Reproducible State

Check that cells run top-to-bottom in a fresh kernel. Put imports, deterministic paths, seeds, and configuration near the beginning. Remove dependence on stale variables, manual execution order, current timestamps, ambient environment variables, local usernames, or undocumented working directories.

Avoid package-install cells that mutate global environments. Prefer the repository's locked environment and named notebook commands.

### Notebook Structure

Keep cells concise and purposeful. Move reusable algorithms and long helpers into importable code. Group imports near the top, document interpretation rather than restating implementation, and preserve valid stable cell IDs across edits. Do not rename an existing ID merely to make it descriptive.

Flag hidden late imports, duplicated helpers, monolithic cells mixing I/O/computation/plotting, user-input validation through `assert`, broad exception swallowing, and import-time or cell-order side effects.

### Inputs And Invariants

Validate paths, file shapes, required columns, dtypes, optional values, and finite numeric inputs before computation or plotting. Use a small parser, `TypedDict`, frozen dataclass, enum/literal, or schema check only when the notebook carries a meaningful invariant. Keep passive display-only reports lightweight.

Route deeper domain modeling to `python-parse-dont-validate` and mathematical validity to `python-scientific-review` rather than duplicating those reviews here.

### Generated And Tracked Artifacts

Write ordinary execution output under `target/`, `$SCRATCH`, or another documented disposable location. Refresh tracked figures or reports only through a named repository workflow when the requested task includes that artifact.

Prefer one canonical tracked asset when documentation and papers consume the same figure. Let named refresh commands provide tracked destinations instead of hard-coding documentation paths in normal notebook cells.

### Output, Metadata, And Privacy

Flag committed execution counts or outputs unless policy requires them, huge embedded images, widget state, stale exceptions, missing or duplicate cell IDs, secrets, tokens, private records, absolute local paths, and machine-specific metadata.

Ensure human-facing output is intentional and machine-consumed data remains parseable. Do not print raw private records or secrets as diagnostics.

## Validation

Use the consumer repository's notebook commands and honor its deliberate
`research-repo-tools` pin. For a consumer without a pin, use the exact release
and isolated invocation in the [shared workflow](references/shared-notebooks.md).

- `notebooks inspect` provides compact repair diagnostics; `--json` gives a versioned inventory. Neither changes source or IDs.
- Repair structure before `check`, `lint`, or `advise`; inspection does not certify validity.
- `notebooks advise` applies configured warnings. `--strict` fails on warnings; plain-AST skips for IPython syntax remain informational.
- Run `notebooks lint` separately for native syntax, formatting, types, output policy, and hard failures such as `shell=True`.

Manually review `Popen` lifecycle timeouts and positional `section-N`/`step-N` IDs,
which shared heuristics miss. Honor consumer exceptions to the Polars preference.

Execute only when dependencies, cost, side effects, and requested scope make it
appropriate. Never treat successful execution as proof of scientific correctness
or portability.

## Output

Lead with reproducibility or privacy blockers. Cite notebook cells by number and ID where possible. Report structural, state, input, artifact, and environment findings; references and focused skills loaded; whether outputs were cleared; validators run; execution status; and any unavailable dependencies or runtime limitations.

Review outcomes: [typed contract](../review-graph/references/typed-results.md); read on rejection. Missing evidence stays blocked.
