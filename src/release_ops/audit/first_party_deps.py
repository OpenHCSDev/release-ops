"""Enforce unpinned latest-main OpenHCSDev first-party dependency floors across repositories."""

from __future__ import annotations

import os
import re
import tomllib
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from urllib.error import HTTPError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import NormalizedName, canonicalize_name
from packaging.version import InvalidVersion, Version

from release_ops.boundary import BoundaryDecodeError, BoundaryMap

PYPI_PROJECT_JSON_BASE_URL = "https://pypi.org/pypi"
GITHUB_API_REPOS_BASE_URL = "https://api.github.com/repos"

PUBLISHED_REPO_INPUT_FILES: frozenset[str] = frozenset(
    {
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
    }
)
PUBLISHED_REPO_INPUT_PREFIXES: tuple[str, ...] = (
    "src/",
    "openhcs/",
    "openhcs_desktop_contract/",
)
QUOTED_REQUIREMENT_LITERAL_RE = re.compile(
    r"""(?P<quote>["'])(?P<value>[^"\\\n]+)(?P=quote)"""
)

FIRST_PARTY_REPOSITORIES: Mapping[NormalizedName, str] = MappingProxyType(
    {
        canonicalize_name("arraybridge"): "OpenHCSDev/ArrayBridge",
        canonicalize_name("arraypipe"): "OpenHCSDev/arraypipe",
        canonicalize_name("batrachian-toad"): "OpenHCSDev/toad",
        canonicalize_name("formbridge"): "OpenHCSDev/formbridge",
        canonicalize_name("metaclass-registry"): "OpenHCSDev/metaclass-registry",
        canonicalize_name("objectstate"): "OpenHCSDev/ObjectState",
        canonicalize_name("openhcs"): "OpenHCSDev/openhcs",
        canonicalize_name("openhcs-basicpy"): "OpenHCSDev/BaSiCPy",
        canonicalize_name("polystore"): "OpenHCSDev/PolyStore",
        canonicalize_name("pycodify"): "OpenHCSDev/pycodify",
        canonicalize_name("pyqt-reactive"): "OpenHCSDev/PyQT-reactive",
        canonicalize_name("python-introspect"): "OpenHCSDev/python-introspect",
        canonicalize_name("streamviewer"): "OpenHCSDev/streamviewer",
        canonicalize_name("textual-diff-view"): "OpenHCSDev/textual-diff-view",
        canonicalize_name("textual-image"): "OpenHCSDev/textual-image",
        canonicalize_name("textual-nominal"): "OpenHCSDev/textual-reactive",
        canonicalize_name("ui-theme"): "OpenHCSDev/ui-theme",
        canonicalize_name("zmqruntime"): "OpenHCSDev/ZMQRuntime",
    }
)


def is_published_repo_input(relative_path: str) -> bool:
    """Return whether ``relative_path`` affects a published distribution artifact."""
    return relative_path in PUBLISHED_REPO_INPUT_FILES or relative_path.startswith(
        PUBLISHED_REPO_INPUT_PREFIXES
    )


class SpecifierFloorVerdict(ABC):
    """Nominal static validation verdict for a first-party requirement specifier."""

    @abstractmethod
    def record_static_error(self, errors: list[str]) -> None:
        """Append any static specifier violation to ``errors``."""

    @abstractmethod
    def record_version_audit(
        self,
        declared: DeclaredFirstPartyRequirement,
        latest_version: Version,
        github_repository: str,
        errors: list[str],
    ) -> None:
        """Audit the requirement against ``latest_version`` and append any violation to ``errors``."""


@dataclass(frozen=True, slots=True)
class OpenFloorVerdict(SpecifierFloorVerdict):
    """Requirement declares a single valid stable ``>=floor`` clause."""

    floor: Version

    def record_static_error(self, errors: list[str]) -> None:
        del errors

    def record_version_audit(
        self,
        declared: DeclaredFirstPartyRequirement,
        latest_version: Version,
        github_repository: str,
        errors: list[str],
    ) -> None:
        expected = declared.format_open_floor(latest_version)
        if self.floor < latest_version:
            errors.append(
                f"{declared.section}: {declared.raw!r} declares stale floor >={self.floor} for "
                f"{declared.canonical_name} ({github_repository}); latest published release on PyPI "
                f"is {latest_version} — update to {expected!r}."
            )
        elif self.floor > latest_version:
            errors.append(
                f"{declared.section}: {declared.raw!r} requires unpublished floor >={self.floor} "
                f"for {declared.canonical_name} ({github_repository}); PyPI latest is "
                f"{latest_version} — release {github_repository} main to PyPI first."
            )


@dataclass(frozen=True, slots=True)
class InvalidFloorVerdict(SpecifierFloorVerdict):
    """Requirement omits a floor, pins/caps versions, or uses a prerelease/URL specifier."""

    message: str

    def record_static_error(self, errors: list[str]) -> None:
        errors.append(self.message)

    def record_version_audit(
        self,
        declared: DeclaredFirstPartyRequirement,
        latest_version: Version,
        github_repository: str,
        errors: list[str],
    ) -> None:
        del declared, latest_version, github_repository
        errors.append(self.message)


@dataclass(frozen=True, slots=True)
class DeclaredFirstPartyRequirement:
    """One first-party OpenHCSDev requirement declared in ``pyproject.toml``."""

    section: str
    raw: str

    @property
    def requirement(self) -> Requirement:
        return Requirement(self.raw)

    @property
    def canonical_name(self) -> NormalizedName:
        return canonicalize_name(self.requirement.name)

    def format_open_floor(self, target_version: Version) -> str:
        """Format this requirement as an open ``>=target_version`` lower bound."""
        req = self.requirement
        extras = f"[{','.join(sorted(req.extras))}]" if req.extras else ""
        marker = f"; {req.marker}" if req.marker else ""
        return f"{req.name}{extras}>={target_version}{marker}"

    def specifier_verdict(self) -> SpecifierFloorVerdict:
        """Inspect static specifier syntax and return a nominal floor verdict."""
        req = self.requirement
        if req.url:
            return InvalidFloorVerdict(
                f"{self.section}: {self.raw!r} uses a direct URL dependency for OpenHCSDev package "
                f"{self.canonical_name}; publish upstream main to PyPI and declare "
                f"'{self.canonical_name}>={{latest}}'."
            )
        specs = tuple(req.specifier)
        if not specs:
            return InvalidFloorVerdict(
                f"{self.section}: {self.raw!r} omits a version floor for OpenHCSDev package "
                f"{self.canonical_name}; declare '{self.canonical_name}>={{latest}}'."
            )
        disallowed = [str(spec) for spec in specs if spec.operator != ">="]
        if disallowed:
            joined = ", ".join(disallowed)
            return InvalidFloorVerdict(
                f"{self.section}: {self.raw!r} manually pins or caps OpenHCSDev package "
                f"{self.canonical_name} ({joined}); only an open lower bound "
                f"'{self.canonical_name}>={{latest}}' is permitted."
            )
        if len(specs) != 1:
            return InvalidFloorVerdict(
                f"{self.section}: {self.raw!r} declares multiple lower-bound clauses for "
                f"OpenHCSDev package {self.canonical_name}; declare a single "
                f"'{self.canonical_name}>={{latest}}' floor."
            )
        try:
            floor_version = Version(specs[0].version)
        except InvalidVersion:
            return InvalidFloorVerdict(
                f"{self.section}: {self.raw!r} has an invalid PEP 440 floor version "
                f"{specs[0].version!r}."
            )
        if floor_version.is_prerelease or floor_version.is_devrelease:
            return InvalidFloorVerdict(
                f"{self.section}: {self.raw!r} uses prerelease floor {specs[0]} for OpenHCSDev "
                f"package {self.canonical_name}; publish a stable upstream release on PyPI."
            )
        return OpenFloorVerdict(floor_version)


class UpstreamFirstPartyStatus(ABC):
    """Nominal audit outcome for an upstream OpenHCSDev package's PyPI and GitHub ``main`` state."""

    @abstractmethod
    def record_requirement_audit(
        self,
        declared: DeclaredFirstPartyRequirement,
        errors: list[str],
    ) -> None:
        """Append any pin, stale-floor, or upstream-unreleased-main violations to ``errors``."""

    @abstractmethod
    def require_synced_version(self, package_name: str) -> Version:
        """Return the synced latest PyPI version or raise ``RuntimeError`` when upstream drifted."""


@dataclass(frozen=True, slots=True)
class SyncedUpstreamFirstPartyStatus(UpstreamFirstPartyStatus):
    """Upstream ``main`` has zero unreleased package changes past ``latest_version`` on PyPI."""

    latest_version: Version
    github_repository: str

    def record_requirement_audit(
        self,
        declared: DeclaredFirstPartyRequirement,
        errors: list[str],
    ) -> None:
        declared.specifier_verdict().record_version_audit(
            declared,
            self.latest_version,
            self.github_repository,
            errors,
        )

    def require_synced_version(self, package_name: str) -> Version:
        del package_name
        return self.latest_version


@dataclass(frozen=True, slots=True)
class DriftedUpstreamMainStatus(UpstreamFirstPartyStatus):
    """Upstream ``main`` has unreleased published-input commits past ``latest_version`` on PyPI."""

    latest_version: Version
    github_repository: str
    changed_inputs: tuple[str, ...]

    def _drift_message(self, package_label: str) -> str:
        joined = ", ".join(self.changed_inputs[:8])
        return (
            f"{package_label} ({self.github_repository}) has unreleased main commits past "
            f"PyPI v{self.latest_version} touching {joined}; release {self.github_repository} "
            f"main to PyPI first instead of pinning to {self.latest_version}."
        )

    def record_requirement_audit(
        self,
        declared: DeclaredFirstPartyRequirement,
        errors: list[str],
    ) -> None:
        declared.specifier_verdict().record_static_error(errors)
        errors.append(
            f"{declared.section}: {declared.raw!r} -> "
            f"{self._drift_message(str(declared.canonical_name))}"
        )

    def require_synced_version(self, package_name: str) -> Version:
        raise RuntimeError(self._drift_message(package_name))


@dataclass(frozen=True, slots=True)
class UnavailableUpstreamStatus(UpstreamFirstPartyStatus):
    """PyPI metadata or GitHub release-tag comparison could not certify upstream ``main``."""

    github_repository: str
    detail: str

    def record_requirement_audit(
        self,
        declared: DeclaredFirstPartyRequirement,
        errors: list[str],
    ) -> None:
        declared.specifier_verdict().record_static_error(errors)
        errors.append(
            f"{declared.section}: {declared.raw!r} ({self.github_repository}): {self.detail}"
        )

    def require_synced_version(self, package_name: str) -> Version:
        raise RuntimeError(f"{package_name} ({self.github_repository}): {self.detail}")


def _read_https_bytes(
    url: str,
    headers: Mapping[str, str],
    timeout: float = 30.0,
) -> bytes:
    parsed = urlparse(url)
    hostname = parsed.hostname or ""
    if parsed.scheme != "https" or not hostname:
        raise ValueError(f"Expected HTTPS URL, got {url!r}")
    req = Request(url, headers=dict(headers))
    with urlopen(req, timeout=timeout) as response:
        payload: bytes = response.read()
        return payload


def _resolve_github_token(explicit_token: str = "") -> str:
    if explicit_token.strip():
        return explicit_token.strip()
    env_Snapshot = dict(os.environ)
    for env_key in ("GH_TOKEN", "GITHUB_TOKEN"):
        if env_key in env_Snapshot:
            candidate = env_Snapshot[env_key].strip()
            if candidate:
                return candidate
    return ""


def probe_upstream_first_party_status(
    package: NormalizedName,
    github_repository: str,
    *,
    github_token: str = "",
    url_reader: Callable[[str, Mapping[str, str], float], bytes] = _read_https_bytes,
) -> UpstreamFirstPartyStatus:
    """Verify ``package``'s latest PyPI release and compare ``v<version>...main`` on GitHub."""
    pypi_url = f"{PYPI_PROJECT_JSON_BASE_URL}/{quote(str(package), safe='')}/json"
    base_headers = {"User-Agent": "openhcsdev-release-ops"}
    try:
        pypi_raw = url_reader(pypi_url, base_headers, 30.0).decode("utf-8")
        pypi_doc = BoundaryMap.from_json(pypi_raw, context=f"PyPI {package} JSON")
        raw_version = pypi_doc.require_map("info").require_str("version", non_empty=True)
        latest_version = Version(raw_version)
    except HTTPError as exc:
        if exc.code == 404:
            return UnavailableUpstreamStatus(
                github_repository,
                f"{package} is not published on PyPI yet; release {github_repository} main first.",
            )
        return UnavailableUpstreamStatus(
            github_repository,
            f"PyPI query failed with HTTP {exc.code}",
        )
    except (OSError, UnicodeError, BoundaryDecodeError, InvalidVersion) as exc:
        return UnavailableUpstreamStatus(
            github_repository,
            f"PyPI query failed: {type(exc).__name__}: {exc}",
        )

    resolved_token = _resolve_github_token(github_token)
    auth_headers = (("Authorization", f"Bearer {resolved_token}"),) if resolved_token else ()
    gh_headers: dict[str, str] = dict(
        (
            ("Accept", "application/vnd.github+json"),
            ("User-Agent", "openhcsdev-release-ops"),
            ("X-GitHub-Api-Version", "2022-11-28"),
            *auth_headers,
        )
    )

    compare_url = (
        f"{GITHUB_API_REPOS_BASE_URL}/{github_repository}/compare/"
        f"{quote(f'v{latest_version}', safe='')}...main"
    )
    try:
        compare_raw = url_reader(compare_url, gh_headers, 30.0).decode("utf-8")
        compare_doc = BoundaryMap.from_json(
            compare_raw,
            context=f"GitHub compare {github_repository}",
        )
    except HTTPError as exc:
        if exc.code == 404:
            return UnavailableUpstreamStatus(
                github_repository,
                f"GitHub tag v{latest_version} is missing or main could not be compared; "
                f"release {github_repository} main cleanly to PyPI.",
            )
        return UnavailableUpstreamStatus(
            github_repository,
            f"GitHub compare failed with HTTP {exc.code}",
        )
    except (OSError, UnicodeError, BoundaryDecodeError) as exc:
        return UnavailableUpstreamStatus(
            github_repository,
            f"GitHub compare failed: {type(exc).__name__}: {exc}",
        )

    changed_inputs = tuple(
        filename
        for file_entry in compare_doc.optional_map_tuple("files")
        if is_published_repo_input(filename := file_entry.optional_str("filename"))
    )
    if changed_inputs:
        return DriftedUpstreamMainStatus(
            latest_version=latest_version,
            github_repository=github_repository,
            changed_inputs=changed_inputs,
        )
    return SyncedUpstreamFirstPartyStatus(
        latest_version=latest_version,
        github_repository=github_repository,
    )


def collect_declared_first_party_requirements(
    pyproject_path: Path,
    *,
    repositories: Mapping[NormalizedName, str] = FIRST_PARTY_REPOSITORIES,
) -> tuple[DeclaredFirstPartyRequirement, ...]:
    """Collect all first-party OpenHCSDev requirements declared in ``pyproject_path``."""
    doc = BoundaryMap.from_toml(pyproject_path)
    own_name = canonicalize_name("")
    if doc.has("project"):
        project_map = doc.require_map("project")
        raw_own_name = project_map.optional_str("name").strip()
        if raw_own_name:
            own_name = canonicalize_name(raw_own_name)

    raw_sections: list[tuple[str, tuple[str, ...]]] = []
    if doc.has("project"):
        project_map = doc.require_map("project")
        raw_sections.append(("project.dependencies", project_map.optional_str_tuple("dependencies")))
        if project_map.has("optional-dependencies"):
            opt_map = project_map.require_map("optional-dependencies")
            for extra_name in opt_map.keys():
                raw_sections.append(
                    (
                        f"project.optional-dependencies.{extra_name}",
                        opt_map.optional_str_tuple(extra_name),
                    )
                )
    if doc.has("build-system"):
        build_map = doc.require_map("build-system")
        raw_sections.append(("build-system.requires", build_map.optional_str_tuple("requires")))
    if doc.has("dependency-groups"):
        groups_map = doc.require_map("dependency-groups")
        for group_name in groups_map.keys():
            raw_sections.append(
                (
                    f"dependency-groups.{group_name}",
                    groups_map.optional_string_elements(group_name),
                )
            )

    collected: list[DeclaredFirstPartyRequirement] = []
    for section_label, entries in raw_sections:
        for raw_entry in entries:
            parsed = Requirement(raw_entry)
            pkg_key = canonicalize_name(parsed.name)
            if pkg_key != own_name and pkg_key in repositories:
                collected.append(DeclaredFirstPartyRequirement(section=section_label, raw=raw_entry))
    return tuple(collected)


def check_first_party_dependencies(
    pyproject_path: Path,
    *,
    repositories: Mapping[NormalizedName, str] = FIRST_PARTY_REPOSITORIES,
    upstream_probe: Callable[
        [NormalizedName, str], UpstreamFirstPartyStatus
    ] = probe_upstream_first_party_status,
) -> tuple[str, ...]:
    """Audit ``pyproject_path`` for manual OpenHCSDev caps/pins, stale floors, or unreleased upstream ``main``."""
    declared_reqs = collect_declared_first_party_requirements(
        pyproject_path,
        repositories=repositories,
    )
    if not declared_reqs:
        return ()

    statuses: dict[NormalizedName, UpstreamFirstPartyStatus] = {}
    for req in declared_reqs:
        if req.canonical_name not in statuses:
            statuses[req.canonical_name] = upstream_probe(
                req.canonical_name,
                repositories[req.canonical_name],
            )

    errors: list[str] = []
    for req in declared_reqs:
        statuses[req.canonical_name].record_requirement_audit(req, errors)
    return tuple(errors)


def _replace_quoted_requirement(text: str, old_value: str, new_value: str, path: Path) -> str:
    for quote_char in ('"', "'"):
        old_token = f"{quote_char}{old_value}{quote_char}"
        if old_token in text:
            return text.replace(old_token, f"{quote_char}{new_value}{quote_char}", 1)
    raise RuntimeError(f"Could not locate quoted requirement {old_value!r} in {path}")


def sync_first_party_dependencies(
    pyproject_path: Path,
    *,
    repositories: Mapping[NormalizedName, str] = FIRST_PARTY_REPOSITORIES,
    upstream_probe: Callable[
        [NormalizedName, str], UpstreamFirstPartyStatus
    ] = probe_upstream_first_party_status,
) -> tuple[str, ...]:
    """Rewrite all OpenHCSDev dependencies in ``pyproject_path`` to ``>=<latest_pypi>`` open floors."""
    declared_reqs = collect_declared_first_party_requirements(
        pyproject_path,
        repositories=repositories,
    )
    if not declared_reqs:
        return ()

    target_versions: dict[NormalizedName, Version] = {}
    for req in declared_reqs:
        pkg = req.canonical_name
        if pkg not in target_versions:
            status = upstream_probe(pkg, repositories[pkg])
            target_versions[pkg] = status.require_synced_version(str(pkg))

    original_text = pyproject_path.read_text(encoding="utf-8")
    updated_text = original_text
    changes: list[str] = []

    for match in QUOTED_REQUIREMENT_LITERAL_RE.finditer(original_text):
        candidate_literal = match.group("value")
        try:
            parsed = Requirement(candidate_literal)
        except InvalidRequirement:
            continue
        pkg_key = canonicalize_name(parsed.name)
        if pkg_key not in target_versions:
            continue
        rewritten = DeclaredFirstPartyRequirement("pyproject.toml", candidate_literal).format_open_floor(
            target_versions[pkg_key]
        )
        if rewritten != candidate_literal and (
            f'"{candidate_literal}"' in updated_text or f"'{candidate_literal}'" in updated_text
        ):
            updated_text = _replace_quoted_requirement(
                updated_text,
                candidate_literal,
                rewritten,
                pyproject_path,
            )
            changes.append(f"{candidate_literal} -> {rewritten}")

    if updated_text != original_text:
        tomllib.loads(updated_text)
        pyproject_path.write_text(updated_text, encoding="utf-8")
    return tuple(changes)
