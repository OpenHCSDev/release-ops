"""Nominal package identity and version-authority declarations."""

from __future__ import annotations

import ast
import re
import subprocess
import tomllib
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from packaging.utils import NormalizedName, canonicalize_name
from packaging.version import Version

VERSION_ASSIGNMENT_RE = re.compile(
    r"""(?m)^(__version__\s*(?::\s*str\s*)?=\s*["'])([^"']+)(["'])"""
)
STATIC_PEP621_VERSION_RE = re.compile(
    r"""(?m)^(version\s*=\s*["'])([^"']+)(["'])"""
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
        payload = tomllib.loads(self.pyproject_path.read_text(encoding="utf-8"))
        project = payload.get("project")
        if not isinstance(project, dict) or not isinstance(project.get("version"), str):
            raise VersionAuthorityError(
                f"{self.pyproject_path} does not declare a static [project].version string."
            )
        return Version(project["version"])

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
        tree = ast.parse(self.module_path.read_text(encoding="utf-8"), filename=str(self.module_path))
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "__version__"
                for target in node.targets
            ):
                literal = ast.literal_eval(node.value)
                if isinstance(literal, str):
                    return Version(literal)
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == "__version__"
                and node.value is not None
            ):
                literal = ast.literal_eval(node.value)
                if isinstance(literal, str):
                    return Version(literal)
        raise VersionAuthorityError(
            f"Expected literal __version__ assignment in {self.module_path}."
        )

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


def _resolve_dynamic_version_module(repo_root: Path, package_name: str, payload: dict[str, object]) -> Path:
    tool = payload.get("tool")
    if isinstance(tool, dict):
        hatch = tool.get("hatch")
        if isinstance(hatch, dict):
            hatch_version = hatch.get("version")
            if isinstance(hatch_version, dict) and isinstance(hatch_version.get("path"), str):
                return repo_root / hatch_version["path"]
        setuptools_cfg = tool.get("setuptools")
        if isinstance(setuptools_cfg, dict):
            dynamic_cfg = setuptools_cfg.get("dynamic")
            if isinstance(dynamic_cfg, dict):
                ver_cfg = dynamic_cfg.get("version")
                if isinstance(ver_cfg, dict) and isinstance(ver_cfg.get("attr"), str):
                    attr_spec: str = ver_cfg["attr"]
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
    payload = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    authority: VersionAuthority
    match payload:
        case {"project": {"name": str() as package_name, "version": str()}}:
            authority = Pep621StaticVersion(pyproject_path)
        case {"project": {"name": str() as package_name, "dynamic": list() as dynamic}} if "version" in dynamic:
            authority = ModuleDunderVersion(
                _resolve_dynamic_version_module(resolved_root, package_name, payload)
            )
        case {"project": {"name": str()}}:
            raise VersionAuthorityError(
                f"{pyproject_path} declares neither static version nor dynamic=['version']."
            )
        case _:
            raise VersionAuthorityError(f"{pyproject_path} must declare [project].name")
    # Validate readability immediately.
    _ = authority.read_version()
    return ProjectIdentity(
        repository_root=resolved_root,
        package_name=package_name,
        canonical_name=canonicalize_name(package_name),
        authority=authority,
    )


def bump_project_version(
    repo_root: Path,
    requested_version: str | None = None,
    *,
    commit: bool = False,
) -> tuple[Version, Path]:
    """Advance the project version (default: patch increment) in its single authority."""
    identity = discover_project_identity(repo_root)
    current = identity.version
    if requested_version is None:
        target = Version(f"{current.major}.{current.minor}.{current.micro + 1}")
    else:
        target = Version(requested_version.removeprefix("v"))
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
