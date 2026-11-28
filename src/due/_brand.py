"""Branding: the one sanctioned place for the product name and byline (ADR-011 allow-list)."""

PRODUCT = "DUE"
TAGLINE = "Declarative Universal Extractor"
BYLINE = "by Abhishek Manjunatha"


def version_line(version: str) -> str:
    """`DUE 0.1.0 · by Abhishek Manjunatha`, used by `due --version` and report/alert footers."""
    return f"{PRODUCT} {version} · {BYLINE}"


DIST = "due-extractor"
"""PyPI distribution name (`pip install due-extractor`); the command and import stay `due`."""
