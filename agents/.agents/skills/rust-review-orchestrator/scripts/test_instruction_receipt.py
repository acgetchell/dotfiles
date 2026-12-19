"""Exercise delivery and invalidation independently of review conclusions."""

import json
import re
import subprocess
import sys
from dataclasses import FrozenInstanceError, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, get_args

import pytest
from instruction_receipt import (
    AwaitingAcknowledgement,
    CompletePass,
    FileProgress,
    LedgerIdentity,
    PassReceipt,
    acknowledge,
    deliver_instructions,
    read_ledger,
    save_ledger,
)

if TYPE_CHECKING:
    from instruction_receipt import Receipt

SCOPE = "repository:changed-files"


def receive(  # noqa: PLR0913 - vary each receipt identity in the fixture
    root: Path, paths: list[str], ledger: dict[str, Any] | None, *, context: str = "live", scope: str = SCOPE, skill_id: str = "api"
) -> tuple[bytes, dict[str, Any], Receipt]:
    """Acknowledge every offered chunk and return the assembled bytes, updated ledger, and final receipt."""
    step = partial(deliver_instructions, root, paths, context=context, scope=scope, skill_id=skill_id)
    delivery, ledger, receipt = step(ledger)
    contents = bytearray()
    while delivery is not None:
        contents.extend(delivery.content)
        delivery, ledger, receipt = step(ledger, ack=delivery.token)
    return bytes(contents), ledger, receipt


@pytest.mark.parametrize("document", ['{"scope":"a","scope":"b"}', '{"loaded":{"token":"a","token":"b"}}'])
def test_duplicate_ledger_fields_are_rejected_before_restore(tmp_path: Path, document: str) -> None:
    path = tmp_path / "ledger.json"
    path.write_text(document, encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate"):
        read_ledger(path)
    assert path.read_text(encoding="utf-8") == document


def test_ledger_identity_construction_and_replacement_share_the_invariant(tmp_path: Path) -> None:
    identity = LedgerIdentity(str(tmp_path), "live", SCOPE)
    assert replace(identity, context="second") == LedgerIdentity(str(tmp_path), "second", SCOPE)
    for root in ("", "relative/path"):
        with pytest.raises(ValueError, match="ledger identity"):
            LedgerIdentity(root, "live", SCOPE)
        with pytest.raises(ValueError, match="ledger identity"):
            replace(identity, root=root)
    with pytest.raises(FrozenInstanceError):
        setattr(identity, "scope", "")  # noqa: B010 - exercise runtime assignment.
    assert identity == LedgerIdentity(str(tmp_path), "live", SCOPE)


def test_delivery_result_accepts_ordered_paths_and_keeps_tuple_unpacking(tmp_path: Path) -> None:
    (tmp_path / "x").write_bytes(b"f")
    step = partial(deliver_instructions, tmp_path, context="live", scope=SCOPE, skill_id="api")
    result = step(("x",), None)
    offer, ledger, receipt = result
    assert result.delivery is offer
    assert offer is not None
    assert result.ledger is ledger
    assert result.receipt is receipt
    assert step(("x",), ledger, ack=offer.token).delivery is None
    (tmp_path / "body.md").write_bytes(b"body")
    single = step("body.md", None).delivery
    assert single is not None
    assert single.content == b"body"
    invalid_chunk: Any = 4.5
    with pytest.raises(ValueError, match="Chunk size"):
        step(("x",), None, chunk_bytes=invalid_chunk)


@pytest.mark.parametrize("complete", [False, True])
def test_presentation_edits_leave_saved_pass_intact(tmp_path: Path, *, complete: bool) -> None:
    (tmp_path / "body.md").write_bytes(b"read me")
    step = partial(deliver_instructions, tmp_path, ["body.md"], context="live", scope=SCOPE, skill_id="api")
    offer, ledger, receipt = step(None)
    assert offer is not None
    if complete:
        _, ledger, receipt = step(ledger, ack=offer.token)
    original = json.dumps(ledger)
    receipt["files"][0]["reread"] = True
    receipt["files"].clear()
    assert json.dumps(ledger) == original
    retried, _, restored = step(ledger)
    assert retried == (None if complete else offer)
    assert restored["files"][0]["status"] == ("reused" if complete else "pending")


def test_offer_replacement_and_acknowledgement_keep_the_previous_receipt() -> None:
    item = FileProgress("body.md", "a" * 64, 12)
    receipt = PassReceipt("owner", invalidated=False, files=(item,))
    initial = AwaitingAcknowledgement(receipt, 0, 4, "b" * 32)
    final = replace(initial, offered_end=12)
    with pytest.raises(ValueError, match="chunk progress"):
        replace(initial, offered_end=13)
    with pytest.raises(ValueError, match="chunk progress"):
        CompletePass(receipt)
    with pytest.raises(ValueError, match="file inventory"):
        replace(receipt, files=(item, item))
    loaded: dict[str, str] = {}
    completed = acknowledge(final, final.token, receipt.signature, loaded)
    assert isinstance(completed, CompletePass)
    assert completed.receipt.files[0].status == "loaded"
    assert loaded == {item.path: item.sha256}
    assert initial.offered_end == 4
    assert initial.receipt.files[0].status == "pending"


def test_unchanged_pass_reuses_bodies_and_shared_references(tmp_path: Path) -> None:
    (tmp_path / "body.md").write_bytes(b"domain checklist\n")
    (tmp_path / "common.md").write_bytes(b"shared contract\n")
    paths = ["body.md", "common.md"]
    body, ledger, first = receive(tmp_path, paths, None)
    assert body == b"domain checklist\nshared contract\n"
    assert [row["status"] for row in first["files"]] == ["loaded", "loaded"]
    body, ledger, reused = receive(tmp_path, paths, ledger)
    assert body == b""
    assert reused["signature"] == first["signature"]
    assert [row["status"] for row in reused["files"]] == ["reused", "reused"]
    body, _, shared = receive(tmp_path, ["common.md"], ledger, skill_id="tests")
    assert body == b""
    assert [row["status"] for row in shared["files"]] == ["reused"]


def test_loaded_cache_without_a_pass_cannot_skip_delivery_or_replace_the_ledger(tmp_path: Path) -> None:
    (tmp_path / "body.md").write_bytes(b"Inspect the change.\n")
    fresh = LedgerIdentity(str(tmp_path), "live", SCOPE).empty_ledger()
    body, completed, _ = receive(tmp_path, ["body.md"], fresh)
    assert body == b"Inspect the change.\n"
    target = tmp_path / "ledger.json"
    save_ledger(target, completed)
    saved = target.read_bytes()
    orphaned = {**completed, "passes": {}}
    with pytest.raises(ValueError, match="loaded files require a recorded pass"):
        receive(tmp_path, ["body.md"], orphaned)
    with pytest.raises(ValueError, match="loaded files require a recorded pass"):
        save_ledger(target, orphaned)
    assert target.read_bytes() == saved


@pytest.mark.parametrize(("field", "bad"), [("scope", None), ("context", 42), ("root", "")])
def test_damaged_identity_cannot_replace_receipts(tmp_path: Path, field: str, bad: object) -> None:
    paths = ["body.md"]
    (tmp_path / paths[0]).write_text("read this")
    _, ledger, _ = receive(tmp_path, paths, None, skill_id="alpha")
    _, ledger, _ = receive(tmp_path, paths, ledger, skill_id="beta")
    if bad is None:
        del ledger[field]
    else:
        ledger[field] = bad
    path = tmp_path / "ledger.json"
    original = json.dumps(ledger).encode()
    path.write_bytes(original)
    command = [
        sys.executable,
        str(Path(__file__).with_name("instruction_receipt.py")),
        "--root",
        str(tmp_path),
        "--ledger",
        str(path),
        "--context",
        "live",
        "--scope",
        SCOPE,
        "--skill-id",
        "alpha",
        *paths,
    ]
    result = subprocess.run(command, capture_output=True, timeout=10, check=False)  # noqa: S603
    assert result.returncode == 2
    assert b"ledger identity" in result.stderr
    assert path.read_bytes() == original


def test_rejected_edit_to_another_pass_preserves_saved_ledger(tmp_path: Path) -> None:
    (tmp_path / "body.md").write_bytes(b"abc")
    _, ledger, _ = receive(tmp_path, ["body.md"], None, skill_id="alpha")
    _, ledger, _ = receive(tmp_path, ["body.md"], ledger, skill_id="beta")
    path = tmp_path / "ledger.json"
    save_ledger(path, ledger)
    original = path.read_bytes()
    candidate = json.loads(original)
    candidate["passes"]["beta"]["receipt"]["files"][0]["status"] = "pending"
    with pytest.raises(ValueError, match="Invalid instruction ledger"):
        save_ledger(path, candidate)
    with pytest.raises(ValueError, match="Invalid instruction ledger"):
        receive(tmp_path, ["body.md"], candidate, skill_id="alpha", scope="new scope")
    assert json.loads(original) == ledger
    assert path.read_bytes() == original


def test_current_offer_resumes_and_completion_has_no_offer_fields(tmp_path: Path) -> None:
    (tmp_path / "body").write_bytes(b"abcdefgh")
    step = partial(deliver_instructions, tmp_path, ["body"], context="live", scope=SCOPE, skill_id="api", chunk_bytes=4)
    first, ledger, _ = step(None)
    assert first is not None
    assert first.content == b"abcd"
    saved = json.loads(json.dumps(ledger))
    assert saved["version"] == 3
    assert saved["passes"]["api"] == {"state": "offered", "receipt": ledger["passes"]["api"]["receipt"], "offset": 0, "offered_end": 4, "token": first.token}
    second, ledger, _ = step(saved, ack=first.token)
    assert second is not None
    assert second.content == b"efgh"
    done, ledger, receipt = step(ledger, ack=second.token)
    assert done is None
    assert receipt["files"][0]["status"] == "loaded"
    assert ledger["passes"]["api"] == {"state": "complete", "receipt": receipt}
    with pytest.raises(ValueError, match="does not match"):
        step(ledger, ack=second.token)
    reused, _, receipt = step(ledger)
    assert reused is None
    assert receipt["files"][0]["status"] == "reused"


def test_nested_discovery_extends_completed_view_without_replay(tmp_path: Path) -> None:
    paths = ["parser/SKILL.md", "parser/modeling.md", "shared/numeric.md"]
    contents = [b"Read modeling.md", b"Read ../shared/numeric.md", b"numeric rules\n" * 1000]
    for name, content in zip(paths, contents, strict=True):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(content)
    ledger: dict[str, Any] | None = None
    for count, content in enumerate(contents, start=1):
        delivered, ledger, receipt = receive(tmp_path, paths[:count], ledger)
        assert delivered == content
        assert [row["status"] for row in receipt["files"]] == ["reused"] * (count - 1) + ["loaded"]
        assert receipt["invalidated"] == (count > 1)
        _, _, complete = receive(tmp_path, paths[:count], None)
        assert receipt["signature"] == complete["signature"]


def test_unacknowledged_chunk_cannot_complete_an_expanded_view(tmp_path: Path) -> None:
    paths = ["body.md", "extra.md"]
    for name in paths:
        (tmp_path / name).write_bytes(name.encode())
    step = partial(deliver_instructions, tmp_path, context="live", scope=SCOPE, skill_id="api", chunk_bytes=4)
    first, ledger, _ = step(paths[:1], None)
    assert first is not None
    interrupted, ledger, _ = step(paths[:1], ledger, ack=first.token)
    assert interrupted is not None
    with pytest.raises(ValueError, match="does not match"):
        step(paths, ledger, ack=interrupted.token)
    delivered, _, receipt = receive(tmp_path, paths, ledger)
    assert delivered == b"body.mdextra.md"
    assert receipt["invalidated"]


@pytest.mark.parametrize(("field", "invalid"), [("path", "other.md"), ("sha256", "0" * 64), ("bytes", 20)])
def test_expansion_rejects_an_inconsistent_saved_prefix(tmp_path: Path, field: str, invalid: str | int) -> None:
    paths = ["body.md", "extra.md"]
    for name in paths:
        (tmp_path / name).write_bytes(name.encode())
    _, ledger, _ = receive(tmp_path, paths[:1], None)
    ledger["passes"]["api"]["receipt"]["files"][0][field] = invalid
    with pytest.raises(ValueError, match="Invalid instruction ledger file inventory"):
        receive(tmp_path, paths, ledger)


@pytest.mark.parametrize("change", ["body", "reference", "replacement", "removal", "order", "scope", "context"])
def test_required_changes_force_complete_pass_reload(tmp_path: Path, change: str) -> None:
    paths = ["body.md", "reference.md"]
    for name in paths:
        (tmp_path / name).write_bytes(name.encode())
    _, ledger, original = receive(tmp_path, paths, None)
    context, scope = "live", SCOPE
    if change in {"body", "reference"}:
        (tmp_path / f"{change}.md").write_bytes(b"changed contract")
    elif change == "replacement":
        (tmp_path / "extra.md").write_bytes(b"new required reference")
        paths[-1] = "extra.md"
    elif change == "removal":
        paths.pop()
    elif change == "order":
        paths.reverse()
    elif change == "scope":
        scope = "repository:all-files"
    else:
        context = "after-compaction"
    body, _, receipt = receive(tmp_path, paths, ledger, context=context, scope=scope)
    assert body == b"".join((tmp_path / name).read_bytes() for name in paths)
    assert [row["status"] for row in receipt["files"]] == ["loaded"] * len(paths)
    assert receipt["invalidated"] == (change not in {"scope", "context"})
    assert (receipt["signature"] == original["signature"]) == (change in {"scope", "context"})


def test_changed_reference_rejects_an_unacknowledged_offer(tmp_path: Path) -> None:
    paths = ["body.md", "reference.md"]
    (tmp_path / "body.md").write_bytes(b"domain checklist\n")
    reference = tmp_path / "reference.md"
    reference.write_bytes(b"old reference\n")
    step = partial(deliver_instructions, tmp_path, paths, context="live", scope=SCOPE, skill_id="api")
    body, ledger, _ = step(None)
    assert body is not None
    pending, ledger, _ = step(ledger, ack=body.token)
    assert pending is not None
    reference.write_bytes(b"new reference\n")
    with pytest.raises(ValueError, match="does not match"):
        step(ledger, ack=pending.token)
    content, _, receipt = receive(tmp_path, paths, ledger)
    assert content == b"domain checklist\nnew reference\n"
    assert receipt["invalidated"] is True
    assert [row["reread"] for row in receipt["files"]] == [True, False]


def test_missing_or_outside_reference_fails_before_recording(tmp_path: Path) -> None:
    (tmp_path / "body.md").write_bytes(b"loaded")
    _, ledger, _ = receive(tmp_path, ["body.md"], None)
    original = json.dumps(ledger)
    step = partial(deliver_instructions, context="live", scope=SCOPE, skill_id="api")
    with pytest.raises(FileNotFoundError):
        step(tmp_path, ["missing.md"], ledger)
    (tmp_path / "nested").mkdir()
    (tmp_path / "outside.md").write_bytes(b"outside")
    with pytest.raises(ValueError, match="inside"):
        step(tmp_path / "nested", ["../outside.md"], ledger)
    assert json.dumps(ledger) == original


_LedgerDamage = Literal["unknown-status", "missing-file", "completed-with-offer", "out-of-range", "split-start", "split-end", "invalid-token"]


@pytest.mark.parametrize("damage", get_args(_LedgerDamage))
def test_invalid_saved_progress_is_rejected_on_retry_and_ack(tmp_path: Path, damage: _LedgerDamage) -> None:
    (tmp_path / "body.md").write_bytes("one🦀two".encode())
    step = partial(deliver_instructions, tmp_path, ["body.md"], context="live", scope=SCOPE, skill_id="api", chunk_bytes=4)
    offered, ledger, _ = step(None)
    assert offered is not None
    state = ledger["passes"]["api"]
    match damage:
        case "unknown-status":
            state["receipt"]["files"][0]["status"] = "complete"
        case "missing-file":
            state["receipt"]["files"].clear()
        case "completed-with-offer":
            state["receipt"]["files"][0]["status"] = "loaded"
        case "out-of-range":
            state["offered_end"] = 100
        case "split-start":
            state.update(offset=4, offered_end=7)
        case "split-end":
            state["offered_end"] = 4
        case "invalid-token":
            state["token"] = "é" + offered.token[1:]
    for ack in (None, offered.token):
        with pytest.raises(ValueError, match="Invalid instruction ledger"):
            step(ledger, ack=ack)


def test_smaller_retry_replaces_only_the_unacknowledged_offer(tmp_path: Path) -> None:
    (tmp_path / "body.md").write_bytes(b"firstsecondthird")
    step = partial(deliver_instructions, tmp_path, ["body.md"], context="live", scope=SCOPE, skill_id="api")
    first, ledger, _ = step(None, chunk_bytes=5)
    assert first is not None
    large, ledger, _ = step(ledger, ack=first.token)
    assert large is not None
    retry, ledger, _ = step(ledger, chunk_bytes=6)
    assert retry is not None
    assert retry.start == large.start == 5
    assert retry.content == b"second"
    with pytest.raises(ValueError, match="does not match"):
        step(ledger, ack=large.token)
    last, ledger, _ = step(ledger, ack=retry.token)
    assert last is not None
    assert last.content == b"third"
    end, _, receipt = step(ledger, ack=last.token)
    assert end is None
    assert receipt["files"][0]["status"] == "loaded"


def test_truncated_cli_response_requires_acknowledgement_and_resumes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONIOENCODING", "ascii")
    payload = b"a\r\n" + "🦀".encode() + b"\r\n"
    (tmp_path / "body.md").write_bytes(payload)
    (tmp_path / "empty.md").write_bytes(b"")
    ledger = tmp_path / "ledger.json"
    helper = Path(__file__).with_name("instruction_receipt.py")
    command = [
        sys.executable,
        str(helper),
        "--root",
        str(tmp_path),
        "--ledger",
        str(ledger),
        "--context",
        "live",
        "--scope",
        SCOPE,
        "--skill-id",
        "api",
        "--chunk-bytes",
        "5",
        "body.md",
        "empty.md",
    ]

    def invoke(*args: str) -> bytes:
        return subprocess.run([*command, *args], capture_output=True, check=True, timeout=10).stdout  # noqa: S603

    def ack_token(response: bytes) -> str:
        footer = response.rsplit(b"\n", 2)[-2]
        match = re.fullmatch(rb"<!-- ACK ([0-9a-f]{32}) -->", footer)
        assert match is not None
        token = match.group(1)
        assert isinstance(token, bytes)
        return token.decode("ascii")

    first = invoke()
    assert first.split(b"\n", 1)[1].startswith(b"a\r\n\n<!-- ACK ")
    second = invoke("--ack", ack_token(first))
    header, _, _ = second.partition(b"\n")
    assert (json.loads(header)["start"], json.loads(header)["end"]) == (3, 8)
    truncated = second[: len(header) + 3]
    assert b"<!-- ACK " not in truncated
    assert json.loads(ledger.read_bytes())["loaded"] == {}
    assert invoke() == second

    rejected = subprocess.run([*command, "--ack", ack_token(first)], capture_output=True, check=False, timeout=10)  # noqa: S603
    assert rejected.returncode == 2
    assert b"does not match" in rejected.stderr
    assert invoke() == second
    third = invoke("--ack", ack_token(second))
    empty = invoke("--ack", ack_token(third))
    assert list(json.loads(ledger.read_bytes())["loaded"]) == ["body.md"]
    assert json.loads(empty.split(b"\n", 1)[0])["path"] == "empty.md"
    actual = b"".join(response.split(b"\n", 1)[1].rsplit(b"\n", 2)[0] for response in (first, second, third))
    assert actual == payload
    completed = json.loads(invoke("--ack", ack_token(empty)))
    assert completed["complete"] is True
    stored = json.loads(ledger.read_bytes())["passes"]["api"]["receipt"]
    assert stored["signature"] == completed["signature"]
    assert [file["status"] for file in stored["files"]] == ["loaded", "loaded"]
