"""Extraction integrity (SPEC §3.8, LLD §4.8) and PII protection (SPEC §3.7).

Integrity answers "did DUE get everything the API had?". These are not business data-quality rules.
"""

from due.integrity.checks import CheckResult, UnitStats, evaluate
from due.integrity.pii import PiiGuard, PiiPolicy

__all__ = ["CheckResult", "PiiGuard", "PiiPolicy", "UnitStats", "evaluate"]
