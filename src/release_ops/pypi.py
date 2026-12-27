"""PyPI propagation probes, SHA-256 release materialization, and first-party dependency floors/pins."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import subprocess
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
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
        href = dict(attrs).get("href")
        if not href:
            return
        path = urlparse(href).path
        filename = unquote(path.rsplit("/", maxsplit=1)[-1])
        if filename:
            self.filenames.add(filename)


@dataclass(frozen=True, slots=True)
class PyPIReleaseProbe:
    """Result of checking one exact package version through PyPI."""

    available: bool
    detail: str
    wheel_url: str | None = None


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


def _decode_release_file(record: object) -> PyPIReleaseFile | None:
    match record:
        case {"url": str() as file_url, "filename": str() as filename} if file_url and filename:
            if Path(filename).name != filename or filename in {".", ".."}:
                raise PyPIReleaseMetadataError(
                    f"exact release has an unsafe filename: {filename!r}"
                )
            match record:
                case {"digests": {"sha256": str() as sha256}} if re.fullmatch(r"[0-9a-f]{64}", sha256) is not None:
                    pass
                case _:
                    raise PyPIReleaseMetadataError(
                        f"exact release file {filename!r} has no valid SHA-256 digest"
                    )
            parsed_url = urlparse(file_url)
            if (
                parsed_url.scheme != "https"
                or parsed_url.hostname is None
                or parsed_url.username is not None
                or parsed_url.password is not None
                or parsed_url.fragment
            ):
                raise PyPIReleaseMetadataError(
                    f"exact release file {filename!r} does not use a plain HTTPS URL"
                )
            return PyPIReleaseFile(filename, file_url, sha256)
    return None


def _release_files_from_payload(
    payload: object,
    version: str,
) -> tuple[PyPIReleaseFile, ...]:
    match payload:
        case {"info": {"version": str() as published_version}}:
            if published_version != version:
                raise PyPIReleaseMetadataError(
                    f"PyPI returned version {published_version!r} instead of {version!r}"
                )
        case dict():
            raise PyPIReleaseMetadataError(
                f"PyPI returned missing version instead of {version!r}"
            )
        case _:
            raise PyPIReleaseMetadataError("PyPI returned a non-object JSON payload")

    match payload:
        case {"urls": list() as raw_urls}:
            validated = [
                decoded
                for item in raw_urls
                if (decoded := _decode_release_file(item)) is not None
            ]
        case _:
            validated = []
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
        payload = json.loads(fetcher(url, 30.0).decode("utf-8"))
    except HTTPError as exc:
        if exc.code == 404:
            return PyPIReleaseProbe(False, "exact release is not visible yet")
        return PyPIReleaseProbe(False, f"PyPI returned HTTP {exc.code}")
    except (OSError, ValueError) as exc:
        return PyPIReleaseProbe(
            False, f"PyPI probe failed: {type(exc).__name__}: {exc}"
        )

    try:
        release_files = _release_files_from_payload(payload, version)
    except PyPIReleaseMetadataError as exc:
        return PyPIReleaseProbe(False, str(exc))
    published_wheels = tuple(
        release_file
        for release_file in release_files
        if release_file.filename.endswith(".whl")
    )
    if not published_wheels:
        return PyPIReleaseProbe(
            False,
            "exact release is visible but has no published wheel",
        )
    selected_wheel = _select_compatible_wheel(published_wheels)
    if selected_wheel is None:
        return PyPIReleaseProbe(
            False,
            "exact release is visible but has no wheel compatible with this platform",
        )
    return PyPIReleaseProbe(
        True,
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
        payload = json.loads(fetcher(metadata_url, 30.0).decode("utf-8"))
        release_files = _release_files_from_payload(payload, version)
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
    wheel_probe = probe_release_wheel(project, version, fetcher=fetcher)
    if not wheel_probe.available:
        return wheel_probe
    if wheel_probe.wheel_url is None:
        raise RuntimeError("Available PyPI wheel probe returned no wheel URL.")

    wheel_filename = unquote(urlparse(wheel_probe.wheel_url).path.rsplit("/", 1)[-1])
    simple_url = simple_project_url(project)
    try:
        parser = _SimpleIndexParser()
        parser.feed(fetcher(simple_url, 30.0).decode("utf-8"))
    except HTTPError as exc:
        return PyPIReleaseProbe(
            False,
            f"PyPI installer index returned HTTP {exc.code}",
        )
    except (OSError, UnicodeError, ValueError) as exc:
        return PyPIReleaseProbe(
            False,
            f"PyPI installer-index probe failed: {type(exc).__name__}: {exc}",
        )

    if wheel_filename not in parser.filenames:
        return PyPIReleaseProbe(
            False,
            "exact release metadata is visible but the installer index has not propagated it yet",
        )
    return PyPIReleaseProbe(
        True,
        f"PyPI metadata and installer index serve {project}=={version} with an installable wheel",
        wheel_probe.wheel_url,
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
        if result.available:
            return result
        remaining = deadline - monotonic()
        if remaining <= 0:
            return PyPIReleaseProbe(
                False,
                f"timed out waiting for {project}=={version}; last probe: {result.detail}",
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
        payload = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        match payload:
            case {"project": {"name": str() as name} as project_section}:
                raw_deps: tuple[str, ...]
                match project_section:
                    case {"dependencies": list() as dep_list}:
                        raw_deps = tuple(str(d) for d in dep_list)
                    case _:
                        raw_deps = ()
                ver: Version | None
                match project_section:
                    case {"version": str() as ver_text}:
                        ver = Version(ver_text)
                    case _:
                        ver = None
                return cls(
                    name=name,
                    version=ver,
                    dependencies=tuple(Requirement(dep) for dep in raw_deps),
                    path=pyproject_path,
                )
        raise ValueError(f"Malformed [project] table in {pyproject_path}")


@dataclass(frozen=True)
class ReleaseCandidate(ProjectMetadata):
    version: Version


@dataclass(frozen=True)
class CandidateRequirementCompatibility:
    requirement: Requirement
    candidate: ReleaseCandidate

    @property
    def accepts_candidate(self) -> bool:
        specifiers = self.requirement.specifier
        return not specifiers or specifiers.contains(
            self.candidate.version,
            prereleases=True,
        )

    @property
    def requires_candidate_floor(self) -> bool:
        for specifier in self.requirement.specifier:
            if specifier.operator not in {">=", "~=", "==", "==="}:
                continue
            if specifier.operator == "==" and specifier.version.endswith(".*"):
                continue
            try:
                floor = Version(specifier.version)
            except ValueError:
                continue
            if floor >= self.candidate.version:
                return True
        return False


@dataclass(frozen=True)
class CandidatePublication:
    project: ReleaseCandidate
    probe: PyPIReleaseProbe

    def verified_wheel_requirement(self) -> str:
        if not self.probe.available or self.probe.wheel_url is None:
            raise RuntimeError(
                f"{self.project.name}=={self.project.version}: {self.probe.detail}"
            )
        return self.probe.wheel_url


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


def validate_local_floors(repo_root: Path) -> tuple[str, ...]:
    """Validate local ``external/*`` candidate floors when ``external/`` is present."""
    local_projects = discover_local_projects(repo_root)
    if not local_projects:
        return ()
    root_project = read_project_metadata(repo_root / "pyproject.toml")
    candidates: dict[NormalizedName, ReleaseCandidate] = {}
    errors: list[str] = []
    for project in local_projects:
        existing = candidates.get(project.canonical_name)
        if existing is not None:
            errors.append(
                f"Duplicate local project {project.name!r}: {existing.path} and {project.path}"
            )
            continue
        candidates[project.canonical_name] = project

    inventory = LocalCandidateInventory(
        root_project=root_project,
        projects=local_projects,
        projects_by_name=MappingProxyType(candidates),
        errors=tuple(errors),
    )

    root_requirements = {
        canonicalize_name(req.name): req for req in inventory.root_project.dependencies
    }
    for candidate_name, candidate in sorted(inventory.projects_by_name.items()):
        req = root_requirements.get(candidate_name)
        if req is None:
            errors.append(
                f"{root_project.name} has no direct dependency on local candidate {candidate.name}=={candidate.version}"
            )
            continue
        compat = CandidateRequirementCompatibility(req, candidate)
        if not compat.accepts_candidate:
            errors.append(
                f"{root_project.name} requirement {req} excludes local candidate {candidate.name}=={candidate.version}"
            )
            continue
        if candidate.version.is_prerelease:
            errors.append(
                f"Local release candidate {candidate.name}=={candidate.version} is a prerelease"
            )
        if not compat.requires_candidate_floor:
            errors.append(
                f"{root_project.name} requirement {req} does not require floor {candidate.name}>={candidate.version}"
            )

    for project in inventory.projects:
        for req in project.dependencies:
            dep = inventory.projects_by_name.get(canonicalize_name(req.name))
            if dep is None:
                continue
            if not CandidateRequirementCompatibility(req, dep).accepts_candidate:
                errors.append(
                    f"{project.name}=={project.version} requirement {req} excludes local candidate {dep.name}=={dep.version}"
                )
        source_err = _release_source_error(project)
        if source_err is not None:
            errors.append(source_err)
    return tuple(errors)


def wait_for_published_candidates(
    repo_root: Path,
    *,
    timeout_seconds: float,
    poll_interval_seconds: float,
) -> tuple[CandidatePublication, ...]:
    deadline = time.monotonic() + timeout_seconds
    publications: list[CandidatePublication] = []
    for project in discover_local_projects(repo_root):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            probe = PyPIReleaseProbe(
                False,
                "shared candidate-publication deadline expired before this project could be checked",
            )
        else:
            probe = wait_for_release(
                project.name,
                str(project.version),
                timeout_seconds=remaining,
                poll_interval_seconds=poll_interval_seconds,
            )
        publications.append(CandidatePublication(project=project, probe=probe))
        if not probe.available:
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

    def pinned(self, version: str) -> str:
        req = self.requirement
        extras = f"[{','.join(sorted(req.extras))}]" if req.extras else ""
        marker = f"; {req.marker}" if req.marker is not None else ""
        return f"{req.name}{extras}=={version}{marker}"


def release_project_first_party(pyproject_path: Path) -> tuple[FirstPartyRequirement, ...]:
    local = {project.canonical_name for project in discover_local_projects(pyproject_path.parent)}
    if not local:
        return ()
    dependencies = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))["project"].get("dependencies", ())
    return tuple(
        FirstPartyRequirement(declared)
        for declared in dependencies
        if canonicalize_name(Requirement(declared).name) in local
    )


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
    text = pyproject_path.read_text(encoding="utf-8")
    first_party = release_project_first_party(pyproject_path)
    unpinned = sorted({str(dep.name) for dep in first_party} - set(pins))
    if unpinned:
        raise KeyError(f"No release pin for first-party dependencies: {unpinned}")
    for dependency in first_party:
        declared = f'"{dependency.declared}"'
        if text.count(declared) != 1:
            raise ValueError(f"{declared} must appear exactly once in {pyproject_path}.")
        text = text.replace(declared, f'"{dependency.pinned(pins[str(dependency.name)])}"')
    pyproject_path.write_text(text, encoding="utf-8")
