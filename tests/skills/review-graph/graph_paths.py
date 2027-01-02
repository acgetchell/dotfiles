"""Checkout paths shared by graph regression tests and standalone test drivers."""

from pathlib import Path

TESTS = Path(__file__).resolve().parent
REPOSITORY_ROOT = TESTS.parents[2]
SKILL_ROOT = REPOSITORY_ROOT / "agents/.agents/skills"
SCRIPTS = SKILL_ROOT / "review-graph/scripts"
REFERENCES = SCRIPTS.parent / "references"
