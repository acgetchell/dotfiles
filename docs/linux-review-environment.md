# Linux, cloud, and HPC review environment

This command surface provisions development and review tools independently of
the macOS desktop configuration. A configured CI job is not native host evidence.
Cloud and cluster verification remain separate, even when their OS versions match.

## Supported candidates and base tools

The installer accepts Linux x86_64 or aarch64 with glibc >= 2.34, as required by
the locked Semgrep wheel. Ubuntu 24.04
x86_64 is the CI target. Native evidence is recorded below for Ubuntu 24.04 CI
and the Debian 13.6 x86_64 cloud executor. Other distributions and aarch64 remain
unverified until their native checks pass. musl, older glibc, other architectures,
and Windows full setup fail with actionable diagnostics. See the
[platform overview](../README.md#platform-scope) for the macOS and Linux rebuild
profiles.

The host must provide Bash, Git, Zsh, GNU Stow, jq, and a native linker.
The offline review tests use jq to inspect review packets. Zsh runs the native
timing suite and Stow runs the isolated link integration tests.
Connected setup reads `rust-toolchain.toml` and reuses an active compiler
that matches the exact pin and its bundled Cargo. For a site module without
rustup, it checks Cargo against the binary in `$(rustc --print sysroot)/bin`.
When the pair is missing or mismatched, setup installs the checkout's toolchain
under `DOTFILES_REVIEW_PREFIX`. The review fixture declares Rust 1.85 as its
minimum. Repo builds and offline checks use the checkout pin even when that
minimum is lower. Connected provisioning also
needs curl, tar, sha256sum, getconf, standard Unix utilities, and HTTPS CA
certificates. Load approved modules or ask the environment owner to supply base
tools. The installer does not run sudo, install system packages, or install a
global Python package. Linux CI supplies base tools before testing this installer.

uv's pin comes from `pyproject.toml` and Just's bootstrap pin comes from
`bin/resolve-just-version.sh`. The installer reuses matching copies of these
two tools on PATH or verifies their published SHA-256 checksums before installation.
After Python setup, `just tools-sync --tool dprint --tool rumdl` provisions
only the two formatters through RRT. The environment report and `exec` check
the managed versions even when the site provides other copies.
Locked `uv sync --locked --group dev` selects the
repository Python from `.python-version`; a matching site Python can be selected
with `UV_PYTHON`. The native scanner shares that locked Python 3.15 environment
under `DOTFILES_REVIEW_PREFIX/venv`, including the selected site interpreter.
The full test suite uses the provisioned Rust toolchain to compile its fixtures.

## Connected provisioning

Clone a checkout through the site's approved connected path, then run:

```sh
cd ~/projects/dotfiles
bash bin/linux-review.sh setup
bash bin/linux-review.sh check
bash bin/linux-review.sh smoke
```

Setup is idempotent and fails on a conflicting skill installation. Checks run
the same full `just ci` inventory used by macOS, including Python/skill/runtime,
Markdown, YAML, workflow, and Semgrep checks. The bootstrap regression uses
isolated macOS tool stand-ins; it does not provision desktop files on Linux.
Desktop setup (`just setup macos`), Brewfile/health checks, and macOS defaults
are separate from this installer.

To prepare additional checkouts on a tooling-only host, list those projects in
a [cloud inventory](rebuild-profiles.md#connected-provisioning-and-offline-restoration)
and run `bash bin/linux-review.sh exec just cloud-provision PATH/TO/inventory.toml`
while connected. Each project's Rust toolchain is installed before its locked
environment is built. The example inventory's dotfiles entry runs the full
machine-profile doctor, including shell link checks, and belongs on managed hosts.

Network destinations for provisioning include Rust distributions and rustup from
`static.rust-lang.org`, GitHub release metadata at `api.github.com` and release assets, Python
distributions selected by uv, the configured package index, and the pinned
dprint plugin in `dprint.json`. Use a site-approved proxy or mirror and certificate
configuration. Setup warms dprint's plugin cache. A failed download, checksum,
dependency sync, or plugin check is a failed setup; rerun after correcting access.
Do not relax TLS or checksum validation to bypass a site restriction.

| Directory setting | Default | Purpose |
| --- | --- | --- |
| `DOTFILES_REVIEW_PREFIX` | `~/.local/share/dotfiles-review` | Binaries, private uv environment, managed Python |
| `RESEARCH_REPO_TOOLS_HOME` | `$DOTFILES_REVIEW_PREFIX/research-repo-tools` | Managed formatter installations on executable storage |
| `DOTFILES_REVIEW_CACHE` | `$XDG_CACHE_HOME/dotfiles-review` or `~/.cache/dotfiles-review` | uv and formatter caches |
| `DOTFILES_REVIEW_TMP` | `$TMPDIR/dotfiles-review-$UID` or `/tmp/dotfiles-review-$UID` | Temporary work |
| `DOTFILES_REVIEW_ARTIFACTS` | Checkout `target/linux-review` | Unique private evidence directories |
| `DOTFILES_REVIEW_SKILLS_DIR` | Prefix `skills` | Directory links to checkout skill folders |

All settings require absolute paths. Keep the prefix on storage that permits
execution; downloaded binaries and Just's temporary recipe scripts are validated
and run there, so download scratch may be mounted with `noexec`. Full `check`
runs also need an executable `DOTFILES_REVIEW_TMP` because regression fixtures
create and launch scripts in that directory. Choose a
persistent artifact destination or copy evidence through the approved mechanism
before temporary/scratch storage expires. Provision on the same architecture,
libc, and filesystem path used for execution; uv environments and generated
dispatches are not relocatable bundles.

```sh
export DOTFILES_REVIEW_PREFIX="$HOME/.local/share/review-tools"
export DOTFILES_REVIEW_CACHE="${SCRATCH:?}/review-cache"
export DOTFILES_REVIEW_TMP="${SCRATCH:?}/review-tmp"
export DOTFILES_REVIEW_ARTIFACTS="$HOME/review-evidence"
export DOTFILES_REVIEW_SKILLS_DIR="$HOME/.agents/skills"
bash bin/linux-review.sh setup
```

The default isolated skill directory is available for agents with an explicit
skill-root setting. To enable Codex's home-directory discovery, select
`$HOME/.agents/skills` as above. Setup links entire skill directories and refuses
to overwrite other installations. Keep the checkout available; these are links,
not copied skills. Existing shell files and machine-local Codex configuration
are not edited. Use `bash bin/linux-review.sh exec just --list` to access the
provisioned command layer without changing shell startup files.

## Disconnected validation and optional capabilities

After connected provisioning, use the same directories and modules.
For the early guards and static checks during development, run
`bash bin/linux-review.sh exec just check`. The launcher selects the
provisioned Python environment and verifies both managed formatters.

Run the complete portable suite and the scripted smoke test separately.

```sh
bash bin/linux-review.sh check
bash bin/linux-review.sh smoke
```

These commands set `UV_OFFLINE=1`, `UV_NO_SYNC=1`, and
`UV_PYTHON_DOWNLOADS=never`. They fail when installed tools, locked dependencies,
skills, or cached plugins are unavailable. The credential-free portable suite
first verifies the installed Python environment with `uv sync --locked --check`
without modifying it. The suite
uses only local Semgrep rules and offline workflow audits. Site network controls
provide the external boundary; setting uv offline does not sandbox arbitrary
programs. Live routing, vulnerability advisory refreshes, online workflow audits,
and authentication require separate connected authorization and access. Their
absence is not evidence that those capabilities passed.

TypeSafe access is not a portable-environment acceptance requirement. Production
adoption was declined in [#74](https://github.com/acgetchell/dotfiles/issues/74),
and [#118](https://github.com/acgetchell/dotfiles/pull/118) removed the vendored
skill. No live probe was run for the verification recorded below. The dormant
probe remains available only for a separately authorized optional evaluation.
For that evaluation, inject `TYPESAFE_API_KEY` using the environment's approved
secret provider, then explicitly run:

```sh
bash bin/linux-review.sh probe
```

The probe calls the existing model-list authentication check, with a 30-second
process bound. It sends no code and makes no inference request. Keys, raw
responses, proxy details, and exception bodies are neither printed nor persisted.
Missing/unresolved credentials, blocked networks, malformed responses, and
authentication failures return nonzero and record an unavailable capability.
Default CI runs without the TypeSafe credential or probe. The
[routing experiment guide](../agents/.agents/skills/review-graph/references/routing-experiment.md#run-the-pilot)
shows how to inject a credential with 1Password for a local command or use an
existing cloud secret. Configure provisioning and compute-node credentials
separately. Never put keys in shell arguments, public site configuration, or
artifact files.

## Cloud and HPC execution placement

Before execution, record the actual distribution, architecture/libc, approved
modules, storage policy, and network/secret boundaries in local site configuration.
For HPC, discover the scheduler (if any), account/allocation, wall-time policy,
and authorized command placement from the site documentation or administrator.
Do not assume Slurm or submit guessed allocation commands. Heavy full checks
belong in the site's approved allocation/execution path, not on a login node.
Connected provisioning may use a dedicated transfer/build node where allowed.
Compute nodes need no API connectivity for offline checks or the scripted smoke.

Prepare a site-owned job wrapper that loads approved modules, sets the five
directory variables, enters the checkout, and runs the two offline commands
above. Follow the discovered scheduler's submission procedure. Keep hostnames,
allocation identifiers, module selections, secret references, and scheduler
scripts in local/site configuration. This public repository has no scheduler
assumption, privileged service, container requirement, or cluster-specific paths.

For each actual target, retain the job/allocation receipt and exit status along
with the generated evidence. If a separate optional evaluation needs TypeSafe,
run the bounded probe only on its authorized connected path; report API access
as unavailable on disconnected compute nodes.
A passing connected probe does not prove the compute environment has API access.

## Evidence and verification status

Each review run creates a private directory and prints the path to
`environment.json` after writing the report. If the helper cannot create the
directory or write the report, it exits with status 2 and prints a diagnostic
to stderr. Check `DOTFILES_REVIEW_ARTIFACTS`, permissions, and free space
before retrying. The helper preserves any existing file at the report path.

The report records source commit and checkout content digest, distribution, architecture,
libc, Python, shell/tool identities, command outcome, and artifact references.
The checkout digest uses versioned framing that distinguishes missing paths,
regular/executable files and exact symlink targets. It is an observation of the
checkout, not an atomic snapshot or a native Git tree identity. Historical
digests from the earlier framing remain historical evidence and should not be
compared with newly generated digests as if they used the same format.
The scanner inventory separately records its configured environment, actual
Python executable/version, installed Semgrep version, and selector/pin matches;
unavailable tools and mismatched versions cannot produce a successful report.
Check/smoke launches use #89's execution-side timing helper, retaining exact argv,
working directory, exit status, and elapsed seconds in `timing.jsonl`.
The Linux/macOS smoke gives fixture validation a 30-second deadline. On timeout
it interrupts the owned process group, allows up to six seconds for the timing
helper to record interruption, then kills remaining processes and records
`validation-timeout.json`. A timeout never publishes a successful proof.
The smoke also retains its own validation timing, payload publication receipts,
compiled artifacts, journal, and `final-proof.json`. It reloads published evidence
to verify graph completeness and native fixture validation. It is explicitly
scripted protocol evidence, not an AI review of the repository. A real review
graph still requires its authorized coordinator and review workers.

The Linux CI job runs fresh setup twice, full offline checks, and smoke, then
uploads `linux-review-<commit>` artifacts for 14 days. Failed runs retain any
available evidence. The repository Actions allowlist must include the tracked
`actions/upload-artifact@*` entry; applying GitHub settings is a separate maintainer
operation described in [the settings guide](../.github/DEPENDABOT.md).

| Target | Status for this implementation | Remaining evidence |
| --- | --- | --- |
| Native Ubuntu 24.04 x86_64 CI | Passed [run 37267493289](https://github.com/acgetchell/dotfiles/actions/runs/37267493289): fresh/repeated setup, offline suite, scripted smoke, artifact publication | New changes still require their own CI |
| Cara's cloud computer: Debian 13.6 x86_64, glibc 2.41 | Setup, repeat setup, full portable suite, scripted smoke, and fresh restore verified on 2026-10-05. The review of [research-repo-tools #91](https://github.com/acgetchell/research-repo-tools/pull/91) was accepted in [#123](https://github.com/acgetchell/dotfiles/issues/123). | New rebuild lifecycle and later review baselines need fresh evidence |
| HPC system | Unverified; site execution path not provided | Discovered modules/scheduler/allocation policy, authorized native smoke/check job receipt and artifacts |
| Other Linux distributions and aarch64 | Unverified | Native setup, repeated setup, checks, and smoke on each claimed target |

The Ubuntu run's `Linux portable review` job completed every provisioning,
validation, smoke, and evidence-publication step. Its retained artifact is
`linux-review-93679252ec83824fbc0e92e1b40eb08824746917`; artifact retention is
bounded by the workflow's 14-day policy.

Cloud preparation at commit `2b585b3b3a5d45dcd4cfa7a5ae8923a018fac968`
recorded setup, repeated setup, check, and smoke exit codes of zero. The full
portable suite passed 1,236 Python tests with one native Windows shell test
skipped. All 66 current skill links resolved correctly. Operator-retained
`validation/REPORT.txt` and `validation/results.json` identify the installed
tools and evidence under `target/linux-review/`: `setup-niwrytdj`,
`setup-z0her5ao`, `check-shfssnil`, and `smoke-_iffmsaw`. The smoke's
`graph/final-proof.json` records a complete scripted protocol proof, not a
coordinator/worker review.

A separate fresh task observed the prepared Stow launcher, extracted base
tools, installation, caches, skill links, and receipts before any setup or
repair. Versions, locked dependencies, all 66 current links, seven clean
repository identities, and the recorded source content digest matched.
The supported `exec` invocation passed its offline dependency check; uv
refreshed an existing interpreter-cache entry and lock/directory metadata,
so this verification was not strictly zero-write. No paths were added or
removed, and the checkout, receipts, binaries, and skill links were unchanged.
The stale home link for the removed TypeSafe skill was deliberately retained
and was not counted among the 66 current skills.

The approved [#95 closeout](https://github.com/acgetchell/dotfiles/issues/95)
separates completed portable-environment work from the then-remaining real cloud
review. Its TypeSafe probe criterion is superseded by the no-go decision;
actual coordinator/worker review was accepted in
[#123](https://github.com/acgetchell/dotfiles/issues/123), closed on 2026-10-14.
The accepted evidence was [research-repo-tools #91](https://github.com/acgetchell/research-repo-tools/pull/91),
reviewed commit `556106ed` and skill baseline `9b2077b`, with a complete 13-node
proof and passing source/native checks. The original proof still recorded failed
validation and blocked readiness because of the superseded draft/unmerged
lifecycle criterion. The closeout did not assert a later Astra baseline or
validate the [new rebuild lifecycle](rebuild-profiles.md). HPC remains explicitly
unverified, as permitted by the original issue's acceptance criteria.

Record cloud and HPC results separately, including source identity, artifact URI,
job/workflow identifiers, command outcomes, and limitations. Update this table
and the README only when the matching native evidence exists. This work neither
changes the evidence schema for #87 nor adds a cloud/HPC prerequisite to local
routing experiments.

Upstream contracts: [uv environment settings](https://docs.astral.sh/uv/reference/environment/),
[Just releases](https://github.com/casey/just/releases),
[dprint releases](https://github.com/dprint/dprint/releases), and
[rumdl releases](https://github.com/rvben/rumdl/releases).
