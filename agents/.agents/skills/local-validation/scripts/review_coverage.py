"""Verify CodeRabbit coverage across included RRT reviews of the same checkout."""

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from functools import partial
from itertools import batched
from pathlib import Path

from research_repo_tools import review
from research_repo_tools.evidence import Evidence, Provenance, deterministic_json, load_evidence, publish_evidence, sha256
from research_repo_tools.git_inspect import git_diff_paths_bytes
from research_repo_tools.path_identity import MissingPath, PathInventory, PathObservation, RegularFile, fingerprint_paths, observe_paths
from research_repo_tools.process import ExecutableNotFoundError, run_git_bytes
from research_repo_tools.review_protocol import CompletedReview, FailedReview, IncompleteReview, ReviewResult

SCHEMA = "dotfiles/review-coverage/v1"
INSTRUCTIONS = (b"AGENTS.md", b".coderabbit.yaml", b".coderabbit.yml")


def _git(root: Path, *arguments: str) -> bytes:
    options = ["--no-pager", "--no-optional-locks", "--no-replace-objects", "-c", "core.fsmonitor=false"]
    return run_git_bytes([*options, *arguments], cwd=root).stdout


def _paths(data: bytes) -> set[bytes]:
    if data and not data.endswith(b"\0"):
        msg = "Unterminated Git path inventory"
        raise ValueError(msg)
    return set(data[:-1].split(b"\0")) if data else set()


def _index(root: Path) -> dict[bytes, bytes]:
    entries = {}
    for record in _paths(_git(root, "ls-files", "-v", "--stage", "-z")):
        header, name = record.split(b"\t", 1)
        flag, mode, oid, stage = header.split()
        if flag != b"H" or mode not in {b"100644", b"100755", b"120000"} or stage != b"0":
            raise ValueError(f"Cannot verify hidden, unmerged or unsupported index entry {name!r}")
        entries[name] = mode + b" " + oid
    return entries


def _rename_diff(root: Path, anchor: str, score: int, *paths: str) -> bytes:
    """List all candidates, or just matches among the given literal paths."""
    options = ["--cached", "--raw", "-z", "--no-abbrev", "--no-ext-diff", "--no-textconv", f"--find-renames={score}%"]
    filters = ["--diff-filter=R", "-l0"] if paths else ["--diff-filter=ADR"]
    return _git(root, "--no-literal-pathspecs", "diff", *options, *filters, anchor, "--", *paths)


def _competes(query: partial[bytes], fixed: bytes, alternatives: set[bytes], inventory: set[bytes]) -> bool:
    """Let Git test one side against the remaining partners at the reported score or better."""
    for group in batched(sorted(alternatives), 64, strict=False):
        # Even a literal file path selects children on the other side of a
        # file/directory replacement. Exclude them before Git chooses a winner
        # so the original partner cannot mask an equally good alternative.
        selected = {fixed, *group}
        prefixes = tuple(path + b"/" for path in selected)
        extra = sorted(path for path in inventory - selected if path.startswith(prefixes))
        specs = [f":(literal){os.fsdecode(path)}" for path in sorted(selected)]
        specs.extend(f":(exclude,literal){os.fsdecode(path)}" for path in extra)
        records = query(*specs).split(b"\0")[:-1]
        for _, source, target in batched(records, 3, strict=True):
            if (source == fixed and target in group) or (target == fixed and source in group):
                return True
    return False


def _rename_pairs(root: Path, anchor: str) -> dict[bytes, tuple[bytes, bytes]]:
    """Credit only moves with a unique partner in both directions."""
    fields = iter(_rename_diff(root, anchor, 50).split(b"\0"))
    sources = {}
    targets = {}
    candidates = []
    while header := next(fields, b""):
        old_mode, new_mode, before, after, status = header.removeprefix(b":").split()
        name = next(fields, b"")
        destination = next(fields, b"") if status.startswith(b"R") else name
        if not name or not destination:
            msg = "Incomplete Git rename inventory"
            raise ValueError(msg)
        if status != b"A":
            sources[name] = before
        if status != b"D":
            targets[destination] = after
        if status.startswith(b"R") and old_mode.startswith(b"100") and new_mode.startswith(b"100"):
            candidates.append((name, destination, int(status[1:]), header))
    source_counts = Counter(sources.values())
    target_counts = Counter(targets.values())
    inventory = sources.keys() | targets.keys()
    pairs = {}
    for old, new, score, header in candidates:
        if source_counts[sources[old]] != 1 or target_counts[targets[new]] != 1:
            continue
        # Git's 100% threshold only checks blob equality. Do not infer an
        # exact match from the displayed percentage for different blobs.
        if sources[old] != targets[new]:
            query = partial(_rename_diff, root, anchor, score)
            if score == 100 or _competes(query, old, targets.keys() - {new}, inventory) or _competes(query, new, sources.keys() - {old}, inventory):
                continue
        pairs[old] = new, header
    return pairs


def _identities(root: Path, anchor: str) -> tuple[dict[str, str], frozenset[str], dict[str, str]]:
    """Fingerprint the pending snapshot and identify outgoing changes hidden by it."""
    env = {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"}
    # The anchor-to-index diff alone loses committed paths restored to the
    # anchor in the index. Compare the two commits independently of local edits.
    committed = _paths(_git(root, "diff", "--name-only", "--no-renames", "--no-ext-diff", "--no-textconv", "-z", anchor, "HEAD", "--"))
    outgoing = _paths(git_diff_paths_bytes(root, base=anchor, cached=True, env=env).stdout)
    staged = _paths(git_diff_paths_bytes(root, cached=True, env=env).stdout)
    dirty = _paths(git_diff_paths_bytes(root, env=env).stdout)
    new = _paths(_git(root, "ls-files", "--others", "--exclude-standard", "-z"))
    local = dirty | new
    partial = local & staged
    masked = committed & (staged | local)
    index = _index(root)
    # An index deletion can now be a directory or sit below a replacement
    # file. As in RRT, bind the deletion separately from any new leaves.
    deleted = outgoing - index.keys() - new
    inventory = observe_paths(root, sorted((outgoing | local) - deleted))
    identities = {}
    removed = (PathObservation(name, MissingPath()) for name in sorted(deleted))
    for item in (*inventory.observations, *removed):
        name = item.name
        fingerprint = fingerprint_paths(PathInventory(inventory.policy, (item,)))
        # Git can carry a different executable bit from the native filesystem.
        # A staged deletion followed by a new file at the same name is partial too.
        extra = b""
        if name in partial:
            extra = index.get(name, b"deleted")
        elif isinstance(item.value, RegularFile) and name in index and (name not in dirty or os.name == "nt"):
            extra = index[name].split()[0]
        elif isinstance(item.value, RegularFile):
            extra = b"100755" if item.value.executable else b"100644"
        identities[os.fsdecode(name)] = sha256(fingerprint.encode("ascii") + extra)
    renames = {}
    if deleted:
        unstable = local | masked
        for old, (new_path, header) in _rename_pairs(root, anchor).items():
            if old not in deleted or new_path not in outgoing or {old, new_path} & unstable:
                continue
            source, target = os.fsdecode(old), os.fsdecode(new_path)
            # Bind both path fingerprints, both modes and both Git blob IDs. A previous
            # destination-only receipt cannot establish a newly discovered move.
            pair = header + identities[source].encode("ascii") + identities[target].encode("ascii")
            identities[source] = sha256(b"from\0" + pair)
            identities[target] = sha256(b"to\0" + pair)
            renames[source] = target
    return identities, frozenset(map(os.fsdecode, masked)), renames


def _decode(payload: bytes) -> dict[str, int]:
    entries: object = json.loads(payload)
    if not isinstance(entries, dict):
        msg = "Expected an object of reviewed identities"
        raise TypeError(msg)
    covered: dict[str, int] = {}
    for key, count in entries.items():
        if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key) or type(count) is not int or count < 0:
            msg = "Invalid review evidence entry"
            raise ValueError(msg)
        covered[key] = count
    return covered


@dataclass(frozen=True)
class Selection:
    """The base tip and comparison tree stay fixed across a content-preserving commit."""

    source: Provenance
    files: dict[str, str]
    masked: frozenset[str]
    renames: dict[str, str]
    directory: Path

    def retained(self) -> dict[str, int]:
        """Return only verified per-path identities and their review's finding count."""
        try:
            receipt = load_evidence(self.directory / "coverage.json", self.directory / "manifest.json")
            if receipt.payload_schema != SCHEMA or receipt.sources != (("base", self.source),):
                return {}
            return _decode(receipt.payload)
        except FileNotFoundError:
            return {}
        except TypeError, ValueError, RecursionError:
            print("Ignoring invalid review evidence.", file=sys.stderr)
            return {}

    def save(self, covered: dict[str, int]) -> None:
        """Store finding counts by file identity with base provenance outside the reviewed tree."""
        receipt = Evidence(deterministic_json(covered), SCHEMA, (("base", self.source),))
        publish_evidence(receipt, self.directory / "coverage.json", self.directory / "manifest.json")


def _selection(root: Path, base: str | None) -> Selection:
    ref = "HEAD" if base is None else base
    tip = _git(root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode("ascii").strip()
    if base == review.DEFAULT_BASE and _git(root, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}").decode("ascii").strip() != tip:
        msg = "Ambiguous origin/main. Resolve the local ref conflict before reviewing."
        raise ValueError(msg)
    (anchor,) = _git(root, "merge-base", "--all", "HEAD", tip).decode("ascii").split()
    branch = _git(root, "rev-parse", "--symbolic-full-name", "HEAD")
    checkout = sha256(os.fsencode(root) + b"\0" + branch)
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    directory = (cache / "dotfiles" / "review-coverage" / checkout / tip).resolve()
    if directory.is_relative_to(root):
        msg = "Use a review cache outside the worktree"
        raise ValueError(msg)
    policy = fingerprint_paths(observe_paths(root, INSTRUCTIONS))
    source = Provenance(tip, harness_sha256=policy, context=(("checkout", checkout), ("merge-base", anchor)))
    files, masked, renames = _identities(root, anchor)
    return Selection(source, files, masked, renames, directory)


def _incomplete(missing: dict[str, str], findings: int) -> IncompleteReview:
    reason = "Hold the push. Missing review coverage for " + ", ".join(map(ascii, sorted(missing)))
    if "masked_committed_change" in missing.values():
        reason += ". Local edits hide committed changes. Recheck after committing the reviewed content."
    return IncompleteReview(1, reason, findings, len(missing), tuple(sorted(missing.items())))


def _verify(selection: Selection, result: CompletedReview | None) -> FailedReview | None:
    """A reused completion can confirm a previous review but cannot add coverage."""
    if result and result.skipped:
        return FailedReview(1, "CodeRabbit skipped the review. Hold the push.")
    if not selection.files and not selection.masked:
        return FailedReview(1, "No outgoing changes selected. Check the review base and scope.")
    retained = selection.retained()
    current = selection.files.keys() & result.reviewed_files if result and not result.reused else set()
    paired = {old for old, new in selection.renames.items() if new in current and old not in current}
    covered = {}
    # A fresh review can cover a pending correction before it is committed.
    # Never let retained worktree evidence vouch for a different pushed HEAD.
    missing = dict.fromkeys(selection.masked - current, "masked_committed_change")
    for path, identity in selection.files.items():
        if result and (path in current or path in paired):
            covered[identity] = result.findings
        elif identity in retained:
            covered[identity] = retained[identity]
        else:
            missing.setdefault(path, "missing_review_evidence")
    if current:
        selection.save(covered)
    if any(covered.values()):
        print("Coverage includes reviews with findings. Reconcile those findings before pushing.", file=sys.stderr)
    if missing:
        return _incomplete(missing, result.findings if result else 0)
    if selection.masked:
        print("Pending changes cover committed paths. Recheck coverage after committing and before pushing.", file=sys.stderr)
    reused = len(covered) - len(current) - len(paired)
    print(
        f"Verified coverage at base {selection.source.revision} ({len(current)} newly reviewed, {len(paired)} rename sources, {reused} retained).",
        file=sys.stderr,
    )
    return None


def _run(root: Path, base: str | None) -> ReviewResult:
    before = _selection(root, base)
    result = review.start(root, base=base)
    if not isinstance(result, CompletedReview):
        return result
    if _selection(root, base) != before:
        return FailedReview(1, "Review selection changed during the run. Hold the push.")
    return _verify(before, result) or result


def main() -> int:
    """Run one included review or recheck an existing receipt offline."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--base")
    scope.add_argument("--uncommitted", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        if args.check:
            failure = _verify(_selection(Path.cwd(), args.base), None)
            if failure:
                print(failure.reason, file=sys.stderr)
                return 1
            return 0
        result = _run(Path.cwd(), args.base)
    except (ExecutableNotFoundError, OSError, ValueError, subprocess.SubprocessError) as error:
        result = FailedReview(1, f"Cannot verify review coverage. {error}")
    except KeyboardInterrupt:
        result = FailedReview(130, "CodeRabbit review interrupted")
    return review.report(result)


if __name__ == "__main__":
    raise SystemExit(main())
