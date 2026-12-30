from __future__ import annotations

from release_ops import __version__ as release

project = "release-ops"
copyright = "2026, Tristan Simas"
author = "Tristan Simas"
version = ".".join(release.split(".")[:2])

extensions = [
    "sphinx.ext.autodoc",
    "sphinx.ext.napoleon",
    "sphinx_rtd_theme",
    "release_ops.sphinx_ext",
]

exclude_patterns = ["_build", "Thumbs.db", ".DS_Store"]
html_theme = "sphinx_rtd_theme"
