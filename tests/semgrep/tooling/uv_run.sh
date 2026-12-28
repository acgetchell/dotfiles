#!/usr/bin/env bash

# ruleid: dotfiles.tooling.uv-run-locked
uv run pytest

# ok: dotfiles.tooling.uv-run-locked
uv run --locked pytest

# ok: dotfiles.tooling.uv-run-locked
uv run > >(cat) --locked python task.py

# ok: dotfiles.tooling.uv-run-locked
uv run --env-file <(printf 'NAME=value') --locked python task.py

# ruleid: dotfiles.tooling.uv-run-locked
UV_CACHE_DIR=.uv-cache uv run ruff check .

# ok: dotfiles.tooling.uv-run-locked
UV_CACHE_DIR=.uv-cache uv run --locked ruff check .

# ruleid: dotfiles.tooling.uv-run-locked
exec uv run pytest

# ok: dotfiles.tooling.uv-run-locked
exec uv run --locked pytest

# ruleid: dotfiles.tooling.uv-run-locked
"$uv_executable" sync

# ok: dotfiles.tooling.uv-run-locked
"$uv_executable" sync --locked
