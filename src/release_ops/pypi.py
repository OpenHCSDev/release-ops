"""PyPI propagation probes, SHA-256 release materialization, and first-party dependency floors/pins."""

from __future__ import annotations

import argparse
import hashlib
import math
import re
import subprocess
import time
import tomllib
from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from types import MappingProxyType
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlparse
from urllib.request import urlopen

from packaging.requirements import Requirement
from packaging.tags import sys_tags
from packaging.utils import (
    InvalidWheelFilename,
    NormalizedName,
    canonicalize_name,
    parse_wheel_filename,
)
from packaging.version import Version

from release_ops.boundary import BoundaryDecodeError, BoundaryMap
from release_ops.versioning import discover_project_identity

PYPI_JSON_BASE_URL = "https://pypi.org/pypi"
PYPI_SIMPLE_BASE_URL = "https://pypi.org/simple"


class PyPIReleaseMetadataError(ValueError):
    """Raised when exact-version PyPI metadata violates its contract."""


class _SimpleIndexParser(HTMLParser):
    """Collect distribution filenames exposed by a PEP 503 project page."""

    def __init__(self) -> None:
        super().__init__()
        self.filenames: set[str] = set()

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        if tag.casefold() != "a":
            return
        for attr_name, attr_value in attrs:
            if attr_name == "href" and attr_value:
                path = urlparse(attr_value).path
                filename = unquote(path.rsplit("/", maxsplit=1)[-1])
                if filename:
                    self.filenames.add(filename)


@dataclass(frozen=True, slots=True)
class PyPIReleaseProbe(ABC):
    """Nominal outcome of probing one exact package version through PyPI."""

    detail: str

    @abstractmethod
    def require_wheel_url(self, context: str = "") -> str:
        """Return the hash-pinned wheel URL or fail closed."""

    @abstractmethod
    def write_wheel_url(self, output_path: Path) -> None:
        """Persist the verified hash-pinned wheel URL to ``output_path``."""

    @abstractmethod
    def failure_diagnostics(self, label: str) -> tuple[str, ...]:
        """Return formatted failure diagnostics when unavailable, or ``()`` when ready."""

    @abstractmethod
    def verify_installer_index(
        self,
        project: str,
        version: str,
        fetcher: Callable[[str, float], bytes],
    ) -> PyPIReleaseProbe:
        """Confirm that PyPI's PEP 503 simple installer index also exposes this wheel."""

    @abstractmethod
    def finish_wait_cli(
        self,
        *,
        project: str,
        version: str,
        wheel_url_output: str = "",
        release_directory: str = "",
    ) -> int:
        """Finalize the ``wait-pypi`` command and return its process exit code."""


@dataclass(frozen=True, slots=True)
class AvailablePyPIWheel(PyPIReleaseProbe):
    """Verified PyPI release serving a platform-compatible wheel."""

    _wheel_url: str

    def require_wheel_url(self, context: str = "") -> str:
        del context
        return self._wheel_url

    def write_wheel_url(self, output_path: Path) -> None:
        output_path.write_text(f"{self._wheel_url}\n", encoding="utf-8")

    def failure_diagnostics(self, label: str) -> tuple[str, ...]:
        del label
        return ()

    def verify_installer_index(
        self,
        project: str,
        version: str,
        fetcher: Callable[[str, float], bytes],
    ) -> PyPIReleaseProbe:
        wheel_filename = unquote(urlparse(self._wheel_url).path.rsplit("/", 1)[-1])
        simple_url = simple_project_url(project)
        try:
            parser = _SimpleIndexParser()
            parser.feed(fetcher(simple_url, 30.0).decode("utf-8"))
        except HTTPError as exc:
            return UnavailablePyPIRelease(f"PyPI installer index returned HTTP {exc.code}")
        except (OSError, UnicodeError, ValueError) as exc:
            return UnavailablePyPIRelease(
                f"PyPI installer-index probe failed: {type(exc).__name__}: {exc}"
            )
        if wheel_filename not in parser.filenames:
            return UnavailablePyPIRelease(
                "exact release metadata is visible but the installer index has not propagated it yet"
            )
        return AvailablePyPIWheel(
            f"PyPI metadata and installer index serve {project}=={version} with an installable wheel",
            self._wheel_url,
        )

    def finish_wait_cli(
        self,
        *,
        project: str,
        version: str,
        wheel_url_output: str = "",
        release_directory: str = "",
    ) -> int:
        if wheel_url_output:
            self.write_wheel_url(Path(wheel_url_output))
        if release_directory:
            for path in materialize_release_files(project, version, Path(release_directory)):
                print(path)
        return 0


@dataclass(frozen=True, slots=True)
class UnavailablePyPIRelease(PyPIReleaseProbe):
    """PyPI release not yet propagated or lacking a compatible wheel."""

    def require_wheel_url(self, context: str = "") -> str:
        prefix = f"{context}: " if context else ""
        raise RuntimeError(f"{prefix}{self.detail}")

    def write_wheel_url(self, output_path: Path) -> None:
        del output_path
        raise RuntimeError(self.detail)

    def failure_diagnostics(self, label: str) -> tuple[str, ...]:
        return (f"{label}: {self.detail}",)

    def verify_installer_index(
        self,
        project: str,
        version: str,
        fetcher: Callable[[str, float], bytes],
    ) -> PyPIReleaseProbe:
        del project, version, fetcher
        return self

    def finish_wait_cli(
        self,
        *,
        project: str,
        version: str,
        wheel_url_output: str = "",
        release_directory: str = "",
    ) -> int:
        del project, version, wheel_url_output, release_directory
        return 1


@dataclass(frozen=True, slots=True)
class PyPIReleaseFile:
    """One immutable file declared by exact-version PyPI metadata."""

    filename: str
    url: str
    sha256: str

    @property
    def hash_pinned_url(self) -> str:
        return f"{self.url}#sha256={self.sha256}"


def positive_number(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("value must be finite and greater than zero")
    return parsed


def _require_plain_https_url(file_url: str, filename: str) -> None:
    parsed_url = urlparse(file_url)
    if parsed_url.scheme != "https" or parsed_url.hostname is None:
        raise PyPIReleaseMetadataError(
            f"exact release file {filename!r} does not use an HTTPS host URL"
        )
    has_credentials = parsed_url.username is not None or parsed_url.password is not None
    if has_credentials or bool(parsed_url.fragment):
        raise PyPIReleaseMetadataError(
            f"exact release file {filename!r} must not embed credentials or fragments"
        )


def _decode_release_file(entry: BoundaryMap) -> PyPIReleaseFile | None:
    file_url = entry.optional_str("url")
    filename = entry.optional_str("filename")
    if not file_url or not filename:
        return None
    if Path(filename).name != filename or filename in {".", ".."}:
        raise PyPIReleaseMetadataError(
            f"exact release has an unsafe filename: {filename!r}"
        )
    digests = entry.optional_map("digests")
    sha256 = digests.optional_str("sha256") if digests is not None else ""
    if re.fullmatch(r"[0-9a-f]{64}", sha256) is None:
        raise PyPIReleaseMetadataError(
            f"exact release file {filename!r} has no valid SHA-256 digest"
        )
    _require_plain_https_url(file_url, filename)
    return PyPIReleaseFile(filename=filename, url=file_url, sha256=sha256)


def _release_files_from_json(raw_json: str, version: str) -> tuple[PyPIReleaseFile, ...]:
    try:
        doc = BoundaryMap.from_json(raw_json, context="PyPI release JSON")
    except BoundaryDecodeError as exc:
        raise PyPIReleaseMetadataError(str(exc)) from exc

    info = doc.optional_map("info")
    published_version = info.optional_str("version") if info is not None else ""
    if not published_version:
        raise PyPIReleaseMetadataError(
            f"PyPI returned missing version instead of {version!r}"
        )
    if published_version != version:
        raise PyPIReleaseMetadataError(
            f"PyPI returned version {published_version!r} instead of {version!r}"
        )

    validated = [
        decoded
        for url_entry in doc.optional_map_tuple("urls")
        if (decoded := _decode_release_file(url_entry)) is not None
    ]
    if not validated:
        raise PyPIReleaseMetadataError("exact release has no downloadable files yet")
    if len({release_file.filename for release_file in validated}) != len(validated):
        raise PyPIReleaseMetadataError(
            "exact release metadata contains duplicate filenames"
        )
    return tuple(validated)


def release_json_url(project: str, version: str) -> str:
    return f"{PYPI_JSON_BASE_URL}/{quote(project, safe='')}/{quote(version, safe='')}/json"


def simple_project_url(project: str) -> str:
    normalized_project = re.sub(r"[-_.]+", "-", project).casefold()
    return f"{PYPI_SIMPLE_BASE_URL}/{quote(normalized_project, safe='')}/"


def _select_compatible_wheel(
    published_wheels: Sequence[PyPIReleaseFile],
) -> PyPIReleaseFile | None:
    tag_priority = {tag: index for index, tag in enumerate(sys_tags())}
    best_match: tuple[int, str, PyPIReleaseFile] | None = None
    for release_file in published_wheels:
        try:
            _, _, _, wheel_tags = parse_wheel_filename(release_file.filename)
        except InvalidWheelFilename:
            continue
        priorities = [
            tag_priority[tag] for tag in wheel_tags if tag in tag_priority
        ]
        if not priorities:
            continue
        candidate = (min(priorities), release_file.filename, release_file)
        if best_match is None or candidate < best_match:
            best_match = candidate
    return best_match[2] if best_match is not None else None


def _read_url_bytes(url: str, timeout: float = 30.0) -> bytes:
    with urlopen(url, timeout=timeout) as response:
        data: bytes = response.read()
        return data


def probe_release_wheel(
    project: str,
    version: str,
    *,
    fetcher: Callable[[str, float], bytes] = _read_url_bytes,
) -> PyPIReleaseProbe:
    url = release_json_url(project, version)
    try:
        raw_json = fetcher(url, 30.0).decode("utf-8")
    except HTTPError as exc:
        if exc.code == 404:
            return UnavailablePyPIRelease("exact release is not visible yet")
        return UnavailablePyPIRelease(f"PyPI returned HTTP {exc.code}")
    except (OSError, ValueError) as exc:
        return UnavailablePyPIRelease(
            f"PyPI probe failed: {type(exc).__name__}: {exc}"
        )

    try:
        release_files = _release_files_from_json(raw_json, version)
    except PyPIReleaseMetadataError as exc:
        return UnavailablePyPIRelease(str(exc))
    published_wheels = tuple(
        release_file
        for release_file in release_files
        if release_file.filename.endswith(".whl")
    )
    if not published_wheels:
        return UnavailablePyPIRelease(
            "exact release is visible but has no published wheel"
        )
    selected_wheel = _select_compatible_wheel(published_wheels)
    if selected_wheel is None:
        return UnavailablePyPIRelease(
            "exact release is visible but has no wheel compatible with this platform"
        )
    return AvailablePyPIWheel(
        f"PyPI metadata serves {project}=={version} with a verified wheel",
        selected_wheel.hash_pinned_url,
    )


def materialize_release_files(
    project: str,
    version: str,
    destination: Path,
    *,
    fetcher: Callable[[str, float], bytes] = _read_url_bytes,
) -> tuple[Path, ...]:
    metadata_url = release_json_url(project, version)
    try:
        raw_json = fetcher(metadata_url, 30.0).decode("utf-8")
        release_files = _release_files_from_json(raw_json, version)
        verified_payloads: list[tuple[PyPIReleaseFile, bytes]] = []
        for release_file in release_files:
            raw = fetcher(release_file.url, 60.0)
            observed_sha256 = hashlib.sha256(raw).hexdigest()
            if observed_sha256 != release_file.sha256:
                raise RuntimeError(
                    f"Downloaded {release_file.filename!r} has SHA-256 "
                    f"{observed_sha256}, expected {release_file.sha256}."
                )
            verified_payloads.append((release_file, raw))
    except HTTPError as exc:
        raise RuntimeError(f"PyPI returned HTTP {exc.code}") from exc
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            f"Could not materialize {project}=={version}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc

    destination.mkdir(parents=True, exist_ok=True)
    materialized: list[Path] = []
    for release_file, raw in verified_payloads:
        output_path = destination / release_file.filename
        output_path.write_bytes(raw)
        materialized.append(output_path)
    return tuple(materialized)


def probe_release(
    project: str,
    version: str,
    *,
    fetcher: Callable[[str, float], bytes] = _read_url_bytes,
) -> PyPIReleaseProbe:
    return probe_release_wheel(project, version, fetcher=fetcher).verify_installer_index(
        project,
        version,
        fetcher,
    )


def wait_for_release(
    project: str,
    version: str,
    *,
    timeout_seconds: float,
    poll_interval_seconds: float,
    probe: Callable[[str, str], PyPIReleaseProbe] = probe_release,
    monotonic: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
) -> PyPIReleaseProbe:
    deadline = monotonic() + timeout_seconds
    while True:
        result = probe(project, version)
        if not result.failure_diagnostics(project):
            return result
        remaining = deadline - monotonic()
        if remaining <= 0:
            return UnavailablePyPIRelease(
                f"timed out waiting for {project}=={version}; last probe: {result.detail}"
            )
        sleeper(min(poll_interval_seconds, remaining))


@dataclass(frozen=True)
class ProjectMetadata:
    name: str
    version: Version | None
    dependencies: tuple[Requirement, ...]
    path: Path

    @property
    def canonical_name(self) -> NormalizedName:
        return canonicalize_name(self.name)

    @classmethod
    def from_pyproject(cls, pyproject_path: Path) -> ProjectMetadata:
        doc = BoundaryMap.from_toml(pyproject_path)
        project_section = doc.require_map("project")
        name = project_section.require_str("name", non_empty=True)
        raw_deps = project_section.optional_str_tuple("dependencies")
        raw_ver = project_section.optional_str("version")
        return cls(
            name=name,
            version=Version(raw_ver) if raw_ver else None,
            dependencies=tuple(Requirement(dep) for dep in raw_deps),
            path=pyproject_path,
        )


@dataclass(frozen=True)
class ReleaseCandidate(ProjectMetadata):
    version: Version


def _predecessor_probes(version: Version) -> tuple[Version, ...]:
    probes: list[Version] = [Version("0.0.0.dev0")]
    if version.is_devrelease:
        dev_num = version.dev or 0
        if dev_num > 0:
            probes.append(Version(f"{version.base_version}.dev{dev_num - 1}"))
    else:
        probes.append(Version(f"{version}.dev0"))
        if not version.is_prerelease:
            probes.append(Version(f"{version.base_version}rc999999999"))
    return tuple(probe for probe in probes if probe < version)


@dataclass(frozen=True)
class CandidateRequirementCompatibility:
    """PEP 440 lattice compatibility between a declared requirement and a local candidate."""

    requirement: Requirement
    candidate: ReleaseCandidate

    @property
    def rejects_candidate(self) -> bool:
        return not self.accepts_candidate

    @property
    def accepts_candidate(self) -> bool:
        specifiers = self.requirement.specifier
        return not specifiers or specifiers.contains(
            self.candidate.version,
            prereleases=True,
        )

    @property
    def requires_candidate_floor(self) -> bool:
        specifiers = self.requirement.specifier
        if not specifiers or not specifiers.contains(self.candidate.version, prereleases=True):
            return False
        return all(
            not specifiers.contains(probe, prereleases=True)
            for probe in _predecessor_probes(self.candidate.version)
        )

    @property
    def breaking_release_boundary(self) -> Version:
        version = self.candidate.version
        if version.major == 0:
            return Version(f"0.{version.minor + 1}.0")
        return Version(f"{version.major + 1}.0.0")

    @property
    def excludes_next_breaking_series(self) -> bool:
        specifiers = self.requirement.specifier
        if not specifiers:
            return False
        boundary = self.breaking_release_boundary
        return not specifiers.contains(boundary, prereleases=True) and not specifiers.contains(
            Version("999999.0.0"),
            prereleases=True,
        )


@dataclass(frozen=True)
class CandidatePublication:
    project: ReleaseCandidate
    probe: PyPIReleaseProbe

    @property
    def release_label(self) -> str:
        return f"{self.project.name}=={self.project.version}"


@dataclass(frozen=True)
class LocalCandidateInventory:
    root_project: ProjectMetadata
    projects: tuple[ReleaseCandidate, ...]
    projects_by_name: Mapping[NormalizedName, ReleaseCandidate]
    errors: tuple[str, ...]


def read_project_metadata(pyproject_path: Path) -> ProjectMetadata:
    return ProjectMetadata.from_pyproject(pyproject_path)


def read_release_candidate(pyproject_path: Path) -> ReleaseCandidate:
    meta = read_project_metadata(pyproject_path)
    identity = discover_project_identity(pyproject_path.parent)
    return ReleaseCandidate(
        name=meta.name,
        version=identity.version,
        dependencies=meta.dependencies,
        path=meta.path,
    )


def discover_local_projects(repo_root: Path) -> tuple[ReleaseCandidate, ...]:
    external_dir = repo_root / "external"
    if not external_dir.is_dir():
        return ()
    return tuple(
        read_release_candidate(path)
        for path in sorted(external_dir.glob("*/pyproject.toml"))
    )


def _release_source_error(project: ReleaseCandidate) -> str | None:
    project_root = project.path.parent
    if not (project_root / ".git").exists():
        return None
    release_tag = f"v{project.version}"
    tag_probe = subprocess.run(
        ("git", "-C", str(project_root), "rev-parse", "--verify", "--quiet", f"refs/tags/{release_tag}"),
        capture_output=True,
        text=True,
        check=False,
    )
    if tag_probe.returncode != 0:
        return (
            f"Local release candidate {project.name}=={project.version} has no matching {release_tag} tag"
        )
    source_diff = subprocess.run(
        ("git", "-C", str(project_root), "diff", "--name-only", release_tag, "--", "pyproject.toml", "src"),
        capture_output=True,
        text=True,
        check=False,
    )
    if source_diff.returncode != 0:
        detail = source_diff.stderr.strip() or "git diff failed"
        return f"Could not validate {project.name} release source: {detail}"
    changed_paths = tuple(source_diff.stdout.splitlines())
    if changed_paths:
        return (
            f"Local release candidate {project.name}=={project.version} differs from {release_tag} "
            f"in published inputs: {', '.join(changed_paths)}"
        )
    return None


def _build_candidate_inventory(
    repo_root: Path,
    *,
    require_external: bool,
) -> LocalCandidateInventory:
    root_project = read_project_metadata(repo_root / "pyproject.toml")
    local_projects = discover_local_projects(repo_root)
    if not local_projects:
        missing_errors = (
            ("No local candidate projects found under external/*/pyproject.toml",)
            if require_external
            else ()
        )
        return LocalCandidateInventory(
            root_project=root_project,
            projects=(),
            projects_by_name=MappingProxyType({}),
            errors=missing_errors,
        )
    candidates: dict[NormalizedName, ReleaseCandidate] = {}
    errors: list[str] = []
    for project in local_projects:
        if project.canonical_name in candidates:
            existing = candidates[project.canonical_name]
            errors.append(
                f"Duplicate local project {project.name!r}: {existing.path} and {project.path}"
            )
            continue
        candidates[project.canonical_name] = project

    return LocalCandidateInventory(
        root_project=root_project,
        projects=local_projects,
        projects_by_name=MappingProxyType(candidates),
        errors=tuple(errors),
    )


def _compatibility_errors(inventory: LocalCandidateInventory) -> tuple[str, ...]:
    root_requirements = {
        canonicalize_name(req.name): req for req in inventory.root_project.dependencies
    }
    errors: list[str] = []
    for candidate_name, candidate in sorted(inventory.projects_by_name.items()):
        if candidate_name not in root_requirements:
            errors.append(
                f"{inventory.root_project.name} has no direct dependency on local candidate {candidate.name}=={candidate.version}"
            )
            continue
        req = root_requirements[candidate_name]
        if not CandidateRequirementCompatibility(req, candidate).accepts_candidate:
            errors.append(
                f"{inventory.root_project.name} requirement {req} excludes local candidate {candidate.name}=={candidate.version}"
            )

    for project in inventory.projects:
        for req in project.dependencies:
            dep_key = canonicalize_name(req.name)
            if dep_key not in inventory.projects_by_name:
                continue
            dep = inventory.projects_by_name[dep_key]
            if not CandidateRequirementCompatibility(req, dep).accepts_candidate:
                errors.append(
                    f"{project.name}=={project.version} requirement {req} excludes local candidate {dep.name}=={dep.version}"
                )
    return tuple(errors)


def validate_local_candidate_compatibility(
    repo_root: Path,
    *,
    require_external: bool = True,
) -> tuple[str, ...]:
    """Validate that root and ``external/*`` candidate versions can resolve together."""
    inventory = _build_candidate_inventory(repo_root, require_external=require_external)
    return inventory.errors + _compatibility_errors(inventory)


def validate_local_floors(
    repo_root: Path,
    *,
    require_external: bool = False,
) -> tuple[str, ...]:
    """Validate installer-facing ``external/*`` floors, stable versions, and v* release tags."""
    inventory = _build_candidate_inventory(repo_root, require_external=require_external)
    if not inventory.projects:
        return inventory.errors

    errors = list(inventory.errors)
    errors.extend(_compatibility_errors(inventory))
    root_requirements = {
        canonicalize_name(req.name): req for req in inventory.root_project.dependencies
    }
    for candidate_name, candidate in sorted(inventory.projects_by_name.items()):
        if candidate.version.is_prerelease:
            errors.append(
                f"Local release candidate {candidate.name}=={candidate.version} is a prerelease"
            )
        if candidate_name not in root_requirements:
            continue
        req = root_requirements[candidate_name]
        if req.specifier or req.url:
            errors.append(
                f"{inventory.root_project.name} requirement {req} manually pins or caps first-party package "
                f"{candidate.name}; declare unpinned {candidate.name} in git"
            )

    for project in inventory.projects:
        source_err = _release_source_error(project)
        if source_err is not None:
            errors.append(source_err)
    return tuple(errors)


def wait_for_published_candidates(
    repo_root: Path,
    *,
    timeout_seconds: float,
    poll_interval_seconds: float,
    waiter: Callable[..., PyPIReleaseProbe] = wait_for_release,
    monotonic: Callable[[], float] = time.monotonic,
) -> tuple[CandidatePublication, ...]:
    deadline = monotonic() + timeout_seconds
    publications: list[CandidatePublication] = []
    for project in discover_local_projects(repo_root):
        remaining = deadline - monotonic()
        if remaining <= 0:
            probe: PyPIReleaseProbe = UnavailablePyPIRelease(
                "shared candidate-publication deadline expired before this project could be checked"
            )
        else:
            probe = waiter(
                project.name,
                str(project.version),
                timeout_seconds=remaining,
                poll_interval_seconds=poll_interval_seconds,
            )
        publications.append(CandidatePublication(project=project, probe=probe))
        if probe.failure_diagnostics(project.name):
            break
    return tuple(publications)


@dataclass(frozen=True)
class FirstPartyRequirement:
    declared: str

    @property
    def requirement(self) -> Requirement:
        return Requirement(self.declared)

    @property
    def name(self) -> NormalizedName:
        return canonicalize_name(self.requirement.name)

    def _formatted_marker(self) -> str:
        req = self.requirement
        if ";" in self.declared:
            raw_marker = self.declared.split(";", 1)[1].strip().replace('"', "'")
            return f"; {raw_marker}"
        if req.marker:
            return "; " + str(req.marker).replace('"', "'")
        return ""

    def unpinned(self) -> str:
        req = self.requirement
        extras = f"[{','.join(sorted(req.extras))}]" if req.extras else ""
        return f"{req.name}{extras}{self._formatted_marker()}"

    def pinned(self, version: str) -> str:
        req = self.requirement
        extras = f"[{','.join(sorted(req.extras))}]" if req.extras else ""
        return f"{req.name}{extras}>={version}{self._formatted_marker()}"


def _collect_pyproject_requirements(
    pyproject_path: Path,
    package_names: Collection[NormalizedName],
) -> tuple[FirstPartyRequirement, ...]:
    targets = {canonicalize_name(pkg) for pkg in package_names}
    if not targets or not pyproject_path.is_file():
        return ()
    empty_map = BoundaryMap({})
    raw_doc = BoundaryMap.from_toml(pyproject_path)
    build_sys = raw_doc.optional_map("build-system") or empty_map
    proj = raw_doc.optional_map("project") or empty_map
    opt_deps = proj.optional_map("optional-dependencies") or empty_map
    raw_strings: list[str] = [
        *build_sys.optional_str_tuple("requires"),
        *proj.optional_str_tuple("dependencies"),
        *(
            item
            for group_name in opt_deps.keys()
            for item in opt_deps.optional_str_tuple(group_name)
        ),
    ]
    matched: list[FirstPartyRequirement] = []
    for raw_item in raw_strings:
        cleaned = raw_item.strip()
        if not cleaned:
            continue
        parsed = Requirement(cleaned)
        if not parsed.url and canonicalize_name(parsed.name) in targets:
            matched.append(FirstPartyRequirement(cleaned))
    return tuple(matched)


def _replace_quoted_pyproject_literal(
    text: str,
    old_value: str,
    new_value: str,
    pyproject_path: Path,
) -> str:
    for quote_char in ('"', "'"):
        old_token = f"{quote_char}{old_value}{quote_char}"
        if old_token in text:
            return text.replace(old_token, f"{quote_char}{new_value}{quote_char}", 1)
    raise ValueError(f"Could not locate quoted requirement {old_value!r} in {pyproject_path}.")


def release_project_first_party(pyproject_path: Path) -> tuple[FirstPartyRequirement, ...]:
    local = {project.canonical_name for project in discover_local_projects(pyproject_path.parent)}
    return _collect_pyproject_requirements(pyproject_path, local)


def release_project_resolve(pyproject_path: Path) -> dict[str, str]:
    tested: dict[NormalizedName, Version] = {
        project.canonical_name: project.version
        for project in discover_local_projects(pyproject_path.parent)
    }
    pins: dict[str, str] = {}
    for dependency in release_project_first_party(pyproject_path):
        version = tested[dependency.name]
        if not dependency.requirement.specifier.contains(version, prereleases=True):
            raise ValueError(
                f"{dependency.declared!r} does not admit {dependency.name}=={version}, "
                "the version its submodule declares at this commit."
            )
        pins[str(dependency.name)] = str(version)
    return pins


def release_project_apply(pyproject_path: Path, pins: Mapping[str, str]) -> None:
    if not pins:
        return
    normalized_pins = {canonicalize_name(pkg): str(ver) for pkg, ver in pins.items()}
    local_names = {project.canonical_name for project in discover_local_projects(pyproject_path.parent)}
    missing_local = sorted(str(pkg) for pkg in local_names if pkg not in normalized_pins)
    if missing_local:
        raise KeyError(f"No release pin for first-party dependencies: {missing_local}")
    matched = _collect_pyproject_requirements(pyproject_path, set(normalized_pins))
    original_text = pyproject_path.read_text(encoding="utf-8")
    updated_text = original_text
    for dependency in matched:
        rewritten = dependency.pinned(normalized_pins[dependency.name])
        if rewritten != dependency.declared:
            updated_text = _replace_quoted_pyproject_literal(
                updated_text,
                dependency.declared,
                rewritten,
                pyproject_path,
            )
    if updated_text != original_text:
        tomllib.loads(updated_text)
        pyproject_path.write_text(updated_text, encoding="utf-8")


def unpin_project_requirements(
    pyproject_path: Path,
    package_names: Collection[NormalizedName],
) -> bool:
    matched = _collect_pyproject_requirements(pyproject_path, package_names)
    if not matched:
        return False
    original_text = pyproject_path.read_text(encoding="utf-8")
    updated_text = original_text
    for dependency in matched:
        rewritten = dependency.unpinned()
        if rewritten != dependency.declared:
            updated_text = _replace_quoted_pyproject_literal(
                updated_text,
                dependency.declared,
                rewritten,
                pyproject_path,
            )
    if updated_text == original_text:
        return False
    tomllib.loads(updated_text)
    pyproject_path.write_text(updated_text, encoding="utf-8")
    return True
