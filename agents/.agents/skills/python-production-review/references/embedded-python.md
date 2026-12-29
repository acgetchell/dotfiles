# Executable Python in strings

Run this check once on the supplied Python scope, including helpers, fixtures
and tests. The source reader owns the evidence. In standalone mode that is
production review. In coordinated reviews it is Python style hygiene. Under
graph command policy, request validator evidence for a reserved command and
inspect the source directly. Never run the reviewed program to classify it.

From the reviewed checkout, use the selected interpreter and the installed
skill path. Pass explicit files from the scope, including untracked inputs.
For staged or historical reviews use the corresponding captured bytes.

```sh
python -I "$SKILLS_ROOT/python-production-review/scripts/embedded_python.py" -- src/controller.py tests/conftest.py
```

The scanner parses source without importing it. By default, it checks
`shell=True` argument lists under both POSIX and Windows rules. Use
`--shell-platform posix` or `--shell-platform windows` for a single target.
POSIX uses the first element as the shell command. Windows converts the
whole sequence into one command line.

Pass the fixture and callers in one invocation. The scanner traces literal
and interpolated helper arguments to generated interpreter launchers,
including shell and `.cmd` wrappers. A fixture returning a wheel installer
can produce a manual `console_scripts` lead. Verify the module, installation
environment and later command lookup by inspection. A lead alone does not
establish that the program ran.

Exit 0 means no candidates,
1 reports candidate locations, and 2 indicates incomplete inspection. Review
the following paths even after a clean scan.

- Trace strings, aliases, concatenation, formatting and templates through
  subprocess wrappers to interpreter arguments, stdin, `exec`, `eval`,
  compiled code and generated programs. Follow file writes to their subsequent
  launch or import, including shebangs, Just recipes and temporary scripts.
  The scanner approximates local assignments and simple wrappers. Inspect
  cross-file calls, branches, dynamically selected interpreters, shell strings,
  indirect writes and generated commands manually.
- A fixed program in a string escapes ordinary formatting, type and import
  checks. With interpolation, input can also become executable syntax.
  An argv list protects shell boundaries but still passes code to Python.
  Locate a reusable helper or fixture before extracting a named module or
  script. Pass varying data as arguments, stdin or JSON. Preserve interpreter
  selection, isolation flags, import paths, process boundaries, streams,
  timeouts, status and failure injection.
- Establish the consumer. A Git configuration flag, arguments following a
  named script, parser samples, captured command records and notebook cells
  inspected as data are distinct from executing source. Explain retained
  exceptions. Follow [changed argument selectors](../../python-test-quality/references/runtime-and-selection.md#changed-subprocess-arguments)
  into unchanged tests.

Record the exact scope and command, source and execution locations, fixed or
dynamic risk, replacement or justification, and affected pytest results or
limits. Include a clean outcome when supported. Supply this in the specialist
trace or accepted graph evidence. Missing paths and unresolved flows remain
limitations for synthesis.
