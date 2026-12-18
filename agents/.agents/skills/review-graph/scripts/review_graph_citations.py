"""Load the adjacent citation skill when invoked from any working directory."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scientific-citation-audit" / "scripts"))
try:
    import bibliography_context as bibliography
    from doi_pipeline import DoiInputs, DoiPlan, DoiRequest, ParsedBibliography, require_fresh_doi_report
    from validate_reference_dois import AuditStatus, DoiResult, ResolvedDoi, YearDisagreement, extract_entries, verify_report_result
finally:
    sys.path.pop(0)

__all__ = [
    "AuditStatus",
    "DoiInputs",
    "DoiPlan",
    "DoiRequest",
    "DoiResult",
    "ParsedBibliography",
    "ResolvedDoi",
    "YearDisagreement",
    "bibliography",
    "extract_entries",
    "require_fresh_doi_report",
    "verify_report_result",
]
