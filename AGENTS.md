# Repository Agent Instructions

This repository is public dotfiles. Keep committed changes non-secret,
machine-portable, and scoped to reproducible defaults.

## Correctness and Regression Tests

- **Correctness is the acceptance criterion.** Passing tests alone do not
  establish behavioral or scientific validity. When a legitimate regression
  test fails, agents MUST correct the implementation while preserving the
  original input and intended behavior. Never weaken assertions, substitute
  easier fixtures, reduce coverage, skip the test, or replace expected success
  with accepted failure merely to obtain a green run. Change a test's contract
  only when independent evidence demonstrates that its mathematics, fixture,
  or expectation is wrong; explain that evidence and preserve meaningful
  regression coverage. Error handling and rollback are required safeguards,
  not substitutes for supported successful behavior.

## Python And Skill Validation

- Keep skill tests, regression fixtures and evaluation harnesses in
  `tests/skills/<skill-id>/`. The [installer](README.md#shared-agent-skills)
  links the entire skill directory, so keep only runtime resources under
  `agents/.agents/skills/<skill-id>/`.
- Prefer `uv run` over bare `python3` for Python tooling in this repository.
- Do not install packages into system or Homebrew Python just to run a repo
  check.
- For Codex skill validation, use the repository recipes. Substitute the
  desired skill directory for `review-graph` to check another skill.

```sh
just skill-check agents/.agents/skills/review-graph
just check-skills
```

- If `just` is unavailable, use the locked validator for one skill or the
  full checkout.

```sh
uv run --locked python scripts/skill_validate.py agents/.agents/skills/review-graph
uv run --locked python scripts/skill_validate.py --repository .
```

- Use `uv run --with <package> ...` for one-off Python helper dependencies that
  are not part of this repo's locked environment.
- If `uv` needs network access or cache writes outside the sandbox, request
  approval instead of falling back to global Python package installation.
- In tracked docs and instructions, prefer `$HOME`, `~`, or placeholders over
  committed absolute paths such as `/Users/<name>/...`.

## Markdown Validation

- Run `just markdown-check` to validate tracked and untracked Markdown files.
- Run `just markdown-fix` to apply safe rumdl fixes.

## Dotfiles Workflow

- Use `just` recipes as the primary command surface when they exist.
- Do not mutate git state unless explicitly requested.
- Do not edit local-only files such as `~/.codex/config.toml`,
  `~/.zshrc.local`, `~/.gitconfig.local`, or `Brewfile.local` from this repo.
