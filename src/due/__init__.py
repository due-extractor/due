"""DUE: Declarative Universal Extractor · by Abhishek Manjunatha.

Extract from any API and land it in your data lake, with no custom scripts.
"""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version

from due._brand import BYLINE, DIST, PRODUCT, TAGLINE

try:
    __version__ = _dist_version(DIST)
except PackageNotFoundError:  # running from a source checkout without install
    __version__ = "0.0.0+local"

__all__ = ["BYLINE", "DIST", "PRODUCT", "TAGLINE", "__version__"]
