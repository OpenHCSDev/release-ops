"""Build and install CI candidate wheelhouses strictly across validated wheel boundaries."""

from __future__ import annotations

import shutil
import subprocess
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from importlib.metadata import version as installed_version
from pathlib import Path

from packaging.utils import InvalidWheelFilename, NormalizedName, parse_wheel_filename

from release_ops.audit.first_party_deps import collect_declared_first_party_requirements, first_party_main_override_lines
from release_ops.audit.wheel_deployment import validate_wheel_deployment
from release_ops.boundary import BoundaryDecodeError, decode_json_str_tuple
from release_ops.pypi import (
    ReleaseCandidate,
    discover_local_projects,
    validate_local_candidate_compatibility,
)
from release_ops.versioning import discover_project_identity


class CandidateDependencySource(str, Enum):
    """Dependency authority used to assemble a CI candidate wheelhouse."""

    PYPI = "pypi"
    SUBMODULES = "submodules"

    def uses_first_party_main_overrides(
        self,
        repo_root: Path,
        published_wheel_requirements: tuple[str, ...],
        uv_bin: str,
    ) -> bool:
        if not uv_bin or published_wheel_requirements:
            return False
        if self is CandidateDependencySource.SUBMODULES:
            return False
        return bool(collect_declared_first_party_requirements(repo_root / "pyproject.toml"))


def _build_wheel(project_root: Path, wheel_directory: Path) -> None:
    subprocess.run(
        (
            sys.executable,
            "-m",
            "build",
            "--wheel",
            "--outdir",
            str(wheel_directory),
            str(project_root),
        ),
        check=True,
    )


def _matching_wheels(
    wheel_directory: Path,
    canonical_package_name: NormalizedName,
) -> tuple[Path, ...]:
    matched: list[Path] = []
    for wheel in sorted(wheel_directory.glob("*.whl")):
        try:
            dist_name, _ver, _build, _tags = parse_wheel_filename(wheel.name)
        except InvalidWheelFilename:
            continue
        if dist_name == canonical_package_name:
            matched.append(wheel)
    return tuple(matched)


class RootWheelSource(ABC):
    """Nominal strategy for supplying and deployment-validating the root candidate wheel."""

    @abstractmethod
    def resolve_validated_wheel(self, wheel_directory: Path) -> Path:
        """Return a deployment-validated wheel path for the root project."""


@dataclass(frozen=True, slots=True)
class BuildRootWheel(RootWheelSource):
    """Build the root candidate wheel from ``repo_root`` into ``wheel_directory``."""

    repo_root: Path
    expected_package: NormalizedName

    def resolve_validated_wheel(self, wheel_directory: Path) -> Path:
        _build_wheel(self.repo_root, wheel_directory)
        wheels = _matching_wheels(wheel_directory, self.expected_package)
        if len(wheels) != 1:
            raise RuntimeError(
                f"Expected exactly one {self.expected_package} candidate wheel, found "
                f"{[wheel.name for wheel in wheels]}"
            )
        root_wheel = wheels[0]
        errors = validate_wheel_deployment(root_wheel)
        if errors:
            raise RuntimeError("\n".join(errors))
        return root_wheel


@dataclass(frozen=True, slots=True)
class PrebuiltRootWheel(RootWheelSource):
    """Use an existing prebuilt candidate wheel after verifying its identity and deployment."""

    wheel_path: Path
    expected_package: NormalizedName

    def resolve_validated_wheel(self, wheel_directory: Path) -> Path:
        del wheel_directory
        resolved = self.wheel_path.resolve()
        if not resolved.is_file():
            raise RuntimeError(f"Candidate wheel does not exist: {resolved}")
        try:
            dist_name, _ver, _build, _tags = parse_wheel_filename(resolved.name)
        except InvalidWheelFilename as exc:
            raise RuntimeError(f"Candidate is not a valid wheel: {resolved}") from exc
        if dist_name != self.expected_package:
            raise RuntimeError(
                f"Candidate wheel {resolved.name} does not match {self.expected_package}"
            )
        errors = validate_wheel_deployment(resolved)
        if errors:
            raise RuntimeError("\n".join(errors))
        return resolved


@dataclass(frozen=True, slots=True)
class SourceCandidateWheelhouse:
    """Metadata-discovered first-party wheels for one source candidate."""

    local_projects: tuple[ReleaseCandidate, ...]
    root_wheel: Path

    def dependency_requirements(
        self,
        wheel_directory: Path,
        extras: tuple[str, ...] = (),
    ) -> tuple[str, ...]:
        extras_suffix = f"[{','.join(extras)}]" if extras else ""
        wheels = tuple(
            (wheel, parse_wheel_filename(wheel.name))
            for wheel in sorted(wheel_directory.glob("*.whl"))
        )
        requirements: list[str] = []
        for project in self.local_projects:
            matches = tuple(
                wheel
                for wheel, (name, version, _build, _tags) in wheels
                if name == project.canonical_name and version == project.version
            )
            if len(matches) != 1:
                raise RuntimeError(
                    f"Expected exactly one built wheel for {project.name}=={project.version}, "
                    f"found {[wheel.name for wheel in matches]}"
                )
            requirements.append(f"{matches[0].resolve()}{extras_suffix}")
        return tuple(requirements)


def build_source_candidate_wheelhouse(
    repo_root: Path,
    *,
    wheel_directory: Path,
    wheel_source: RootWheelSource,
) -> SourceCandidateWheelhouse:
    """Build the compatible local dependency graph and validated root wheel."""
    wheel_directory.mkdir(parents=True, exist_ok=True)
    local_projects = discover_local_projects(repo_root)
    errors = validate_local_candidate_compatibility(repo_root, require_external=True)
    if errors:
        raise RuntimeError("\n".join(errors))
    for project in local_projects:
        _build_wheel(project.path.parent, wheel_directory)
    return SourceCandidateWheelhouse(
        local_projects=local_projects,
        root_wheel=wheel_source.resolve_validated_wheel(wheel_directory),
    )


def build_and_install_candidate(
    repo_root: Path,
    *,
    extras: tuple[str, ...],
    dependency_source: CandidateDependencySource,
    wheel_directory: Path,
    additional_requirements: tuple[str, ...],
    local_project_extras: tuple[str, ...],
    published_wheel_requirements: tuple[str, ...],
    wheel_source: RootWheelSource,
) -> None:
    """Install the root wheel against either public or locally built first-party wheels."""
    wheel_directory.mkdir(parents=True, exist_ok=True)
    local_projects: tuple[ReleaseCandidate, ...] = ()
    if dependency_source is CandidateDependencySource.SUBMODULES:
        wheelhouse = build_source_candidate_wheelhouse(
            repo_root,
            wheel_directory=wheel_directory,
            wheel_source=wheel_source,
        )
        local_projects = wheelhouse.local_projects
        root_wheel = wheelhouse.root_wheel
        dependency_requirements = wheelhouse.dependency_requirements(
            wheel_directory,
            local_project_extras,
        )
    elif not published_wheel_requirements and discover_local_projects(repo_root):
        raise RuntimeError(
            "PyPI candidate installation requires the readiness job's "
            "metadata-derived wheel requirements."
        )
    else:
        dependency_requirements = published_wheel_requirements
        root_wheel = wheel_source.resolve_validated_wheel(wheel_directory)

    extras_suffix = f"[{','.join(extras)}]" if extras else ""
    uv_bin = shutil.which("uv") or ""
    if dependency_source.uses_first_party_main_overrides(
        repo_root,
        published_wheel_requirements,
        uv_bin,
    ):
        overrides_path = wheel_directory / "first-party-main-overrides.txt"
        override_lines = first_party_main_override_lines(
            repo_root / "pyproject.toml",
            excluded_packages=tuple(project.canonical_name for project in local_projects),
        )
        overrides_path.write_text("\n".join(override_lines) + "\n", encoding="utf-8")
        subprocess.run(
            (
                uv_bin,
                "pip",
                "install",
                "--python",
                sys.executable,
                "--find-links",
                str(wheel_directory),
                "--override",
                str(overrides_path),
                *dependency_requirements,
                f"{root_wheel}{extras_suffix}",
                *additional_requirements,
            ),
            check=True,
            cwd=wheel_directory,
        )
        subprocess.run(
            (
                uv_bin,
                "pip",
                "install",
                "--python",
                sys.executable,
                "--no-deps",
                "--force-reinstall",
                str(root_wheel),
            ),
            check=True,
            cwd=wheel_directory,
        )
    else:
        subprocess.run(
            (
                sys.executable,
                "-m",
                "pip",
                "install",
                "--find-links",
                str(wheel_directory),
                *dependency_requirements,
                f"{root_wheel}{extras_suffix}",
                *additional_requirements,
            ),
            check=True,
            cwd=wheel_directory,
        )
        subprocess.run(
            (
                sys.executable,
                "-m",
                "pip",
                "install",
                "--no-deps",
                "--force-reinstall",
                str(root_wheel),
            ),
            check=True,
            cwd=wheel_directory,
        )

    if dependency_source is CandidateDependencySource.SUBMODULES:
        mismatches = tuple(
            f"{project.name}: installed {installed_version(project.name)}, "
            f"candidate {project.version}"
            for project in local_projects
            if installed_version(project.name) != str(project.version)
        )
        if mismatches:
            raise RuntimeError(
                "CI resolved packages other than the built submodule candidates:\n"
                + "\n".join(mismatches)
            )


def decode_published_wheel_requirements(raw_json: str) -> tuple[str, ...]:
    try:
        return decode_json_str_tuple(
            raw_json,
            non_empty_items=True,
            context="published wheel requirements",
        )
    except BoundaryDecodeError as exc:
        raise ValueError(
            "Published wheel requirements must be a JSON array of non-empty strings."
        ) from exc


def select_root_wheel_source(
    repo_root: Path,
    candidate_wheel: Path | None = None,
) -> RootWheelSource:
    identity = discover_project_identity(repo_root)
    if candidate_wheel is None:
        return BuildRootWheel(repo_root=identity.repository_root, expected_package=identity.canonical_name)
    return PrebuiltRootWheel(wheel_path=candidate_wheel, expected_package=identity.canonical_name)
