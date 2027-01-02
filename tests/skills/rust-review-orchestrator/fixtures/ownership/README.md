# Sampling workspace

The root library exposes `Chain` and `Step` at the crate root. Each complete
block of four samples contributes its second value and original zero-based
index. Energy reports square the selected values.

## Module conventions

In the root library, declare groups inline and keep implementation files
as leaves. Keep the file map in `src/lib.rs` current.

The `wire` member uses a separate convention. Keep the parent implementation
in `name.rs` and child files under `name/`.
