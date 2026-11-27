"""Regenerate docs/design/SPEC_V1_FIELDS.md from the models + defaults.yaml (Change 7).

Usage: python tools/gen_field_reference.py   (a unit test fails when the file is stale)
"""

from __future__ import annotations

from pathlib import Path

from due.spec.catalog import render_markdown

TARGET = Path(__file__).resolve().parent.parent / "docs" / "design" / "SPEC_V1_FIELDS.md"

if __name__ == "__main__":
    TARGET.write_text(render_markdown() + "\n", encoding="utf-8")
    print(f"wrote {TARGET}")
