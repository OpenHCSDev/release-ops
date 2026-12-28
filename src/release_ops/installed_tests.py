"""Execute pytest while proving that the target package resolves from its installed wheel."""

from __future__ import annotations

import importlib.util
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from release_ops.versioning import discover_project_identity


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root)
    except ValueError:
        return False
    return True


def _installed_interpreter_roots() -> tuple[Path, ...]:
    return tuple(
        dict.fromkeys((Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve()))
    )


def _is_checkout_source_path(
    entry_path: Path,
    repo_root: Path,
    installed_roots: tuple[Path, ...],
) -> bool:
    if any(_is_within(entry_path, root) for root in installed_roots):
        return False
    return _is_within(entry_path, repo_root)


def _remove_checkout_import_paths(repo_root: Path) -> None:
    installed_roots = _installed_interpreter_roots()
    sys.path[:] = [
        entry
        for entry in sys.path
        if entry and not _is_checkout_source_path(Path(entry), repo_root, installed_roots)
    ]

    pythonpath_key = "PYTHONPATH"
    had_pythonpath = pythonpath_key in os.environ
    raw_pythonpath = os.environ[pythonpath_key] if had_pythonpath else ""
    safe_entries = [
        entry
        for entry in raw_pythonpath.split(os.pathsep)
        if entry and not _is_checkout_source_path(Path(entry), repo_root, installed_roots)
    ]
    if safe_entries:
        os.environ[pythonpath_key] = os.pathsep.join(safe_entries)
    elif had_pythonpath:
        del os.environ[pythonpath_key]


def _resolved_package_path(package_name: str) -> Path:
    spec = importlib.util.find_spec(package_name)
    origin = "" if spec is None else (spec.origin or "")
    if not origin:
        raise RuntimeError(f"Installed package {package_name!r} is not importable")
    return Path(origin).resolve()


def run_installed_pytest(
    repo_root: Path,
    *,
    coverage: bool = False,
    package_name: str = "",
    pytest_arguments: Sequence[str] = (),
) -> int:
    """Run pytest with importlib mode while enforcing wheel-installed package resolution."""
    resolved_repo = repo_root.resolve()
    import_name = (
        package_name
        if package_name
        else discover_project_identity(resolved_repo).import_package_name
    )

    _remove_checkout_import_paths(resolved_repo)
    sys.path.append(str(resolved_repo))
    package_path = _resolved_package_path(import_name)
    installed_roots = _installed_interpreter_roots()
    if _is_checkout_source_path(package_path, resolved_repo, installed_roots):
        raise RuntimeError(
            f"CI imported {import_name} from the source checkout instead of its wheel: "
            f"{package_path}"
        )

    import pytest

    safe_path_key = "PYTHONSAFEPATH"
    os.environ[safe_path_key] = "1"
    env_key = f"{import_name.upper()}_REPOSITORY_ROOT"
    if env_key not in os.environ:
        os.environ[env_key] = str(resolved_repo)

    forwarded = list(pytest_arguments)
    if forwarded[:1] == ["--"]:
        forwarded = forwarded[1:]
    if coverage:
        forwarded = [f"--cov={package_path.parent}", *forwarded]
    return int(pytest.main(["--import-mode=importlib", *forwarded]))
