from __future__ import annotations

import importlib.util
from pathlib import Path

from tests.conftest import REPO_ROOT

_spec = importlib.util.spec_from_file_location(
    "check_hardcoding", REPO_ROOT / "tools" / "check_hardcoding.py"
)
assert _spec and _spec.loader
lint = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lint)


def test_source_tree_has_no_hardcoding() -> None:
    assert lint.main(["x", str(REPO_ROOT / "src" / "due")]) == 0


def test_lint_flags_numbers_and_urls(tmp_path: Path) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "bad.py").write_text(
        '"""Doc mentions https://docs.example.com and 30s."""\n'
        "TIMEOUT = 30\n"
        'URL = "https://api.example.com/v1"\n'
        "OK = 1\n"
        "ALLOWED = 443  # due: allow-literal — reviewed\n"
        'MSG = "must start with http:// or https://"\n',
        encoding="utf-8",
    )
    found = lint._violations(pkg / "bad.py")
    assert len(found) == 2
    assert any("numeric literal 30" in f for f in found)
    assert any("URL literal" in f for f in found)
    assert lint.main(["x", str(pkg)]) == 1
