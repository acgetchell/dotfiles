"""Exercise the current public working files in a credential-free disposable Linux image."""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from linux_review import (
    FORMATTERS,
    INSTALL_FAILURE,
    RATE_LIMIT,
    SourceIdentity,
    git_source_paths,
    gitlinks,
    provision_summary,
    selected_content_digest,
    source_identity,
)

ROOT = Path(__file__).resolve().parents[1]


def snapshot(destination: Path) -> SourceIdentity:
    """Copy tracked working files; staging explicitly opts new files into the context."""
    before = source_identity(ROOT, include_untracked=False)
    git = shutil.which("git")
    if git is None:
        msg = "Git is required for read-only source selection"
        raise ValueError(msg)
    if destination.is_symlink() or (destination.exists() and any(destination.iterdir())):
        msg = "Docker snapshot requires an empty destination"
        raise ValueError(msg)
    entries = git_source_paths(git, ROOT, include_untracked=False, timeout=30)
    links = gitlinks(git, ROOT)
    for entry in entries:
        path = entry.relative
        if path.name.endswith(".local"):
            raise ValueError(f"Nonportable Docker source selection: {path}")
        source, target = entry.in_checkout(ROOT), destination / path
        if not source.exists() and not source.is_symlink():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            # The source digest distinguishes literal targets such as "file" and "file/".
            target.symlink_to(os.readlink(source), target_is_directory=source.is_dir())  # noqa: PTH115 - keep trailing separators.
        else:
            shutil.copy2(source, target)
    copied = selected_content_digest(destination, entries, links, include_untracked=False)
    if copied != before["content_digest"] or before != source_identity(ROOT, include_untracked=False):
        msg = "Working files changed while preparing the rebuild snapshot; rerun"
        raise ValueError(msg)
    return before


def _provision_diagnostic(log: Path) -> str:
    """Recognize only the fixed setup messages after Docker's build progress prefix."""
    messages = {f"{tool} {reason}" for tool in FORMATTERS for reason in (RATE_LIMIT, INSTALL_FAILURE)}
    markers = {f"linux-review: {message}".encode(): message for message in messages}
    with log.open("rb") as stream:
        for line in stream:
            for marker, message in markers.items():
                if line.rstrip().endswith(marker):
                    return message
    return "Docker build failed. See provision.log in the Linux review artifact"


def main() -> int:
    """Build the image and run the offline check after a successful build and image inspection.

    The receipt records each completed phase's exit code and the image ID when inspection succeeds.
    """
    docker = shutil.which("docker")
    if docker is None:
        msg = "Docker is required only for this disposable integration harness"
        raise ValueError(msg)
    artifacts = ROOT / "target/rebuild"
    artifacts.mkdir(parents=True, exist_ok=True)
    attempt = Path(tempfile.mkdtemp(prefix="ubuntu-", dir=artifacts))
    image = f"dotfiles-rebuild:{attempt.name}"
    report: dict[str, object] = {"status": "failed", "platform": "linux/amd64", "image_tag": image}
    try:
        with tempfile.TemporaryDirectory(prefix="dotfiles-rebuild-source-") as directory:
            source = Path(directory)
            report["source"] = snapshot(source)
            for phase, argv in (
                (
                    "provision",
                    [
                        docker,
                        "build",
                        "--platform",
                        "linux/amd64",
                        "--progress",
                        "plain",
                        "-f",
                        str(source / "tests/rebuild/Dockerfile"),
                        "-t",
                        image,
                        str(source),
                    ],
                ),
                ("offline", [docker, "run", "--rm", "--platform", "linux/amd64", "--network", "none", image]),
            ):
                print(f"Docker {phase}: {attempt / (phase + '.log')}", flush=True)
                with (attempt / f"{phase}.log").open("wb") as log:
                    result = subprocess.run(argv, stdout=log, stderr=subprocess.STDOUT, check=False, timeout=2400)  # noqa: S603 - owned disposable image.
                report[f"{phase}_exit_code"] = result.returncode
                if result.returncode:
                    if phase == "provision":
                        diagnostic = _provision_diagnostic(attempt / "provision.log")
                        report["diagnostic"] = diagnostic
                        provision_summary(diagnostic)
                        print(f"Linux provisioning failed: {diagnostic}")
                    return result.returncode
                if phase == "provision":
                    report["image_id"] = subprocess.run(  # noqa: S603 - public image identity.
                        [docker, "image", "inspect", image, "--format", "{{.Id}}"], capture_output=True, text=True, check=True, timeout=30
                    ).stdout.strip()
        report["status"] = "passed"
        return 0
    finally:
        (attempt / "receipt.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
        print(f"Rebuild receipt: {attempt / 'receipt.json'}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
