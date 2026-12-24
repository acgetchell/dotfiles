#!/usr/bin/env bash
# Provision or check the checkout's Rust toolchain in the Linux review environment.
set -euo pipefail
repository="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
source "$repository/profiles/linux-cloud.env"
cd "$repository"
[[ "$(uname -s)" == Linux ]] || { echo "Linux Rust setup requires Linux." >&2; exit 2; }
architecture="$(uname -m)"
case "$architecture" in x86_64|aarch64) ;; *) echo "Unsupported Linux Rust architecture: $architecture" >&2; exit 2 ;; esac
mode="${1:-setup}"
case "$mode" in setup|check) ;; *) echo "Usage: linux-rust.sh [setup|check]" >&2; exit 2 ;; esac
if command -v python3 >/dev/null && python3 -I "$repository/scripts/profile_rust.py" --probe-tomllib 2>/dev/null; then
  rust_version="$(python3 -I "$repository/scripts/profile_rust.py")"
else
  offline=()
  if [[ "$mode" == check ]]; then offline=(--offline --no-python-downloads); fi
  rust_version="$(uv run --no-project --no-config "${offline[@]}" --python "$(cat .python-version)" -- python -I "$repository/scripts/profile_rust.py")"
fi
prefix="${DOTFILES_REVIEW_PREFIX:-$HOME/.local/share/dotfiles-review}"
[[ "$prefix" == /* ]] || { echo "DOTFILES_REVIEW_PREFIX must be absolute" >&2; exit 2; }
if [[ -d "$prefix/cargo/bin" ]]; then
  export RUSTUP_HOME="$prefix/rustup" CARGO_HOME="$prefix/cargo"
  export PATH="$CARGO_HOME/bin:$PATH"
fi
bundled_cargo() {
  if command -v rustup >/dev/null; then
    RUSTUP_AUTO_INSTALL=0 rustup run "$rust_version" cargo --version 2>/dev/null && return
  fi
  local sysroot
  sysroot="$(RUSTUP_AUTO_INSTALL=0 rustc --print sysroot 2>/dev/null)" || return 1
  [[ "$sysroot" == /* && -x "$sysroot/bin/cargo" ]] || return 1
  RUSTUP_AUTO_INSTALL=0 "$sysroot/bin/cargo" --version 2>/dev/null
}
has_checkout_toolchain() {
  local bundled="$1" compiler cargo
  [[ "$bundled" == "cargo "[0-9]* ]] || return 1
  compiler="$(RUSTUP_AUTO_INSTALL=0 rustc --version 2>/dev/null)" || return 1
  [[ "$compiler" == "rustc $rust_version" || "$compiler" == "rustc $rust_version "* ]] || return 1
  cargo="$(RUSTUP_AUTO_INSTALL=0 cargo --version 2>/dev/null)" || return 1
  [[ "$cargo" == "$bundled" ]]
}
expected_cargo="$(bundled_cargo)" || expected_cargo=""
if has_checkout_toolchain "$expected_cargo"; then
  exit 0
fi
if [[ "$mode" == check ]]; then
  echo "Expected rustc $rust_version and ${expected_cargo:-Cargo bundled with the pinned compiler}; load the matching site module or rerun connected Linux setup." >&2
  exit 2
fi
export RUSTUP_HOME="$prefix/rustup" CARGO_HOME="$prefix/cargo"
export PATH="$CARGO_HOME/bin:$PATH"
if [[ -x "$CARGO_HOME/bin/rustup" && "$CARGO_HOME/bin/rustup" -ef "$CARGO_HOME/bin/rustc" && "$CARGO_HOME/bin/rustup" -ef "$CARGO_HOME/bin/cargo" ]] \
    && RUSTUP_AUTO_INSTALL=0 "$CARGO_HOME/bin/rustup" --version >/dev/null 2>&1; then
  "$CARGO_HOME/bin/rustup" toolchain install "$rust_version" --profile minimal --no-self-update
  "$CARGO_HOME/bin/rustup" default "$rust_version"
else
  mkdir -p "$prefix"
  stage="$(mktemp -d "$prefix/.rustup-init.XXXXXX")"
  trap 'rm -rf "$stage"' EXIT
  url="https://static.rust-lang.org/rustup/archive/$DOTFILES_RUSTUP_VERSION/$architecture-unknown-linux-gnu/rustup-init"
  curl --proto '=https' --tlsv1.2 -fsSL "$url" -o "$stage/rustup-init"
  curl --proto '=https' --tlsv1.2 -fsSL "$url.sha256" -o "$stage/checksum"
  expected="$(awk 'NR == 1 {print $1}' "$stage/checksum")"
  actual="$(sha256sum "$stage/rustup-init")"
  [[ "$expected" =~ ^[a-f0-9]{64}$ && "${actual%% *}" == "$expected" ]] || { echo "Rustup checksum mismatch" >&2; exit 2; }
  chmod 700 "$stage/rustup-init"
  "$stage/rustup-init" -y --no-modify-path --profile minimal --default-toolchain "$rust_version"
fi
hash -r
if [[ ! -x "$CARGO_HOME/bin/rustup" ]] || ! expected_cargo="$(bundled_cargo)" || ! has_checkout_toolchain "$expected_cargo"; then
  echo "Managed Rust setup requires rustc $rust_version and its bundled Cargo; check rustup overrides." >&2
  exit 2
fi
