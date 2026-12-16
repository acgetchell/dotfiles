# DOI Metadata Validation

Read this reference only when auditing Markdown DOI labels or verifying DOI
metadata.

Run the checker from the reviewed repository root. Set `skill_dir` to the
absolute directory containing the loaded `SKILL.md`. The example uses the
installed symlink. For a checkout, use the directory
`agents/.agents/skills/scientific-citation-audit` under the dotfiles root.

In a locked uv project, use the reviewed project's exact uv version even if
dotfiles pins a different version. Launch Python first so uv selects the
project and lockfile from the working directory. Passing the script directly
to uv can select the dotfiles project or leave the lock flags ineffective.

```bash
skill_dir="$HOME/.agents/skills/scientific-citation-audit"
uv run --locked python -B "$skill_dir/scripts/validate_reference_dois.py" REFERENCES.md --json
```

For non-uv projects, replace `uv run --locked python` in both examples with
the project's documented isolated Python interpreter. The default check needs
only the standard library. Keep optional dependencies out of system Python.

The script extracts DOI labels from Markdown, queries DOI content negotiation
for CSL JSON metadata, and compares the resolved title with the surrounding
bibliography entry. An explicit DOI in the link text must agree with its
destination. A disagreement reports both identifiers and the referring line,
alongside the destination's metadata checks. Use `--json` for machine-readable output.

For a scholarly `OK`, both the entry and the resolver must supply a publication
year. Every resolver author record must have a usable family or entity name
that appears separately in the author list before the title. Short names count.
Each match uses a distinct span of text. If overlapping names exceed the
search budget, verify the authors manually. A partial assignment cannot
establish that an author is missing.
An explicit list that omits or replaces a resolved name yields `MISMATCH`,
even when other names match. An abbreviated list such as “Adams et al.”,
an unclear title boundary, mixed contributor roles such as “Translated by”,
or missing author or publication year evidence yields `INSUFFICIENT_CONTEXT`
and exit status 1 for manual verification. A definite contradiction still
takes precedence as `MISMATCH`.

Publication years prefer `published-print`, `published`, `published-online`, then
`issued`. JSON retains all these date fields and deposit/index dates in
`date_provenance`; deposit/index/update dates never supply the publication year.
Contradictory publication fields remain `MISMATCH` for primary-record review.
Rows retain `mismatched_fields` and `local_years`. DOI and arXiv identifiers
are excluded from year evidence, including visible link labels. In
`(2024). arXiv:2206.01726`, only 2024 counts.
A resolver year alone is insufficient grounds to change a bibliography. For example,
[NUMDAM](https://www.numdam.org/articles/10.24033/rhm.30/) records 2005 for
10.24033/rhm.30, and
[Hopkins Press](https://www.press.jhu.edu/books/title/10678/matrix-computations)
records 2013 for 10.56021/9781421407944.

A badge-only paragraph or bare DOI link reports `INSUFFICIENT_CONTEXT` when its DOI resolves:
missing author/title/year context is not contradictory metadata. Compare the
resolved identity with `CITATION.cff` or primary metadata. This outcome retains
exit status 1 (manual verification needed), not a successful bibliographic match.
Resolution failures remain `FAIL`; contradictory reference text remains `MISMATCH`.

For project software links, use the same checker with the reviewed project's
locked PyYAML dependency and supply canonical metadata explicitly.

```bash
uv run --locked python -B "$skill_dir/scripts/validate_reference_dois.py" README.md --citation-cff CITATION.cff --json
```

If the lock lacks PyYAML and the project permits a temporary dependency,
use `uv run --locked --with PyYAML python -B` with the same arguments.
For non-uv projects, use an isolated environment that includes PyYAML.
This optional mode reads the root software `doi`, `title`, `authors`, and
`date-released` according to the
[CFF schema guide](https://github.com/citation-file-format/citation-file-format/blob/main/schema-guide.md).
It does not substitute `preferred-citation` or a DOI from `references` or
`identifiers`. Missing or malformed canonical fields produce exit 2.
Plan this option initially when a bibliography points to `CITATION.cff` and a
software concept DOI, including prose about tagged releases archived on Zenodo.

Only links without bibliographic claims can use canonical identity. A small
set of citation-pointer words, including `CITATION.cff`, is recognized; unknown
prose keeps the ordinary bibliography checks. Scholarly references and local
author/title/year claims retain those checks. Canonical comparison requires the
linked and resolved DOI, normalized full title, all author family/entity names,
and release year to match. Missing resolved fields still require review.

JSON reports use `format: "doi-report-v2"`. The `results` array holds one
row per occurrence with its line, resolved metadata, and Markdown `source`
path and digest. Canonical rows also record `local_status` and
`canonical_software` with the CFF path, digest, and checked identity.
The `captures` object maps each distinct `sha256:<hex>` input digest to its
base64-encoded bytes. To reconstruct either file, look up its digest, decode
the value and verify SHA-256 before using the bytes.
A successful canonical check is a new execution; it never rewrites an earlier
nonzero result. In review-graph, preserve both reports as declared validation
artifacts: append a single terminal stdout redirect to an absolute path outside
the repository under the run's proof/artifact store, distinct per DOI command,
and declare that exact path in `allowed_artifacts` with `kind: report` when
planned or expanded (interactive runs outside review-graph may omit the
redirect):

```bash
uv run --locked python -B "$skill_dir/scripts/validate_reference_dois.py" REFERENCES.md --json > /proof-store/references.json
uv run --locked python -B "$skill_dir/scripts/validate_reference_dois.py" README.md --citation-cff CITATION.cff --json > /proof-store/readme.json
```

Follow
[software DOI reconciliation](../../review-graph/references/software-doi-reconciliation.md)
to reconcile readiness without deleting badges or duplicating citation metadata.
For year-only scholarly disagreements supported by primary publication records,
use [scholarly DOI reconciliation](../../review-graph/references/scholarly-doi-reconciliation.md).

Network access is required. If the environment blocks network calls, request
approval and explain that validation must query DOI, Crossref, or publisher
metadata.

A passing network check is not enough. Manually inspect low-confidence matches,
primary algorithm references, and every citation supporting a scientific or
implementation claim.
