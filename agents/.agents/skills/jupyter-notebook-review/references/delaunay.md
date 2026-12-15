# delaunay Notebook Review Notes

Use this reference when applying `jupyter-notebook-review` to the `delaunay`
repository. Follow the checkout's
[notebook policy](https://github.com/acgetchell/delaunay/blob/main/docs/dev/notebooks.md)
in `docs/dev/notebooks.md` together with `AGENTS.md`, `docs/dev/commands.md`,
and `docs/dev/docs.md`. Repository guidance takes precedence.

## Cell Identity

- Require every code, markdown, and raw cell to have a unique lowercase
  kebab-case ID of at most 64 characters.
- Preserve descriptive IDs when editing cells. Reject generated hexadecimal or
  UUID identifiers and positional names such as `cell-1`.
- Use `just notebook-check` as the authoritative repository validator. The
  structured checker owns presence, shape, length, and uniqueness; Semgrep adds
  qualitative guards for generated and positional names.

## Execution

- Use `just notebook-check` for routine lint-only validation. Linux and Windows
  CI keep this scope. On macOS, `just ci` also runs
  `just validation-doc-figures-check`, which executes only the validation
  notebook, regenerates PNGs under `target/`, and compares their bytes against
  the tracked set without publishing changes.
- Execute one notebook deliberately with `just notebook-execute <path>` only
  when runtime behavior or its artifact is in scope.
- Do not add an execute-all recipe or a permanent `slow/` notebook directory.
  Runtime depends on user-controlled parameters.

## Artifact Ownership

- Ordinary execution writes the executed copy and its report under
  `target/notebooks/notebooks/`. Generated figures and data go under
  `target/notebooks/<notebook-stem>/`. Leave the source notebook unchanged.
- Refresh tracked figures only with `just spherical-readme-hero` for the
  README or `just validation-doc-figures` for the validation docs.
- Keep canonical tracked figures under `docs/assets/`. Manuscripts belong to
  `acgetchell/Papers` and consume pinned snapshots with recorded provenance.
- Default notebook save paths to scratch output. Let named recipes provide
  tracked destinations through validated environment overrides; do not call
  `savefig` or `write_image` directly on `docs/assets/` or `docs/images/` paths.

## Handoff Validation

- Run `just notebook-check` for notebook source changes.
- Run the named refresh recipe only when the requested change includes the
  tracked artifact, then verify its documentation consumers.
- When notebook checker Python changes, also run the focused Python checks and
  tests selected by `docs/dev/commands.md`.
