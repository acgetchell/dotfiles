"""Separate external log destinations from an audit's validation obligation."""

import re
import shlex
from pathlib import Path
from typing import Any

from review_graph_handoffs import literal_command_words


def obligation_identity(identity: dict[str, Any], repository: str) -> dict[str, Any]:
    """Normalize only declared external logs used as terminal stdout redirects."""
    commands = list(identity["commands"])
    artifacts = list(identity["allowed_artifacts"])
    prefixes = commands.copy()
    redirects = []
    for index, artifact in enumerate(identity["allowed_artifacts"]):
        path = artifact["path"]
        external = Path(path).is_absolute() and Path(path).resolve() == Path(path) and not Path(path).is_relative_to(Path(repository))
        suffix = re.compile(r" (?P<redirect>1?>) " + re.escape(shlex.quote(path)) + r"(?P<stderr> 2>&1)?\Z")
        matches = [(position, match) for position, command in enumerate(commands) if (match := suffix.search(command))]
        if artifact["kind"] == "log" and artifact["repository_status"] == "outside-repository" and external and len(matches) == 1:
            position, match = matches[0]
            prefixes[position] = commands[position][: match.start()]
            redirects.append((index, position, match))
    try:
        arguments = [word for prefix in prefixes for word in literal_command_words(prefix)]
    except ValueError:
        arguments = []
    # A compound command or an inline script can compute/read a destination
    # without spelling its absolute path. Keep its exact execution identity.
    if arguments and all(re.fullmatch(r"[\w./:@%+=,\\-]+", word) for word in arguments):
        for index, position, match in redirects:
            basename = Path(artifacts[index]["path"]).name.casefold()
            if any(basename in word.casefold() for word in arguments):
                continue
            placeholder = f"<external-log-{index}>"
            commands[position] = f"{prefixes[position]} {match['redirect']} {placeholder}{match['stderr'] or ''}"
            artifacts[index] = {**artifacts[index], "path": placeholder}
    return {
        **identity,
        "commands": commands,
        "allowed_artifacts": artifacts,
        # Scheduling governs when checks run, not which successful checks an
        # unchanged source judgment requires. Validators retain their exact unit.
        "execution_strategy": "<scheduling>",
        "independence_basis": "<scheduling>",
        "dependency_policy": "<scheduling>",
    }
