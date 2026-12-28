# shellcheck disable=SC2148
# Justfile for dotfiles validation.

set shell := ["bash", "-euo", "pipefail", "-c"]

export UV_CACHE_DIR := env_var_or_default("UV_CACHE_DIR", ".uv-cache")
semgrep_environment := env_var_or_default("UV_PROJECT_ENVIRONMENT", justfile_directory() / ".venv")
semgrep_bin := semgrep_environment / (if os() == "windows" { "Scripts" } else { "bin" })
export PATH := semgrep_bin + (if os() == "windows" { ";" } else { ":" }) + env_var("PATH")

# RRT python fix includes negative scanner fixtures. Only fix production and test sources here.
python_fix_inputs := "--include 'agents/.agents/skills/*.py' --include 'agents/.agents/skills/*.pyi' --include 'scripts/*.py' --include 'scripts/*.pyi' --include conftest.py"
review_contract_tests := "agents/.agents/skills/review-graph/scripts/test_review_graph_contracts.py"
# Match Dependabot's workflow-only inventory; no local composite actions exist.
actions_inputs := quote(".github/workflows")
# Named PyPI supplier in dependency-sources.toml.
supplier_update := "tooling"
cargo_update_version := "22.1.8"
cargo_version_pattern := '[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?'
# Bootstrap mirror of the rust-just release selected by RRT in uv.lock.
just_version := "1.59.0"
# Bootstrap without Python; pyproject.toml is the single uv pin authority.
uv_version := `sed -nE 's/^required-version = "==([0-9]+\.[0-9]+\.[0-9]+)"$/\1/p' pyproject.toml`

[default]
[private]
default: help

# List available recipes without starting a validation or installation.
help:
    @just --justfile {{ quote(justfile()) }} --list

_ensure-brew:
    #!/usr/bin/env bash
    set -euo pipefail
    command -v brew >/dev/null || { echo "'brew' not found. See https://brew.sh"; exit 1; }

_ensure-just:
    #!/usr/bin/env bash
    set -euo pipefail
    resolved="$(command -v just 2>/dev/null || true)"
    actual="$(just --version 2>/dev/null | grep -oE '{{ cargo_version_pattern }}' | head -1 || true)"
    if [[ "$actual" != "{{ just_version }}" ]]; then
        echo "'just' resolves to '${resolved:-missing}' at version '${actual:-missing}', expected '{{ just_version }}'." >&2
        echo "   Install with: cargo install --locked just --version {{ just_version }}" >&2
        exit 1
    fi

_ensure-uv:
    #!/usr/bin/env bash
    set -euo pipefail
    resolved="$(command -v uv 2>/dev/null || true)"
    actual="$(uv --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1 || true)"
    if [[ "$actual" != "{{ uv_version }}" ]]; then
        echo "'uv' resolves to '${resolved:-missing}' at version '${actual:-missing}', expected '{{ uv_version }}'." >&2
        echo "   Install or upgrade Homebrew uv to {{ uv_version }}." >&2
        exit 1
    fi

_ensure-semgrep:
    @test -x {{ quote(semgrep_bin / (if os() == "windows" { "semgrep.exe" } else { "semgrep" })) }} || { echo "Run just python-sync to restore the locked Semgrep environment." >&2; exit 1; }
    @uv sync --locked --group dev --check || { echo "Run just python-sync to restore the locked Semgrep environment." >&2; exit 1; }

action-lint: _ensure-uv
    uv run --locked --group dev research-repo-tools files run --include '.github/workflows/*.yml' --include '.github/workflows/*.yaml' -- actionlint

# Read-only pin consistency in the provisioned environment, without network or sync.
actions-check: _ensure-uv
    uv run --locked --no-sync --no-python-downloads --offline research-repo-tools actions check --policy .github/action-updates.toml {{ actions_inputs }}

# One allowlist for both local validation and the GitHub settings payload.
workflow-allowlist-check: _ensure-uv
    uv run --locked --group dev research-repo-tools actions allowlist --policy .github/settings/actions-selected.json {{ actions_inputs }}

brew-check: _ensure-brew
    HOMEBREW_NO_AUTO_UPDATE=1 brew bundle check --file="$PWD/Brewfile"

[confirm("Uninstall Homebrew formulae and casks not declared in this repository's Brewfile, then run brew cleanup?")]
brew-cleanup: _ensure-brew
    HOMEBREW_NO_AUTO_UPDATE=1 brew bundle cleanup --force --file="$PWD/Brewfile"
    HOMEBREW_NO_AUTO_UPDATE=1 brew cleanup

brew-cleanup-preview: _ensure-brew
    #!/usr/bin/env bash
    set -euo pipefail
    status=0
    output="$(HOMEBREW_NO_AUTO_UPDATE=1 brew bundle cleanup --file="$PWD/Brewfile" 2>&1)" || status=$?
    printf '%s\n' "$output"
    if (( status == 0 )); then
        exit 0
    fi
    if (( status == 1 )) && [[ "$output" == *'Run `brew bundle cleanup --force` to make these changes.'* ]]; then
        exit 0
    fi
    exit "$status"

brew-install: _ensure-brew
    brew bundle install --file="$PWD/Brewfile"

# Run the early review guards and static checks during iteration.
check: python-sync test-review-contracts _check-policy
    @echo "Checks complete!"

# Stop on inexpensive policy failures before starting either independent lane.
[private]
_check-policy: shell-check git-config-check justfile-fmt-check toml-check yaml-check markdown-check github-actions-check check-skills python-check

# Scanner outputs and pytest temporary outputs do not overlap.
[parallel]
[private]
_check-execution: _check-semgrep test-python

# Serialize the scanner and its fixture harness in their shared environment.
[private]
_check-semgrep: semgrep semgrep-test

check-skills: _ensure-uv
    uv run --locked python scripts/skill_validate.py --repository .

# Run the full validation suite, including Semgrep and the remaining Python tests.
ci: check _check-execution
    @echo "CI checks complete!"

fix: justfile-fmt python-fix yaml-fix markdown-fix
    @echo "Fixes complete!"

git-config-check:
    git config --file git/.gitconfig --list >/dev/null

github-actions-check: action-lint actions-check workflow-allowlist-check zizmor
    @echo "GitHub Actions checks complete!"

justfile-fmt: _ensure-just
    just --fmt

justfile-fmt-check: _ensure-just
    just --fmt --check

markdown-check:
    just tools-run --tool rumdl -- research-repo-tools files run --include '*.md' -- rumdl check --deny-config-warnings --

markdown-fix:
    just tools-run --tool rumdl -- research-repo-tools files run --include '*.md' -- rumdl check --fix --deny-config-warnings --

[confirm("Apply captured macOS defaults (Dock, Finder, keyboard, trackpad) while leaving native window tiling unchanged, then restart Dock/Finder?")]
macos-defaults:
    bin/macos-defaults.sh

[confirm("Apply captured macOS defaults and let an installed Rectangle Pro take over edge tiling by disabling native macOS edge-drag gestures?")]
macos-defaults-rectangle-pro:
    bin/macos-defaults.sh --rectangle-pro-takeover

python-check: _ensure-uv
    uv run --locked --offline --no-sync --no-python-downloads python scripts/rrt_release.py check
    uv run --locked --group dev research-repo-tools python check

python-baseline-check: _ensure-uv
    uv run --locked --no-sync --no-python-downloads research-repo-tools toolchain python-check

python-ci: python-check test-python
    @echo "Python checks complete!"

python-fix: _ensure-uv
    uv run --locked --group dev research-repo-tools files run {{ python_fix_inputs }} -- ruff check --fix --no-fix-only --
    uv run --locked --group dev research-repo-tools files run {{ python_fix_inputs }} -- ruff format --

python-fixture-lint: _ensure-uv
    uv run --locked --group dev research-repo-tools files run --include 'tests/semgrep/*.py' --include 'tests/semgrep/*.pyi' -- ruff check --no-fix --no-fix-only --

python-sync: _ensure-uv
    uv sync --locked --group dev
    # A satisfied project environment can coexist with an empty UV_CACHE_DIR.
    UV_NO_SYNC=false uv run --locked --isolated --only-group tooling python -I scripts/import_probe.py tooling

python-typecheck: _ensure-uv
    uv run --locked --group dev research-repo-tools python typecheck

# Python 3.15's statistical profiler; forward its run/attach/dump/replay options.
[positional-arguments]
python-profile +args: _ensure-uv
    uv run --locked python -m profiling.sampling "$@"

# Deterministic tracing works without sampling's process-memory permissions.
[positional-arguments]
python-profile-tracing +args: _ensure-uv
    uv run --locked python -m profiling.tracing "$@"

# Isolated JIT off/on trials using the existing planner/publication fixture.
python315-benchmark repeats="7" scale="20": _ensure-uv
    uv run --locked python scripts/python315_benchmark.py --repeats {{ quote(repeats) }} --scale {{ quote(scale) }}

# Review committed and local changes and verify coverage against the base.
review base="origin/main": _ensure-uv
    uv run --locked --only-group tooling --inexact python -I agents/.agents/skills/local-validation/scripts/review_coverage.py --base={{ quote(base) }}

# Review only staged, unstaged, and non-ignored untracked changes with CodeRabbit.
review-uncommitted: _ensure-uv
    uv run --locked --only-group tooling --inexact python -I agents/.agents/skills/local-validation/scripts/review_coverage.py --uncommitted

# Recheck retained coverage of the outgoing changes offline, without calling CodeRabbit.
review-coverage base="origin/main": _ensure-uv
    uv run --locked --offline --only-group tooling --inexact python -I agents/.agents/skills/local-validation/scripts/review_coverage.py --check --base={{ quote(base) }}

# Sequential Rust review instruction accounting and deterministic callback evidence.
rust-review-fixture: _ensure-uv
    uv run --locked python agents/.agents/skills/rust-review-orchestrator/scripts/review_fixture.py

# Include every production path matched by semgrep.yaml and the shared workflow rules.
semgrep: _ensure-uv _ensure-semgrep
    #!/usr/bin/env bash
    set -euo pipefail
    if [[ -f /etc/ssl/cert.pem ]]; then export SSL_CERT_FILE="${SSL_CERT_FILE:-/etc/ssl/cert.pem}"; fi
    uv run --locked --group dev research-repo-tools semgrep scan \
        --include '*.md' --include '*.mdx' --include '*.sh' --include '*.toml' \
        --include '*.txt' --include '*.yaml' --include '*.yml' --include justfile --include Brewfile \
        --include ':(glob)scripts/**/*.py' --include ':(glob)agents/.agents/skills/**/scripts/**/*.py' \
        --exclude 'scripts/test_*.py' --exclude 'agents/.agents/skills/**/scripts/test_*.py' --exclude 'tests/semgrep/**'

semgrep-test: _ensure-uv _ensure-semgrep
    #!/usr/bin/env bash
    set -euo pipefail
    if [[ -f /etc/ssl/cert.pem ]]; then export SSL_CERT_FILE="${SSL_CERT_FILE:-/etc/ssl/cert.pem}"; fi
    uv run --locked --group dev research-repo-tools semgrep check-fixtures

# Validate the combined rules. Semgrep downloads its lint rules from semgrep.dev.
semgrep-validate: _ensure-uv _ensure-semgrep
    #!/usr/bin/env bash
    set -euo pipefail
    if [[ -f /etc/ssl/cert.pem ]]; then export SSL_CERT_FILE="${SSL_CERT_FILE:-/etc/ssl/cert.pem}"; fi
    uv run --locked --no-sync --no-python-downloads research-repo-tools semgrep validate

# Check the retained JSON and SARIF against the completed scan.
semgrep-check-reports: _ensure-uv
    uv run --locked --no-sync --no-python-downloads research-repo-tools semgrep check-reports

# Preview a compatible supplier release, or bootstrap an exact version outside the old environment.
shared-python-plan version="auto": (_shared-python-adopt version "--dry-run" "")

# Review the workflow diff before passing its plan ID. Exact adoption without workflow edits also accepts VERSION alone.
shared-python-update version plan_id="": (_shared-python-adopt version "--apply" plan_id)
    uv run --locked --only-group tooling --inexact python scripts/rrt_release.py sync {{ if version == "auto" { "" } else { "--version " + quote(version) } }}

[positional-arguments]
_shared-python-adopt version mode plan_id:
    #!/usr/bin/env bash
    set -euo pipefail
    options=("$2")
    if [[ -n "$3" ]]; then options=(--apply-plan "$3"); fi
    if [[ "$1" == auto ]]; then
        if [[ "$2" == --apply && -z "$3" ]]; then
            echo "Pass the plan ID from just shared-python-plan." >&2
            exit 2
        fi
        exec uv run --locked --no-config --isolated --only-group tooling research-repo-tools deps update-python \
            --adopt-supplier {{ quote(supplier_update) }} "${options[@]}"
    fi
    target="$(uv run --no-project python scripts/rrt_release.py version "$1")"
    exec uvx --no-config --isolated --managed-python --from "research-repo-tools==$target" research-repo-tools toolchain adopt "${options[@]}"

# Check the reusable workflow against the published package and release tag without writing files.
shared-python-workflows-check:
    uv run --locked --isolated --only-group tooling research-repo-tools toolchain supplier-workflows-check

tools-python-check: _ensure-uv
    uv run --locked --no-sync --no-python-downloads research-repo-tools toolchain python-tools-check

# Install declared tools or a repeatable --tool selection after python-sync.
[positional-arguments]
tools-sync *args: _ensure-uv
    uv run --locked --no-sync --no-python-downloads research-repo-tools toolchain sync "$@"

# Install release binaries without syncing packages or building dependencies.
tools-sync-binaries: _ensure-uv
    uv run --locked --no-sync --no-python-downloads python -I -X utf8 -m research_repo_tools toolchain sync-binaries

# Inspect managed tools without installing them. Accepts --json and repeated --tool.
[positional-arguments]
tools-check *args: _ensure-uv
    uv run --locked --no-sync --no-python-downloads research-repo-tools toolchain check "$@"

# Append verified tool paths to GITHUB_ENV or --file PATH.
[positional-arguments]
tools-export *args: _ensure-uv
    uv run --locked --no-sync --no-python-downloads research-repo-tools toolchain export "$@"

# Run a command with verified managed tools, e.g. --tool dprint -- dprint --version.
[positional-arguments]
tools-run +args: _ensure-uv
    uv run --locked --no-sync --no-python-downloads research-repo-tools toolchain run "$@"

# Inject a 1Password reference for one command; OP_ACCOUNT can select an account.
[positional-arguments]
typesafe-local secret_ref +command:
    #!/usr/bin/env bash
    set -euo pipefail
    if [[ "$1" != op://* ]]; then
        echo "Expected a 1Password secret reference (op://vault/item/field), not an API key." >&2
        exit 2
    fi
    command -v op >/dev/null || { echo "Install 1Password CLI before using typesafe-local." >&2; exit 1; }
    export TYPESAFE_API_KEY="$1"
    shift
    exec op run -- "$@"

# Check an injected TypeSafe credential without sending code or making an inference.
typesafe-check: _ensure-uv
    uv run --locked python scripts/typesafe_check.py

# Shadow routing pilot; --live sends the explicit scope to TypeSafe, otherwise offline.
[positional-arguments]
review-routing-experiment *args: _ensure-uv
    uv run --locked python agents/.agents/skills/review-graph/scripts/review_graph_routing_experiment.py "$@"

# Per-stage request accounting, including partial or interrupted runs.
[positional-arguments]
review-usage *args: _ensure-uv
    uv run --locked python agents/.agents/skills/review-graph/scripts/review_graph_usage.py "$@"

# Preview obsolete tools, retained coverage, stale reviews and uv cache pruning. Stop writers before --apply.
[positional-arguments]
clean *args: _ensure-uv
    #!/usr/bin/env bash
    set -euo pipefail
    # RRT defaults to deletion. Keep the dotfiles preview default even with --keep-root.
    mode=--dry-run
    for option in "$@"; do
        if [[ "$option" == --apply || "$option" == --dry-run ]]; then mode=; fi
    done
    exec uv run --no-cache --locked --no-sync --no-python-downloads research-repo-tools clean ${mode:+"$mode"} "$@"

# Limit cleanup to managed installations. Preview unless --apply is explicit.
[positional-arguments]
clean-tools *args: _ensure-uv
    uv run --locked --no-sync --no-python-downloads research-repo-tools toolchain clean "$@"

[positional-arguments]
files +args: _ensure-uv
    uv run --locked --group dev research-repo-tools files "$@"

# Audit the repository's complete managed lockfile inventory.
audit: security-osv

[positional-arguments]
security-osv lockfile="uv.lock" *args: _ensure-uv
    uv run --locked --group dev research-repo-tools security osv "$@"

[positional-arguments]
security-secrets *args: _ensure-uv
    uv run --locked --group dev research-repo-tools security secrets "$@"

# Read the redacted history and working-tree reports from a completed scan.
[positional-arguments]
security-findings *args: _ensure-uv
    uv run --locked --group dev research-repo-tools security findings "$@"

# Compare both Gitleaks policies against the same files and Git refs.
[positional-arguments]
security-check-exceptions candidate *args: _ensure-uv
    uv run --locked --group dev research-repo-tools security check-exceptions "$@"

# Scan dependency vulnerabilities and secrets with the pinned OSV/Gitleaks tools.
security: audit security-secrets

# Rebuild source-only Python dependencies and authenticate their native wheels.
release-dependency-builds: python-sync
    uv run --locked --no-sync research-repo-tools release dependency-builds

# Verify the shared tooling and scanner environment against its registry lock.
release-dependencies:
    uv run --locked --no-sync research-repo-tools release dependencies

setup profile="auto":
    bash bin/setup-profile.sh {{ quote(profile) }} setup

# Reconcile the selected platform; Linux preserves the checked-in pins.
update profile="auto":
    bash bin/setup-profile.sh {{ quote(profile) }} update

profile-doctor profile="auto":
    bash bin/setup-profile.sh {{ quote(profile) }} doctor

# Separate, explicit privileged host provisioning on supported Linux hosts.
linux-host-plan:
    bash bin/linux-host.sh plan

# Skills-only installation; no shell, Git, desktop, or global instruction changes.
skills-helper-setup helper="": _ensure-uv
    uv run --locked --only-group tooling --inexact python scripts/skills_install.py helper-setup{{ if helper == "" { "" } else { " --helper " + quote(helper) } }}

skills-install destination=(env_var("HOME") / ".agents/skills") helper="": _ensure-uv
    uv run --locked --only-group tooling --inexact python scripts/skills_install.py install --destination {{ quote(destination) }}{{ if helper == "" { "" } else { " --helper " + quote(helper) } }}

skills-check destination=(env_var("HOME") / ".agents/skills") helper="": _ensure-uv
    uv run --locked --only-group tooling --inexact python scripts/skills_install.py check --destination {{ quote(destination) }}{{ if helper == "" { "" } else { " --helper " + quote(helper) } }}

# Connected provisioning for an explicit inventory of locked repository environments.
cloud-provision inventory="profiles/cloud.toml": _ensure-uv
    bash bin/cloud-profile.sh provision --inventory {{ quote(inventory) }}

# Offline recovery uses retained caches and never changes repository pins or Git state.
cloud-startup inventory="profiles/cloud.toml": _ensure-uv
    bash bin/cloud-profile.sh startup --inventory {{ quote(inventory) }}

cloud-doctor inventory="profiles/cloud.toml": _ensure-uv
    bash bin/cloud-profile.sh doctor --inventory {{ quote(inventory) }}

# Disposable container tests, with a separate network-disabled restoration phase.
docker-rebuild: _ensure-uv
    uv run --locked --no-sync python scripts/docker_rebuild.py

# Linux review tooling only; directories are configured with DOTFILES_REVIEW_*.
linux-setup:
    bash bin/linux-review.sh setup

# Offline portable checks, with exact command and platform/timing artifacts.
linux-check:
    bash bin/linux-review.sh check

# Bounded scripted graph: native timing, publication, compilation, final proof.
linux-smoke:
    bash bin/linux-review.sh smoke

# Explicit live authentication probe; receives credentials only from the environment.
linux-probe:
    bash bin/linux-review.sh probe

# The same protocol fixture is useful on macOS without Linux provisioning.
review-environment-smoke: _ensure-uv
    uv run --locked python scripts/linux_review.py smoke

_preflight-stable-uv: (_shared-deps "check-uv")

# Select Homebrew uv for both the launcher and the shared command's subprocesses.
_shared-deps action: _ensure-brew
    #!/usr/bin/env bash
    set -euo pipefail

    uv_executable="$(brew --prefix uv)/bin/uv"
    if [[ ! -x "$uv_executable" ]]; then
        echo "Homebrew-managed uv is unavailable at $uv_executable." >&2
        exit 1
    fi
    export PATH="$(dirname "$uv_executable"):$PATH"
    if [[ {{ quote(action) }} == update-python ]]; then
        "$uv_executable" run --locked --no-config --only-group tooling --inexact research-repo-tools toolchain sync
        "$uv_executable" run --locked --no-config --isolated --only-group tooling research-repo-tools deps update-python --all-projects --adopt-supplier {{ quote(supplier_update) }}
        exec "$uv_executable" run --locked --only-group tooling --inexact python scripts/rrt_release.py sync
    fi
    exec "$uv_executable" run --locked --no-config --only-group tooling --inexact research-repo-tools deps {{ quote(action) }}

# Update Homebrew, Python pins/environment, and all installed Cargo tools.
update-macos: update-dependencies update-cargo-tools
    # Re-evaluate the uv pin after Homebrew and the shared updater reconcile it.
    just update-managed-tools
    @echo "Repository dependencies and tools updated."

# Update all installed Cargo CLI tools and reconcile repository-owned pins.
update-cargo-tools: _preflight-stable-uv
    #!/usr/bin/env bash
    set -euo pipefail
    unset RUSTUP_TOOLCHAIN

    if ! command -v cargo-install-update >/dev/null 2>&1 || ! cargo-install-update --version >/dev/null 2>&1; then
        echo "Rebuilding missing or unusable cargo-update with bundled OpenSSL."
        cargo install --locked --force cargo-update --version {{ cargo_update_version }} --features vendored-openssl
    fi

    # Homebrew keeps ICU keg-only; expose it to native builds such as Tectonic.
    if icu_prefix="$(brew --prefix icu4c 2>/dev/null)" && [[ -d "$icu_prefix/lib/pkgconfig" ]]; then
        export PKG_CONFIG_PATH="${PKG_CONFIG_PATH:+$PKG_CONFIG_PATH:}$icu_prefix/lib/pkgconfig"
    fi

    cargo install-update -a --locked
    just _shared-deps update-tools

# Upgrade Brewfile dependencies and the uv environment, then audit the resulting lock.
update-dependencies: _preflight-stable-uv
    brew bundle upgrade --file="$PWD/Brewfile"
    just update-uv
    just update-python-dependencies
    just audit

# Shared updater uses uv's installation owner and reconciles pyproject.toml.
[positional-arguments]
update-uv *args:
    uv run --locked --no-config --no-sync --no-python-downloads research-repo-tools deps update-uv "$@"

# Upgrade managed formatters and scanners together, or preview with --dry-run.
[positional-arguments]
update-managed-tools *args: _ensure-uv
    uv run --locked --only-group tooling --inexact research-repo-tools toolchain upgrade "$@"

# Preserve project overrides, refresh the full lock, and synchronize dev.
update-python-dependencies: _preflight-stable-uv
    just _shared-deps update-python

shell-check:
    for script in bin/*.sh bash/.bashrc bash/.bash_profile zsh/.dotfiles-env; do bash -n "$script" || exit; done

skill-check skill: _ensure-uv
    uv run --locked python scripts/skill_validate.py {{ quote(skill) }}

stow-adopt package:
    #!/usr/bin/env bash
    set -euo pipefail
    package={{ quote(package) }}
    case "$package" in git|zsh|agents) ;; *) echo "Unsupported stow package: $package" >&2; exit 2 ;; esac
    [ -d "$package" ] || { echo "Unknown stow package: $package" >&2; exit 2; }
    stow_options=(-d "$PWD" -t "$HOME")
    if [[ "$package" != agents ]]; then
        stow_options+=(--no-folding)
    fi
    stow "${stow_options[@]}" --adopt -v -R "$package"
    just stow-check "$package"

stow-apply package:
    #!/usr/bin/env bash
    set -euo pipefail
    package={{ quote(package) }}
    case "$package" in git|zsh|agents) ;; *) echo "Unsupported stow package: $package" >&2; exit 2 ;; esac
    [ -d "$package" ] || { echo "Unknown stow package: $package" >&2; exit 2; }
    stow_options=(-d "$PWD" -t "$HOME")
    if [[ "$package" != agents ]]; then
        stow_options+=(--no-folding)
    fi
    stow "${stow_options[@]}" -v -S "$package"

stow-apply-all:
    #!/usr/bin/env bash
    set -euo pipefail
    for package in git zsh agents; do
        just stow-apply "$package"
    done

stow-check package:
    #!/usr/bin/env bash
    set -euo pipefail
    package={{ quote(package) }}
    case "$package" in git|zsh|agents) ;; *) echo "Unsupported stow package: $package" >&2; exit 2 ;; esac
    [ -d "$package" ] || { echo "Unknown stow package: $package" >&2; exit 2; }
    stow_options=(-d "$PWD" -t "$HOME")
    if [[ "$package" != agents ]]; then
        stow_options+=(--no-folding)
    fi
    stow "${stow_options[@]}" -n -v -S "$package"

stow-delete package:
    #!/usr/bin/env bash
    set -euo pipefail
    package={{ quote(package) }}
    case "$package" in git|zsh|agents) ;; *) echo "Unsupported stow package: $package" >&2; exit 2 ;; esac
    [ -d "$package" ] || { echo "Unknown stow package: $package" >&2; exit 2; }
    stow_options=(-d "$PWD" -t "$HOME")
    if [[ "$package" != agents ]]; then
        stow_options+=(--no-folding)
    fi
    stow "${stow_options[@]}" -v -D "$package"

stow-restow package:
    #!/usr/bin/env bash
    set -euo pipefail
    package={{ quote(package) }}
    case "$package" in git|zsh|agents) ;; *) echo "Unsupported stow package: $package" >&2; exit 2 ;; esac
    [ -d "$package" ] || { echo "Unknown stow package: $package" >&2; exit 2; }
    stow_options=(-d "$PWD" -t "$HOME")
    if [[ "$package" != agents ]]; then
        stow_options+=(--no-folding)
    fi
    if [[ "$package" == agents ]]; then
        bash "$PWD/bin/restow-agents.sh" "$PWD"
        exit 0
    fi
    stow "${stow_options[@]}" -v -R "$package"

stow-restow-all:
    #!/usr/bin/env bash
    set -euo pipefail
    for package in git zsh agents; do
        just stow-restow "$package"
    done

stow-verify: _ensure-uv
    DOTFILES_DIR="$PWD" uv run --locked python scripts/stow_verify.py

# Cheap instruction/routing guards run once before graph execution, including in ci.
test-review-contracts: _ensure-uv
    uv run --locked pytest {{ review_contract_tests }} -n 0

# With no arguments, execute the complete remaining inventory; selectors stay optional.
[positional-arguments]
test-python *args: test-review-contracts python-sync
    uv run --locked pytest --ignore {{ review_contract_tests }} -n "${DOTFILES_TEST_WORKERS:-4}" --dist worksteal --max-worker-restart 0 "$@"

# Native timing tests use the locked pytest group. Linux requires Landlock ABI 3 and libseccomp.
test-validation-timing: _ensure-uv
    uv run --locked --only-group test --inexact --no-python-downloads pytest -v agents/.agents/skills/review-validator/scripts/test_run_timed.py

toml-check: _ensure-uv
    uv run --locked --group dev research-repo-tools files run --include '*.toml' -- python -I scripts/check_toml.py

yaml-check: yaml-fmt-check yaml-lint

yaml-fix:
    just tools-run --tool dprint -- research-repo-tools files run --include '*.yml' --include '*.yaml' --include 'CITATION.cff' -- dprint fmt --incremental=false

yaml-fmt-check:
    just tools-run --tool dprint -- research-repo-tools files run --include '*.yml' --include '*.yaml' --include 'CITATION.cff' -- dprint check --incremental=false

yaml-lint: _ensure-uv
    uv run --locked --group dev research-repo-tools files run --include '*.yml' --include '*.yaml' --include 'CITATION.cff' -- yamllint --strict -c .yamllint

# Normal checks are reproducible offline; the dedicated CI audit requires online access.
zizmor: _ensure-uv
    uv run --locked --group dev research-repo-tools zizmor check --offline

[positional-arguments]
zizmor-check *args: _ensure-uv
    uv run --locked --group dev research-repo-tools zizmor check "$@"
