"""MkDocs hook for the docs site (mkdocs.yml `hooks:`).

Published pages may link to internal working documents that stay in the repository only (the plan, HLD,
LLD, experiments: `exclude_docs` in mkdocs.yml). On the public site such a link would be broken, so it is
replaced by its text. A link to a page that doesn't exist at all is left alone, so `--strict` still fails.
"""

from __future__ import annotations

import posixpath
import re
from pathlib import Path
from typing import Any

LINK = re.compile(r"(?<!!)\[([^\]]+)\]\(([^)\s#]+\.md)(#[^)\s]*)?\)")


def on_page_markdown(markdown: str, page: Any, config: Any, files: Any) -> str:
    docs = Path(config["docs_dir"])
    here = posixpath.dirname(page.file.src_uri)
    published = {f.src_uri for f in files.documentation_pages()}

    def unlink(match: re.Match[str]) -> str:
        target = match.group(2)
        if "://" in target:
            return match.group(0)
        path = posixpath.normpath(posixpath.join(here, target))
        internal = path not in published and (docs / path).is_file()
        return match.group(1) if internal else match.group(0)

    return LINK.sub(unlink, markdown)
