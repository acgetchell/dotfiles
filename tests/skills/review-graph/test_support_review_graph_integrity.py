"""Independent digest oracle for frozen snapshots and worker artifacts."""

import hashlib


def fixture_digest(content: bytes) -> str:
    """Compute the SHA-256 identity expected by the published artifact format."""
    return "sha256:" + hashlib.sha256(content).hexdigest()
