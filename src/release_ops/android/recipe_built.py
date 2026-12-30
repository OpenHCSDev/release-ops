"""Shared python-for-android recipe metadata and bundled Android asset locator."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from release_ops.android.spec import (
    COMPILED_RECIPE_DISTRIBUTIONS,
    AndroidPackagingError,
)
from release_ops.boundary import BoundaryDecodeError, BoundaryMap

SHIBOKEN_SUPPORT_MODULES: frozenset[str] = frozenset(
    {"shibokensupport", "signature_bootstrap"}
)
PYTHON_OPTIMIZE_RE = re.compile(r'PYTHON_OPTIMIZE\s*=\s*"(\d+)"')
REQ_SPLIT_RE = re.compile(r"[=<>!~]")


@dataclass(frozen=True, slots=True)
class RuntimeEnvironmentFacts:
    """Interpreter version, cache tag, site-packages, CA bundle, PySide6, and recipe versions."""

    python_version: str
    cache_tag: str
    ca_bundle: str
    pyside6_version: str
    pyside6_icon: str
    dist_versions: dict[str, str]
    site_dirs: tuple[Path, ...]


def assets_root() -> Path:
    root = Path(__file__).resolve().parent / "assets"
    if not root.is_dir():
        raise AndroidPackagingError(f"Missing bundled Android assets directory: {root}")
    return root


def probe_script_path() -> Path:
    script = Path(__file__).resolve().parent / "_runtime_probe.py"
    if not script.is_file():
        raise AndroidPackagingError(f"Missing Android runtime probe module: {script}")
    return script


def python_optimize_level() -> int:
    """Read the APK Python optimization level from ``FormGenQtActivity.java.in``."""
    activity_template = assets_root() / "keepalive" / "FormGenQtActivity.java.in"
    for match in PYTHON_OPTIMIZE_RE.finditer(activity_template.read_text(encoding="utf-8")):
        return int(match.group(1))
    raise AndroidPackagingError(
        f"Could not locate PYTHON_OPTIMIZE constant in {activity_template}."
    )


def recipe_import_names(requirements_csv: str) -> frozenset[str]:
    """Return top-level import names supplied by python-for-android compiled recipes."""
    names: set[str] = set()
    for raw_req in requirements_csv.split(","):
        cleaned = raw_req.strip()
        if not cleaned:
            continue
        dist_name = REQ_SPLIT_RE.split(cleaned, maxsplit=1)[0].strip().replace("-", "_")
        if dist_name and dist_name != "python3":
            names.add(dist_name)
    if "shiboken6" in names:
        names.update(SHIBOKEN_SUPPORT_MODULES)
    return frozenset(names)


def query_runtime_environment_facts(
    runtime_python: Path,
    extra_recipes: tuple[str, ...] = (),
) -> RuntimeEnvironmentFacts:
    """Query ``runtime_python`` for interpreter metadata and installed compiled-recipe versions."""
    extra_dists = tuple(
        REQ_SPLIT_RE.split(item, maxsplit=1)[0].strip()
        for item in extra_recipes
        if item.strip()
    )
    query_dists = tuple(
        dict.fromkeys(
            (*(dist for _imp, dist in COMPILED_RECIPE_DISTRIBUTIONS), *extra_dists)
        )
    )
    dist_flags = tuple(
        token for dist in query_dists for token in ("--query-dist", dist)
    )
    proc = subprocess.run(
        (str(runtime_python.absolute()), str(probe_script_path()), "metadata", *dist_flags),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AndroidPackagingError(
            f"Failed querying runtime Python {runtime_python}:\n{proc.stderr.strip()}"
        )
    try:
        doc = BoundaryMap.from_json(proc.stdout.strip(), context="runtime metadata")
        versions_map = doc.submap_or_empty("dist_versions").to_str_dict()
        site_dirs = tuple(Path(p) for p in doc.optional_str_tuple("site_dirs"))
        return RuntimeEnvironmentFacts(
            python_version=doc.require_str("python_version", non_empty=True),
            cache_tag=doc.require_str("cache_tag", non_empty=True),
            ca_bundle=doc.optional_str("ca_bundle"),
            pyside6_version=doc.optional_str("pyside6_version"),
            pyside6_icon=doc.optional_str("pyside6_icon"),
            dist_versions=versions_map,
            site_dirs=site_dirs,
        )
    except BoundaryDecodeError as exc:
        raise AndroidPackagingError(str(exc)) from exc
