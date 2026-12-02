"""Regenerate docs/reference/cli.md from the CLI itself (due.cli.reference).

Usage: python tools/gen_cli_reference.py   (a unit test fails when the file is stale)
"""

from __future__ import annotations

from pathlib import Path

from due.cli.reference import render_markdown

TARGET = Path(__file__).resolve().parent.parent / "docs" / "reference" / "cli.md"

if __name__ == "__main__":
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(render_markdown(), encoding="utf-8", newline="\n")
    print(f"wrote {TARGET}")
