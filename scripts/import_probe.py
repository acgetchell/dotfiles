"""Observe installed dependencies or checkout imports in a fresh interpreter."""

import sys
from importlib import import_module

if __name__ == "__main__":
    # Only source probes opt into the caller's directory. Never change the isolated import path.
    if sys.argv[1] in {"labels", "yaml", "deferred"}:
        sys.path[0] = "."
    match sys.argv[1]:
        case "tooling":
            import_module("research_repo_tools")
        case "editable":
            from importlib.metadata import version
            from pathlib import Path

            package = import_module("cloud_editable_fixture")
            if package.__file__ is None or not Path(package.__file__).samefile(sys.argv[2]):
                sys.exit("editable import did not resolve to the fixture source")
            print(package.VALUE)
            print(version("cloud-editable-fixture"))
        case "scanner":
            import json
            import platform
            from importlib import metadata

            try:
                installed = metadata.version("semgrep")
            except metadata.PackageNotFoundError:
                installed = None
            print(json.dumps({"python_executable": sys.executable, "python_version": platform.python_version(), "semgrep_version": installed}))
        case "scanner-stack" if sys.platform != "win32":
            import json
            import resource
            from pathlib import Path

            from semgrep.core_runner import setrlimits_preexec_fn

            before = resource.getrlimit(resource.RLIMIT_STACK)
            setrlimits_preexec_fn()
            executable = Path(sys.executable)
            if sys.argv[2] == "canonical-alias":
                executable = executable.parent.parent.resolve() / "bin" / executable.name
            print(
                json.dumps(
                    {"before": before, "after": resource.getrlimit(resource.RLIMIT_STACK), "infinity": resource.RLIM_INFINITY, "executable": str(executable)}
                )
            )
        case "labels":
            import json

            labels = vars(import_module("review_graph_independent"))["CHECK_LABELS"]
            if {"review_graph_git", "review_graph_schema"} & sys.modules.keys():
                sys.exit("eager validation imports")
            try:
                labels["fallback"] = "changed"
            except TypeError:
                print(json.dumps(labels))
            else:
                sys.exit("mutable protocol labels")
        case "yaml":
            import yaml

            if hasattr(yaml, "CSafeLoader"):
                del yaml.CSafeLoader
            before = sys.path.copy()
            validator = import_module("skill_validate")
            loaders = validator.frontmatter_yaml
            if sys.path != before or loaders.SAFE_YAML_LOADER is not loaders.PythonSkillLoader or not issubclass(loaders.SAFE_YAML_LOADER, yaml.SafeLoader):
                sys.exit("incorrect import fallback")
            metadata, error = validator.parse_frontmatter("name: example\ndescription: Example.")
            if error or metadata != {"name": "example", "description": "Example."}:
                sys.exit("incorrect frontmatter handling")
            if "research_repo_tools.selection" in sys.modules:
                sys.exit("unexpected import of research_repo_tools.selection")
        case "deferred":
            import_module(sys.argv[2])
            if loaded := set(sys.argv[3:]) & sys.modules.keys():
                sys.exit(f"eager imports: {loaded}")
            print("deferred")
        case _:
            sys.exit("unknown import probe")
