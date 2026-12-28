# Audit Execution Context And Reuse

Read when reporting execution facts, validation limits, or uncertainty in an
audit payload.

Fresh audits cannot read another node's input, payload, report, or evidence,
including CI evidence. Validation remains delegated through planned requirement
references. Own-node contracts, raw source, supplied shared source packets, and
explicitly inherited coverage references are permitted. Predecessor IDs grant
no broader reading permission. The compact view and worker prompt carry this
boundary; publication and compilation check truthful read/command ledgers.

The execution view supplies two literal `jq` commands for its digest-bound
source packet. Use the completeness query to see which files need direct
reads, and the excerpt query to inspect the supplied text and navigation.
Record the exact command executed. For each finding, put one inspected path
in `location`, optionally with a line or range such as `src/parser.py:12-18`.
Put additional affected callers in `evidence` so a later audit can reconcile
the finding against its primary path.

Classify audit context explicitly; never suppress a truthful caveat to gain reuse:

| Field | Meaning | Reuse effect |
| --- | --- | --- |
| `execution_facts` | Known attestations: `validators-not-executed`, `source-captures-match`, `git-not-mutated` | Informational; checked for contradictions with dispatched validator commands and supplied mutation/capture facts |
| `validation_limits` | Environment and reason bound to an explicit `validation_requirements` ID; status `delegated`, `unavailable`, or `failed` | Delegated/unavailable evidence remains validator-owned and blocks readiness when unfulfilled; failed evidence reopens its owning contract after source/dependency assessment |
| `scope_limitations` | Exact omitted owned paths and reasons | Blocks reuse |
| `unresolved_uncertainties` | `kind` (`semantic` or `dependency`) and reason | Blocks reuse |
| Unit `dependency_uncertainty` | Unresolved dependency of one coverage unit | Rechecks that unit |
| `limitations` | Unclassified free-text caveats | Conservatively blocks reuse |

For external staging, declare `git_dependencies` separately from execution
caveats: distinguish diff-based `source-discovery` from `index`, `head`, or
`history` judgments. See [state transitions](state-transitions.md) for the
command binding, unchanged-read proof, and conservative legacy behavior.

Materialized audit and independent inputs provide `provenance_examples` fragments
using owned and context paths. They are illustrative, never evidence of performed
work. Merge actual reads and commands, covering every owned path; replace the
illustrative `origin/main` with the captured base. Keep each Git invocation in a
separate `commands_executed` entry, and copy its exact text into the declaration.
Each actual shell execution needs its exact text, including newlines, in one
`commands_executed` entry. For independent read-only commands executed together,
retain a newline-separated entry, for example
`"sed -n '350,696p' docs/dev/testing.md\nsed -n '1,260p' docs/dev/tooling_adoption.md"`.
The runtime recognizes a list only when every physical line is a supported
bounded reader with explicit file operands or an exact generated instruction,
capture, discovery, or publication operation. The complete original execution
remains one ledger entry; source reads inside it retain their own dependencies.
Shell control flow, pipelines, substitution, arbitrary Python, unknown flags,
and prose remain unclassified. Never split a past execution into invented
individual executions. Run Git separately when authoring new executions.

Use the dispatch's `source_discovery.command` after executing
`audit_observations.before.capture_command`. Append repeated `--path` values for
literal repository-relative files or directory roots, and optional repeated
`--glob` patterns. For example, append `--path tests --path src --glob '*.py'`.
The helper selects only the capture's tracked/nonignored paths; it never reads
live ignore files, ripgrep configuration, external directories, or source bytes.
Globs use case-sensitive `fnmatchcase` over the whole POSIX path (`*` can cross
`/`); multiple globs are alternatives. With no selectors it lists all captured
paths. Empty results are retained. Listing a path does not establish inspection:
read the selected files and record actual content dependencies separately.

For embedded-source scans, use the interpreter in `source_discovery.command[0]`,
`-I`, the frozen scanner path in `reference_paths`, then `--` and the literal
repository-relative files. Run one separate command after the before capture.
Python style scans all pending owned `.py` and `.pyi` files. Rust style scans
all pending owned `.rs` and `.py` files. List each once and record the files
you inspected. Omit inherited coverage. Reuse requires the reviewed scanner
digest, the original interpreter and regular worktree files matching the
capture. Staged scans, custom flags, wrappers and other scripts remain
unclassified. Review any change to a scanner's inputs before updating its
digest in `review_graph_read_provenance.py`.

For a captured file up to 32 MiB, append `inventory -- docs/figure.png` or
`inventory -- docs/measurements.json` to `artifact_read_command`. Each invocation
reports the SHA-256 and byte count, recognizes PNG, JPEG and GIF signatures,
and lists up to 256 top-level JSON object keys with their total count.
For notebooks use `notebook-inspect -- notebooks/example.ipynb`. These reads
verify the captured Git blob, including the index for staged reviews.
For packet excerpts use the exact single-path query in the worker view,
substituting another owned path as a JSON string if needed. On this node's
protocol files use `jq keys`, `jq '.dispatch | keys'` or a comma-separated
list of up to 16 literal field paths, each at most eight identifiers deep.
Use one literal absolute input path. For example,
`jq '.worker_prompt, .result_contract, .dispatch.worker_payload_persistence' /proof/a.worker-input.json`
reads the worker's own instructions. Spaces and tabs around commas are allowed.
The query limit is 1,024 characters. Expressions and indirect inputs stay unclassified.

Run generated capture commands verbatim. Set any required process environment
through the declared execution context. Shell assignments, exports and wrappers
change the command and may prevent reuse. Read repository JSON with bounded
`cat`, `sed` or `rg`. The protocol queries above apply only to the node's own inputs.

Run required embedded-source scanners even when they prevent reuse. Record
the exact interpreter, scanner and arguments. An unclassified scanner call
requires a fresh audit because the scanner can read additional dependencies.
Keep that diagnostic with the original ledger.

The compiler binds the capture identity, complete query and selected membership.
Reuse requires the same query to select the same paths in both captures, so a
newly added match also requires a recheck. Ordinary `rg --files` and its glob or
configuration variants remain conservative; use the supplied helper for new
executions and preserve existing ledgers without relabeling them.

Submit payload bytes on stdin. Use
[publication bindings](publication-bindings.md#publication-receipts) to
declare file-backed inputs in `publication_inputs`. Record the exact preflight
and publish commands you run in the ledger. Each submitted file is bound by its
exact bytes. Own-node payload reads also require matching content. Changed
instruction manifests, capture receipts, canonical dispatches, execution
views or publication contracts cannot certify these operations.

Publication and compilation expose `reuse_eligibility`: reason counts and
bounded samples identify unclassified entries and unbound external reads before
acceptance. The linked write-review artifact or compiled metadata retains every
exact blocker. This advisory does not reject truthful audit evidence and does
not prove reuse: changed dependencies, uncertain coverage, and later source
comparisons still control the actual decision. Keep immutable ledgers; diagnostics
are not permission to replace unknown commands with inferred provenance.

Plain `git diff`, optionally with `HEAD`, `--cached`/`--staged`, and
`-- relative/path`, supports `source-discovery` when judgments depend only on
captured source reads. Other revision diffs, such as `git diff origin/main`, use
conservative `head`; use `index` or `history` for those semantic dependencies.
Compound commands cannot be declared `source-discovery`.

Unknown execution facts are rejected. `validators-not-executed` cannot coexist
with a ledger entry for a dispatched validator command. The ledger still records
inspection and artifact-publication commands; these facts neither supply
validation evidence nor remove planned checks. For example, a fresh worker that inspected
`tool.py` and the nearby `pyproject.toml`, with validators assigned elsewhere,
can publish this payload (substitute the actual dispatched paths):

```json
{
  "status": "no-findings",
  "files_inspected": ["tool.py"],
  "nearby_contract_owners": ["pyproject.toml"],
  "findings": [],
  "validation_requirements": [],
  "handoffs": [],
  "changes": [],
  "commands_executed": ["cat tool.py pyproject.toml"],
  "command_policy_attested": true,
  "limitations": [],
  "scope_limitations": [],
  "execution_facts": ["validators-not-executed", "git-not-mutated"],
  "coverage_units": [{
    "unit_id": "cli-contract",
    "owned_paths": ["tool.py"],
    "dependency_paths": ["pyproject.toml"],
    "dependency_uncertainty": "",
    "finding_indices": []
  }]
}
```

## Instruction And Recipe Changes

Complete fresh audits retain the full bytes of applicable repository instructions.
For recipe dependencies, a coverage unit may additionally declare
`"recipe_dependencies": [{"path": "justfile", "recipes": ["check"]}]`. Name the
recipes actually inspected, including dependencies and relevant shared settings;
the path must be in `dependency_paths`. This retains full recipe-document bytes
and permits focused semantic review of a later delta; the declaration alone
never establishes irrelevance.

After a repair, `instruction-review` coverage units have unchanged owned source
and other dependencies, but changed instruction/recipe documents. Their compact
views include exact changed sections and both complete file identities. Full
before/after text stays in the bound proof. Missing text, changed modes, symlinks,
changed source, uncertain dependencies, or changed instruction applicability
remain full rechecks.

A **fresh audit worker** inspects every changed section against its contract and
submits `instruction_reconciliations`, using the payload schema's optional shape.
Each unit assesses every changed document and records actual reads in
`nearby_contract_owners`. For each document, `rules`, `commands`, `applicability`,
and `obligations` each contain `changed` and a concrete `reason`.
`changed_sections_inspected` must be true. Disposition `unchanged` is permitted
only when every dimension is unchanged; it retains original findings and source
evidence. `reinspect` requires fresh inspection of every owned path in that unit.
`uncertain` requires blocked status. Omission performs the full source recheck.
Coordinators cannot submit reconciliation waivers. Never decide irrelevance from
a filename or from the preserved source alone.

The compiler replays both source captures, complete document bytes and the
original coverage proof at publication and acceptance. It binds the new semantic
judgment to its worker payload and preserves original validation obligations and
handoffs. Independent final review, scientific checks, validator ownership,
native CI requirements, and the two-batch boundary continue unchanged.
