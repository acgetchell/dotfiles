"""Publish an isolated audit using only its runtime-emitted input."""

import json
import subprocess
import sys
from pathlib import Path

if __name__ == "__main__":
    entry = json.loads(Path(sys.argv[1]).read_text())
    dispatch = entry["dispatch"]
    payload = {
        "changes": [],
        "commands_executed": [],
        "command_policy_attested": True,
        "files_inspected": dispatch["owned_paths"],
        "nearby_contract_owners": dispatch["required_read_paths"],
        "findings": [],
        "validation_requirements": [],
        "handoffs": [],
        "limitations": [],
        "scope_limitations": [],
        "status": "no-findings",
    }
    payload_bytes = (json.dumps(payload, sort_keys=True) + "\n").encode()
    subprocess.run(dispatch["worker_payload_persistence"]["publish_command"], input=payload_bytes, capture_output=True, check=True, timeout=30)  # noqa: S603 - fixture dispatch
    sys.stdout.buffer.write(payload_bytes)
