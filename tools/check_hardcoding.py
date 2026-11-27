"""ADR-011 lint: no hard-coded behaviour in src/due.

Flags, outside an explicit allow-list:
  * numeric literals other than 0, 1, -1 (timeouts, sizes, limits, ports, retry counts …)
  * URL literals (http:// or https://)
A line may opt out with `# due: allow-literal` plus a reason (reviewed in code review).

Usage: python tools/check_hardcoding.py [src_dir]   → exit 1 when violations are found.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ALLOWED_NUMBERS = {0, 1, -1}
URL_RE = re.compile(r"https?://[\w.-]+\.[A-Za-z]{2,}")  # a real host, not just a scheme mention
NOQA = "due: allow-literal"
# Modules whose literals are definitional/protocol facts by design (ADR-011).
ALLOW_MODULES = {"_brand.py", "units.py"}


def _violations(path: Path) -> list[str]:
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines()
    tree = ast.parse(source, filename=str(path))
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                docstrings.add(id(body[0].value))
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or id(node) in docstrings:
            continue
        line = lines[node.lineno - 1] if node.lineno <= len(lines) else ""
        if NOQA in line:
            continue
        value = node.value
        if isinstance(value, bool):
            continue
        if isinstance(value, int | float) and value not in ALLOWED_NUMBERS:
            found.append(f"{path}:{node.lineno}: numeric literal {value!r}; move it to defaults.yaml")
        elif isinstance(value, str) and URL_RE.search(value):
            found.append(f"{path}:{node.lineno}: URL literal {value[:60]!r}; make it configurable")
    return found


def main(argv: list[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parent.parent / "src" / "due"
    problems: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if path.name in ALLOW_MODULES:
            continue
        problems += _violations(path)
    for p in problems:
        print(p)
    print(f"hard-coding check: {len(problems)} violation(s) in {root}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
