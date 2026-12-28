"""Nominal package identity, version-authority declarations, and CI candidate staging."""

from __future__ import annotations

import re
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from packaging.utils import NormalizedName, canonicalize_name
from packaging.version import Version

from release_ops.boundary import (
    BoundaryDecodeError,
    BoundaryMap,
    extract_module_dunder_version,
)

VERSION_ASSIGNMENT_RE = re.compile(
    r"""(?m)^(__version__\s*(?::\s*str\s*)?=\s*["'])([^"']+)(["'])"""
)
STATIC_PEP621_VERSION_RE = re.compile(
    r"""(?m)^(\s*version\s*=\s*["'])([^"']+)(["'])"""
)


class VersionAuthorityError(ValueError):
    """Raised when a project's version declaration is missing or ambiguous."""


class VersionAuthority(ABC):
    """Single authoritative source of a package's PEP 440 version."""

    @property
    @abstractmethod
    def owning_path(self) -> Path:
        """Return the file owning the version literal."""

    @abstractmethod
    def read_version(self) -> Version:
        """Read and validate the declared PEP 440 version."""

    @abstractmethod
    def write_version(self, new_version: Version) -> None:
        """Update the declared version in place without touching unrelated fields."""


@dataclass(frozen=True, slots=True)
class Pep621StaticVersion(VersionAuthority):
    """Static ``[project] version = "..."`` declaration in ``pyproject.toml``."""

    pyproject_path: Path

    @property
    def owning_path(self) -> Path:
        return self.pyproject_path

    def read_version(self) -> Version:
        try:
            doc = BoundaryMap.from_toml(self.pyproject_path)
            project = doc.require_map("project")
            raw_version = project.require_str("version", non_empty=True)
        except BoundaryDecodeError as exc:
            raise VersionAuthorityError(
                f"{self.pyproject_path} does not declare a static [project].version string."
            ) from exc
        return Version(raw_version)

    def write_version(self, new_version: Version) -> None:
        text = self.pyproject_path.read_text(encoding="utf-8")
        project_header = re.search(r"(?m)^\[project\]\s*$", text)
        if project_header is None:
            raise VersionAuthorityError(f"Missing [project] table in {self.pyproject_path}.")
        next_table = re.search(r"(?m)^\[", text[project_header.end() :])
        section_end = (
            project_header.end() + next_table.start()
            if next_table is not None
            else len(text)
        )
        section = text[project_header.end() : section_end]
        updated_section, count = STATIC_PEP621_VERSION_RE.subn(
            rf"\g<1>{new_version}\g<3>",
            section,
            count=1,
        )
        if count != 1:
            raise VersionAuthorityError(
                f"Could not locate single static version assignment in [project] of {self.pyproject_path}."
            )
        self.pyproject_path.write_text(
            text[: project_header.end()] + updated_section + text[section_end:],
            encoding="utf-8",
        )


@dataclass(frozen=True, slots=True)
class ModuleDunderVersion(VersionAuthority):
    """Dynamic ``__version__ = "..."`` declaration inside a Python module."""

    module_path: Path

    @property
    def owning_path(self) -> Path:
        return self.module_path

    def read_version(self) -> Version:
        if not self.module_path.is_file():
            raise VersionAuthorityError(f"Version module does not exist: {self.module_path}")
        try:
            literal = extract_module_dunder_version(
                self.module_path.read_text(encoding="utf-8"),
                self.module_path,
            )
        except BoundaryDecodeError as exc:
            raise VersionAuthorityError(str(exc)) from exc
        return Version(literal)

    def write_version(self, new_version: Version) -> None:
        text = self.module_path.read_text(encoding="utf-8")
        updated, count = VERSION_ASSIGNMENT_RE.subn(
            rf"\g<1>{new_version}\g<3>",
            text,
            count=1,
        )
        if count != 1:
            raise VersionAuthorityError(
                f"Could not update single __version__ literal in {self.module_path}."
            )
        self.module_path.write_text(updated, encoding="utf-8")


@dataclass(frozen=True, slots=True)
class ProjectIdentity:
    """Resolved package identity and version authority for a repository."""

    repository_root: Path
    package_name: str
    canonical_name: NormalizedName
    authority: VersionAuthority

    @property
    def version(self) -> Version:
        return self.authority.read_version()

    @property
    def import_package_name(self) -> str:
        return self.canonical_name.replace("-", "_")


class VersionShowField(Enum):
    """Named projections of ``ProjectIdentity`` for CLI queries."""

    ALL = "all"
    NAME = "name"
    VERSION = "version"

    def format_identity(self, identity: ProjectIdentity) -> str:
        projections = {
            VersionShowField.ALL: f"{identity.package_name} {identity.version}",
            VersionShowField.NAME: identity.package_name,
            VersionShowField.VERSION: str(identity.version),
        }
        return projections[self]


def _hatch_version_path(repo_root: Path, tool_section: BoundaryMap) -> Path | None:
    hatch = tool_section.optional_map("hatch")
    if hatch is None:
        return None
    hatch_ver = hatch.optional_map("version")
    if hatch_ver is None:
        return None
    rel_path = hatch_ver.optional_str("path")
    return (repo_root / rel_path) if rel_path else None


def _setuptools_version_path(repo_root: Path, tool_section: BoundaryMap) -> Path | None:
    setuptools_cfg = tool_section.optional_map("setuptools")
    if setuptools_cfg is None:
        return None
    dynamic_cfg = setuptools_cfg.optional_map("dynamic")
    if dynamic_cfg is None:
        return None
    ver_cfg = dynamic_cfg.optional_map("version")
    if ver_cfg is None:
        return None
    attr_spec = ver_cfg.optional_str("attr")
    if not attr_spec:
        return None
    mod_name = attr_spec.rsplit(".", 1)[0]
    rel_mod = Path(*mod_name.split("."))
    for candidate in (
        repo_root / "src" / rel_mod / "__init__.py",
        repo_root / "src" / rel_mod.with_suffix(".py"),
        repo_root / rel_mod / "__init__.py",
        repo_root / rel_mod.with_suffix(".py"),
    ):
        if candidate.is_file():
            return candidate
    return None


def _resolve_dynamic_version_module(
    repo_root: Path,
    package_name: str,
    doc: BoundaryMap,
) -> Path:
    tool_section = doc.optional_map("tool")
    if tool_section is not None:
        hatch_target = _hatch_version_path(repo_root, tool_section)
        if hatch_target is not None:
            return hatch_target
        setuptools_target = _setuptools_version_path(repo_root, tool_section)
        if setuptools_target is not None:
            return setuptools_target

    module_slug = canonicalize_name(package_name).replace("-", "_")
    for candidate in (
        repo_root / "src" / module_slug / "__init__.py",
        repo_root / module_slug / "__init__.py",
    ):
        if candidate.is_file():
            return candidate
    raise VersionAuthorityError(
        f"Could not resolve dynamic __version__ module for {package_name!r} in {repo_root}."
    )


def discover_project_identity(repo_root: Path) -> ProjectIdentity:
    """Inspect ``pyproject.toml`` and construct the nominal version authority."""
    resolved_root = repo_root.resolve()
    pyproject_path = resolved_root / "pyproject.toml"
    if not pyproject_path.is_file():
        raise VersionAuthorityError(f"Missing pyproject.toml in {resolved_root}")
    try:
        doc = BoundaryMap.from_toml(pyproject_path)
        project = doc.require_map("project")
        package_name = project.require_str("name", non_empty=True)
    except BoundaryDecodeError as exc:
        raise VersionAuthorityError(f"{pyproject_path} must declare [project].name") from exc

    authority: VersionAuthority
    if project.has("version"):
        authority = Pep621StaticVersion(pyproject_path)
    elif "version" in project.optional_str_tuple("dynamic"):
        authority = ModuleDunderVersion(
            _resolve_dynamic_version_module(resolved_root, package_name, doc)
        )
    else:
        raise VersionAuthorityError(
            f"{pyproject_path} declares neither static version nor dynamic=['version']."
        )

    _ = authority.read_version()
    return ProjectIdentity(
        repository_root=resolved_root,
        package_name=package_name,
        canonical_name=canonicalize_name(package_name),
        authority=authority,
    )


def stage_ci_candidate_version(repo_root: Path, run_id: str) -> Version:
    """Rewrite a project's version authority with an ephemeral ``.dev<run_id>`` suffix."""
    if not run_id.isdigit():
        raise VersionAuthorityError("CI run identifiers must contain only decimal digits.")
    identity = discover_project_identity(repo_root)
    candidate = Version(f"{identity.version}.dev{run_id}")
    identity.authority.write_version(candidate)
    return identity.version


def bump_project_version(
    repo_root: Path,
    requested_version: str | None = None,
    *,
    commit: bool = False,
) -> tuple[Version, Path]:
    """Advance the project version (default: patch increment) in its single authority."""
    identity = discover_project_identity(repo_root)
    current = identity.version
    target = (
        Version(f"{current.major}.{current.minor}.{current.micro + 1}")
        if requested_version is None
        else Version(requested_version.removeprefix("v"))
    )
    if target <= current:
        raise VersionAuthorityError(
            f"Target version {target} must be strictly newer than current version {current}."
        )
    if commit:
        dirty = subprocess.run(
            ("git", "-C", str(identity.repository_root), "status", "--porcelain", "--untracked-files=no"),
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        if dirty:
            raise VersionAuthorityError(
                "Refusing to commit a version bump with existing uncommitted tracked changes."
            )
    identity.authority.write_version(target)
    if commit:
        rel_path = identity.authority.owning_path.resolve().relative_to(identity.repository_root)
        subprocess.run(
            ("git", "-C", str(identity.repository_root), "add", str(rel_path)),
            check=True,
        )
        subprocess.run(
            ("git", "-C", str(identity.repository_root), "commit", "-m", f"chore(release): bump version to {target}"),
            check=True,
        )
    return target, identity.authority.owning_path
