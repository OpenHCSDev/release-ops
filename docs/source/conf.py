"""Sphinx configuration projected from pyproject.toml via release_ops.sphinx_ext."""

from __future__ import annotations

from pathlib import Path

from release_ops.sphinx_ext import configure_sphinx

configure_sphinx(globals(), Path(__file__).resolve().parents[2])
