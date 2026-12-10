"""Validation requirement parsing proves its contract without capturing a repository."""

import subprocess
from copy import deepcopy
from dataclasses import asdict, replace
from typing import Any, cast

import pytest
from review_graph_plan import ValidationArtifact, ValidationRequirement, validation_requirements_from_document
from test_support_review_graph import _sparse_plan_document


@pytest.fixture(autouse=True)
def no_processes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pure parsing scenario must not acquire live source state or launch tools."""

    def forbidden(*_args: Any, **_kwargs: Any) -> None:
        """Fail immediately if validation input parsing tries to launch a subprocess."""
        pytest.fail("validation parsing unexpectedly launched a process")

    monkeypatch.setattr(subprocess, "Popen", forbidden)


def _validation_document() -> dict[str, Any]:
    """Extract the sparse plan's validation inputs for parser tests."""
    return {"validation_requirements": _sparse_plan_document()["validation_requirements"]}


@pytest.mark.parametrize(
    ("status", "source", "rule"),
    [
        ("ignored", "isolated-output-directory", None),
        ("outside-repository", "repository-rule", ".gitignore:1:logs/"),
        ("outside-repository", "isolated-output-directory", ".gitignore:1:logs/"),
        ("ignored", "repository-rule", None),
        ("ignored", "repository-rule", "none"),
        ("ignored", "repository-rule", ".gitignore:1:!logs/"),
    ],
)
def test_artifact_construction_and_edit_require_consistent_provenance(status: str, source: str, rule: str | None) -> None:
    original = ValidationArtifact("logs/", "log", "ignored", "repository-rule", status_rule="nested/.gitignore:2:logs/")
    with pytest.raises(ValueError, match="provenance"):
        ValidationArtifact(original.path, original.kind, status, source, status_rule=rule)
    with pytest.raises(ValueError, match="provenance"):
        replace(original, repository_status=status, status_source=source, status_rule=rule)
    assert original.status_rule == "nested/.gitignore:2:logs/"


def test_validation_requirements_return_typed_values_without_mutating_input() -> None:
    document = _validation_document()
    before = deepcopy(document)

    requirements = validation_requirements_from_document(document, repository_root=None)

    assert len(requirements) == 1
    requirement = requirements[0]
    assert isinstance(requirement, ValidationRequirement)
    assert requirement.requirement_id == "baseline-validation"
    assert requirement.source_state == ("scope", "worktree", "repository")
    assert requirement.commands == ("true",)
    assert requirement.working_directories == tuple(document["validation_requirements"][0]["working_directories"])
    assert requirement.required is True
    assert requirement.baseline is True
    assert document == before


@pytest.mark.parametrize("value", ["false", 0, 1, None])
@pytest.mark.parametrize("field", ["required", "baseline"])
def test_validation_requirements_reject_non_boolean_flags(field: str, value: object) -> None:
    document = _validation_document()
    document["validation_requirements"][0][field] = value
    before = deepcopy(document)

    with pytest.raises(ValueError, match="must be a boolean"):
        validation_requirements_from_document(document, repository_root=None)

    assert document == before


@pytest.mark.parametrize("field", ["required", "baseline", "requires_isolation"])
def test_requirement_construction_and_edit_reject_truthy_text_flags(field: str) -> None:
    (original,) = validation_requirements_from_document(_validation_document(), repository_root=None)
    before = asdict(original)
    candidate: dict[str, Any] = {**before, field: "false"}
    with pytest.raises(ValueError, match=field):
        ValidationRequirement(**candidate)
    with pytest.raises(ValueError, match=field):
        replace(original, **{field: "false"})
    assert asdict(original) == before


@pytest.mark.parametrize("field", ["environment", "canonical_recipe"])
def test_invalid_grouping_keys_fail_before_coalescing(field: str) -> None:
    (original,) = validation_requirements_from_document(_validation_document(), repository_root=None)
    before = asdict(original)
    invalid: dict[str, Any] = {field: []}
    with pytest.raises(ValueError, match="plan provenance"):
        ValidationRequirement(**{**before, **invalid})
    with pytest.raises(ValueError, match="plan provenance"):
        replace(original, **invalid)
    assert asdict(original) == before


@pytest.mark.parametrize(
    "source_state", ["scope", ["scope", "worktree"], ["scope", "worktree", "repository", "extra"], ["scope", " ", "repository"], ["scope", 1, "repository"]]
)
def test_validation_requirements_reject_malformed_source_state(source_state: object) -> None:
    document = _validation_document()
    validation = cast("list[dict[str, object]]", document["validation_requirements"])[0]
    validation["source_state"] = source_state
    before = deepcopy(document)

    with pytest.raises(ValueError, match="source_state must be exactly three bounded non-empty strings"):
        validation_requirements_from_document(document, repository_root=None)

    assert document == before


@pytest.mark.parametrize(
    "field",
    [
        "requirement_id",
        "environment",
        "toolchain",
        "platform",
        "artifact_owner",
        "mutation_lock",
        "request",
        "requested_scope",
        "capture_command",
        "authority",
        "selection_reason",
        "mutation_classification",
        "expected_evidence",
        "elapsed_time_budget",
        "dependency_policy",
        "execution_strategy",
        "independence_basis",
    ],
)
def test_validation_requirements_reject_non_string_configuration(field: str) -> None:
    document = _validation_document()
    validation = cast("list[dict[str, object]]", document["validation_requirements"])[0]
    validation[field] = True
    before = deepcopy(document)

    with pytest.raises(ValueError, match=rf"{field} must be a bounded non-empty string"):
        validation_requirements_from_document(document, repository_root=None)

    assert document == before


@pytest.mark.parametrize("value", [1, [], {}, None, " "])
def test_validation_requirements_reject_malformed_configuration_text(value: object) -> None:
    document = _validation_document()
    validation = cast("list[dict[str, object]]", document["validation_requirements"])[0]
    validation["environment"] = value
    before = deepcopy(document)

    with pytest.raises(ValueError, match="environment must be a bounded non-empty string"):
        validation_requirements_from_document(document, repository_root=None)

    assert document == before
