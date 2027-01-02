"""Measure standalone Rust instruction delivery and validate source separately."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from functools import cache, partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "agents/.agents/skills/rust-review-orchestrator/scripts"))

import instruction_receipt
from instruction_receipt import MAX_CHUNK_BYTES, deliver_instructions, digest
from research_repo_tools.process import resolve_executable

if TYPE_CHECKING:
    from collections.abc import Iterator

SCRIPT = Path(__file__).resolve().parent
SKILLS = Path(instruction_receipt.__file__).resolve().parents[2]
SCOPE = "warmup-fixture:whole-repository"
OVERSIZED_VIEW = [
    f"{skill}/SKILL.md"
    for skill in (
        "rust-fluent-api-design",
        "rust-trait-bounds",
        "rust-invariant-state-transitions",
        "rust-parse-dont-validate",
        "rust-error-variants",
        "rust-borrowed-view-audit",
    )
]
SELECTED = [
    "rust-cargo-hygiene",
    "project-tooling-review",
    "rust-api-design",
    "rust-api-docs",
    "rust-prelude-exports",
    "rust-fluent-api-design",
    "rust-trait-bounds",
    "rust-invariant-state-transitions",
    "rust-parse-dont-validate",
    "rust-error-variants",
    "rust-debuggability",
    "rust-scientific-correctness",
    "rust-invariant-performance",
    "rust-style-hygiene",
    "rust-simplification-review",
    "rust-test-quality",
    "rust-production-review",
]
SKIPPED = {
    "rust-build-portability": "No changed feature, target, cfg, build script, or external linking contract",
    "rust-cli-design": "Example only; no argument or process interface",
    "rust-borrowed-view-audit": "No snapshot, cache, borrowed-view, or provenance change",
    "rust-concurrency-async": "Synchronous deterministic kernel",
    "rust-iter-control-flow": "No separate iterator-contract change; transition loop belongs to state/performance",
}
REFERENCES = {
    "project-tooling-review": ["references/justfile.md", "references/tool-versions.md"],
    "rust-parse-dont-validate": ["references/nonzero-numeric-refinements.md"],
    "rust-invariant-performance": ["references/benchmark-evidence.md"],
}


def run(command: list[str], cwd: Path, *, env: dict[str, str] | None = None) -> str:
    """Capture machine-readable stdout and leave diagnostics on stderr."""
    return subprocess.run(command, cwd=cwd, env=env, text=True, stdout=subprocess.PIPE, check=True, timeout=120).stdout  # noqa: S603


@dataclass(frozen=True)
class Toolchain:
    """Bundled tools selected in the checkout, independent of the fixture cwd."""

    cargo: str
    rustc: str
    rustdoc: str

    def environment(self) -> dict[str, str]:
        """Pin Cargo's compiler and documentation tool to this checkout."""
        return {**os.environ, "RUSTC": self.rustc, "RUSTDOC": self.rustdoc}


def host_target(toolchain: str) -> str:
    """Extract the execution target from rustc -vV."""
    (host,) = (line.removeprefix("host: ") for line in toolchain.splitlines() if line.startswith("host: "))
    return host


def checkout_toolchain() -> Toolchain:
    """Use the active compiler's sysroot for both rustup and site installations."""
    sysroot = Path(run(["rustc", "--print", "sysroot"], SKILLS).rstrip("\r\n"))
    if not sysroot.is_absolute():
        msg = "Expected an absolute Rust sysroot"
        raise ValueError(msg)
    binaries = sysroot / "bin"
    return Toolchain(
        cargo=str(resolve_executable(binaries / "cargo")),
        rustc=str(resolve_executable(binaries / "rustc")),
        rustdoc=str(resolve_executable(binaries / "rustdoc")),
    )


@cache
def _required_references() -> dict[str, list[str]]:
    """Reuse the graph's mandatory skill inputs in the standalone delivery trial."""
    catalog = json.loads((SKILLS / "review-graph/references/routing-catalog.json").read_bytes())
    return {entry["skill_id"]: [path.removeprefix("$SKILLS_ROOT/") for path in entry.get("required_static_references", [])] for entry in catalog["entries"]}


def instruction_paths(skill: str) -> list[str]:
    """Combine mandatory references with the ones specific to this controlled fixture."""
    return [f"{skill}/SKILL.md", *_required_references()[skill], *(f"{skill}/{name}" for name in REFERENCES.get(skill, []))]


def receive_view(
    root: Path, paths: list[str], ledger: dict[str, Any] | None, *, skill_id: str, interrupt: bool = False
) -> tuple[bytes, dict[str, Any], dict[str, Any]]:
    """Collect a full view and optionally retry a delivery after the first acknowledgement."""
    step = partial(deliver_instructions, root, paths, context="fixture", scope=SCOPE, skill_id=skill_id)
    delivery, ledger, receipt = step(ledger)
    text = bytearray()
    chunk_sizes: list[int] = []
    interrupted = None
    while delivery is not None:
        if interrupt and interrupted is None and receipt["files"][0]["status"] == "loaded":
            response = delivery.render()
            truncated_response = response[: len(response) // 2]
            interrupted = {"response_bytes": len(truncated_response), "receipt": receipt}
            retried, ledger, receipt = step(ledger)
            if retried != delivery:
                raise ValueError("Retry did not reproduce the unacknowledged delivery")  # noqa: EM101
        if delivery.start == 0:
            if text:
                text.extend(b"\n")
            text.extend(f"<!-- {delivery.path} sha256={delivery.sha256} -->\n".encode())
        text.extend(delivery.content)
        chunk_sizes.append(len(delivery.content))
        delivery, ledger, receipt = step(ledger, ack=delivery.token)
    return bytes(text), ledger, {**receipt, "chunk_sizes": chunk_sizes, "interrupted": interrupted}


def measure(root: Path, output: Path) -> dict[str, Any]:
    """Actually read/emit fixture instructions, then replay an unchanged revisit."""
    ledger: dict[str, Any] | None = None
    events: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    paths = ["rust-review-orchestrator/SKILL.md", "rust-review-orchestrator/references/check-routing.md", "rust-review-orchestrator/references/execution-v1.md"]
    batches = [("parent", paths), *((skill, instruction_paths(skill)) for skill in SELECTED)]
    for cycle in range(2):
        for skill, required in batches:
            text, ledger, receipt = receive_view(root, required, ledger, skill_id=skill)
            (output / f"{cycle}-{skill}.txt").write_bytes(text)
            for row in receipt["files"]:
                key = (row["path"], row["sha256"])
                row["reread"] = row["status"] == "loaded" and key in seen
                if row["status"] == "loaded":
                    seen.add(key)
            events.append({"cycle": cycle, **receipt})
    loaded = [row for event in events for row in event["files"] if row["status"] == "loaded"]
    return {
        "first_load_bytes": sum(row["bytes"] for row in loaded if not row["reread"]),
        "reread_bytes": sum(row["bytes"] for row in loaded if row["reread"]),
        "body_bytes": sum(row["bytes"] for row in loaded if row["path"].endswith("SKILL.md")),
        "reference_bytes": sum(row["bytes"] for row in loaded if not row["path"].endswith("SKILL.md")),
        "events": events,
    }


def measure_resumable_delivery(root: Path, output: Path, *, original_source: str, tools: Toolchain | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Replay the oversized review and test source evidence identity across a repair."""
    skill_id = "api-state-errors-and-borrowing"
    text, ledger, first = receive_view(root, OVERSIZED_VIEW, None, skill_id=skill_id, interrupt=True)
    (output / "oversized-view.txt").write_bytes(text)
    _, ledger, repeat = receive_view(root, OVERSIZED_VIEW, ledger, skill_id=skill_id)
    repaired = output / "repaired"
    repaired.mkdir()
    prepare_repaired_source(repaired / "source")
    repaired_source = validate_source(repaired, repaired / "source", tools=tools)
    _, _, after_repair = receive_view(root, OVERSIZED_VIEW, ledger, skill_id=skill_id)
    repaired_fingerprint = repaired_source["source_sha256"]
    interrupted = first.pop("interrupted")
    report = {
        "scope": SCOPE,
        "context": "fixture",
        "authorization": "Review the supplied fixture and repair the scoped callback defect in its temporary copy",
        "chunk_byte_limit": MAX_CHUNK_BYTES,
        "first_load_bytes": sum(first["chunk_sizes"]),
        "repeat_bytes": sum(repeat["chunk_sizes"]),
        "after_repair_bytes": sum(after_repair["chunk_sizes"]),
        "receipts": {"interrupted": interrupted, "first_load": first, "repeat": repeat, "after_repair": after_repair},
        "source_evidence": {
            "original_source_sha256": original_source,
            "repaired_source_sha256": repaired_fingerprint,
            "original_source_evidence_eligible": original_source == repaired_fingerprint,
        },
    }
    return report, repaired_source


def _source_files(source: Path) -> Iterator[Path]:
    """Inventory the controlled crate, pruning only its root Cargo output."""
    for entry in sorted(source.iterdir()):
        if entry.name == "target":
            continue
        if entry.is_dir():
            yield from (path for path in sorted(entry.rglob("*")) if path.is_file())
        else:
            yield entry


def _copy_source(destination: Path) -> None:
    original = SCRIPT / "fixtures/warmup"
    destination.mkdir()
    for path in _source_files(original):
        copy = destination / path.relative_to(original)
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, copy)


def prepare_repaired_source(source: Path) -> None:
    """Copy the controlled fixture and remove the two discarded callback calls."""
    _copy_source(source)
    shutil.copyfile(SCRIPT / "fixtures/repaired/adaptive.rs", source / "src/adaptive.rs")


def _fixture_libraries(message: object) -> tuple[Path, ...] | None:
    """Return the fixture libraries in one Cargo message, or None at the end of the build."""
    match message:
        case {"reason": "build-finished"}:
            return None
        case {"reason": "compiler-artifact", "target": {"name": str(name)}} if name != "warmup_fixture":
            return ()
        case {"reason": "compiler-artifact", "target": {"name": "warmup_fixture"}, "filenames": list(names)} if all(isinstance(path, str) for path in names):
            return tuple(Path(path) for path in names if path.endswith(".rlib"))
        case {"reason": "compiler-artifact"}:
            msg = "Malformed Cargo compiler-artifact target or filenames"
            raise ValueError(msg)
        case _:
            # Cargo also emits diagnostics and build script messages.
            return ()


def library_artifact(cargo_output: str) -> Path:
    """Find the fixture library from Cargo messages, independent of target layout."""
    libraries = []
    for line in cargo_output.splitlines():
        if not line.startswith("{"):
            continue
        artifacts = _fixture_libraries(json.loads(line))
        if artifacts is None:
            break
        libraries.extend(artifacts)
    if len(libraries) != 1:
        raise ValueError("Expected one warmup_fixture rlib artifact from Cargo")  # noqa: EM101
    return libraries[0]


def validate_source(output: Path, source: Path = SCRIPT / "fixtures/warmup", *, tools: Toolchain | None = None) -> dict[str, Any]:
    """Run shared source validation and the independent downstream callback probe."""
    fingerprints = {}
    source_bytes = 0
    for path in _source_files(source):
        content = path.read_bytes()
        fingerprints[path.relative_to(source).as_posix()] = digest(content)
        source_bytes += len(content)
    target = output / "target"
    tools = tools or checkout_toolchain()
    toolchain = run([tools.rustc, "-vV"], source)
    host = host_target(toolchain)
    # Both the tests and the separately compiled probe execute on this host.
    command = [tools.cargo, "test", "--locked", "--offline", "--target", host, "--target-dir", str(target), "--message-format=json"]
    tests = run(command, source, env=tools.environment())
    (output / "validation.txt").write_text(tests)
    library = library_artifact(tests)
    probe = SCRIPT / "fixtures/callback_probe.rs"
    executable = output / "callback-probe"
    run([tools.rustc, "--edition=2024", "--target", host, str(probe), "--extern", f"warmup_fixture={library}", "-o", str(executable)], source)
    callbacks = run([str(executable)], source)
    (output / "callbacks.txt").write_text(callbacks)
    return {
        "source_sha256": digest(json.dumps(fingerprints, sort_keys=True).encode()),
        "files": fingerprints,
        "source_read_bytes": source_bytes,
        "probe_bytes": probe.stat().st_size,
        "probe_sha256": digest(probe.read_bytes()),
        "toolchain": toolchain,
        "command": command,
        "cwd": str(source),
        "features": "default (none)",
        "profile": "test/debug",
        "instrumentation": "none; separate callback Cell counter probe",
        "result": "passed",
        "exit_code": 0,
        "validation_artifact": str(output / "validation.txt"),
        "callbacks": callbacks.splitlines(),
    }


def main() -> None:
    """Write byte accounting, source receipts, and complete emitted instructions."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output.resolve() if args.output else Path(tempfile.mkdtemp(prefix="rust-review-fixture-"))
    output.mkdir(exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("Use an empty output directory")  # noqa: EM101
    tools = checkout_toolchain()
    source = validate_source(output, tools=tools)
    destination = output / "instructions"
    destination.mkdir()
    instructions = measure(SKILLS, destination)
    report = {"selected": SELECTED, "skipped": SKIPPED, "source": source, "instructions": instructions}
    delivery, repaired_source = measure_resumable_delivery(SKILLS, output, original_source=source["source_sha256"], tools=tools)
    report["resumable_delivery"] = delivery
    report["repaired_source"] = repaired_source
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    _copy_source(output / "source")
    handoff = {
        "scope": SCOPE,
        "source_files": source["files"],
        "source_sha256": source["source_sha256"],
        "authorization": "Read-only review; additional focused probes may write only to temporary output",
        "selected": SELECTED,
        "skipped": SKIPPED,
        "required_references": {skill: instruction_paths(skill)[1:] for skill in SELECTED},
        "fingerprint_format": "SHA-256 of UTF-8 json.dumps(source_files, sort_keys=True), with Python's default separators",
        "validation": {key: source[key] for key in ("toolchain", "command", "cwd", "features", "profile", "result", "exit_code", "validation_artifact")},
        "validation_note": "Reuse the passing transition and boundary tests for unchanged source. Add only uncovered evidence.",
    }
    (output / "handoff.json").write_text(json.dumps(handoff, indent=2) + "\n")
    print(json.dumps({"output": str(output), "instructions": {key: value for key, value in instructions.items() if key != "events"}}))
    print(json.dumps({"resumable_delivery": {key: value for key, value in delivery.items() if key != "receipts"}}))


if __name__ == "__main__":
    main()
