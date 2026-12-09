"""Shared identity of the findings seeded into each protocol benchmark trial."""

import json

SEED_SUMMARIES = frozenset(f"Seeded regression {index}" for index in range(4))


def seeded_findings_identity(raw: object) -> str:
    """Retain one immutable JSON identity for all fields of the four compiled findings."""
    if not isinstance(raw, list) or len(raw) != len(SEED_SUMMARIES):
        msg = "benchmark must report all four seeded findings"
        raise ValueError(msg)
    ids: set[str] = set()
    summaries: set[str] = set()
    for finding in raw:
        if (
            not isinstance(finding, dict)
            or finding.get("severity") != "P2"
            or not all(isinstance(finding.get(key), str) and finding[key].strip() for key in ("finding_id", "summary", "location", "evidence", "remediation"))
        ):
            msg = "benchmark must report complete compiled records for its seeded findings"
            raise ValueError(msg)
        ids.add(finding["finding_id"])
        summaries.add(finding["summary"])
    if summaries != SEED_SUMMARIES or len(ids) != len(raw):
        msg = "benchmark must report each seeded finding exactly once"
        raise ValueError(msg)
    return json.dumps(raw, sort_keys=True, allow_nan=False, separators=(",", ":"))
