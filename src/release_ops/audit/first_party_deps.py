"""Enforce zero manual OpenHCSDev first-party version pins in git and automate live-main CI + PyPI floor stamping."""

from __future__ import annotations

import email
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from urllib.error import HTTPError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen
from zipfile import ZipFile

from packaging.requirements import Requirement
from packaging.utils import NormalizedName, canonicalize_name
from packaging.version import InvalidVersion, Version

from release_ops.boundary import BoundaryDecodeError, BoundaryMap
from release_ops.pypi import read_release_candidate, wait_for_release
from release_ops.readiness import ReleaseCommandRunner, ReleaseCommit
from release_ops.submodule_sync import next_patch_version, write_package_version

PYPI_JSON_BASE_URL = "https://pypi.org/pypi"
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
FIRST_PARTY_REPOSITORIES: Mapping[NormalizedName, str] = MappingProxyType(
    {
        canonicalize_name("agent-comms"): "OpenHCSDev/agent-comms",
        canonicalize_name("arraybridge"): "OpenHCSDev/ArrayBridge",
        canonicalize_name("arraypipe"): "OpenHCSDev/arraypipe",
        canonicalize_name("batrachian-toad"): "OpenHCSDev/toad",
        canonicalize_name("dqdock"): "OpenHCSDev/DQDock",
        canonicalize_name("formbridge"): "OpenHCSDev/formbridge",
        canonicalize_name("live-surfaces"): "OpenHCSDev/live-surfaces",
        canonicalize_name("metaclass-registry"): "OpenHCSDev/metaclass-registry",
        canonicalize_name("nominal-refactor-advisor"): "OpenHCSDev/NominalRefactorAdvisor",
        canonicalize_name("objectstate"): "OpenHCSDev/ObjectState",
        canonicalize_name("openhcs"): "OpenHCSDev/openhcs",
        canonicalize_name("openhcs-basicpy"): "OpenHCSDev/BaSiCPy",
        canonicalize_name("personal-model"): "OpenHCSDev/personal-model",
        canonicalize_name("polystore"): "OpenHCSDev/PolyStore",
        canonicalize_name("pycodify"): "OpenHCSDev/pycodify",
        canonicalize_name("pyqt-reactive"): "OpenHCSDev/PyQT-reactive",
        canonicalize_name("python-introspect"): "OpenHCSDev/python-introspect",
        canonicalize_name("release-ops"): "OpenHCSDev/release-ops",
        canonicalize_name("streamviewer"): "OpenHCSDev/streamviewer",
        canonicalize_name("textual-diff-view"): "OpenHCSDev/textual-diff-view",
        canonicalize_name("textual-image"): "OpenHCSDev/textual-image",
        canonicalize_name("textual-nominal"): "OpenHCSDev/textual-nominal",
        canonicalize_name("ui-theme"): "OpenHCSDev/ui-theme",
        canonicalize_name("zmqruntime"): "OpenHCSDev/ZMQRuntime",
    }
)
CANONICAL_FIRST_PARTY_BRANCHES: Mapping[str, str] = MappingProxyType(
    {
        "OpenHCSDev/NominalRefactorAdvisor": "salvage/clean-core",
        "OpenHCSDev/DQDock": "salvage/clean-core",
    }
)
_LIVE_CANONICAL_BRANCH_CACHE: dict[str, str] = {}


def admitted_first_party_branches(github_repository: str) -> tuple[str, ...]:
    """Return admitted branch names in git declarations for ``github_repository``."""
    preferred = CANONICAL_FIRST_PARTY_BRANCHES.get(github_repository, "main")
    if preferred != "main":
        return (preferred, "main")
    return ("main",)


def resolve_live_canonical_branch(github_repository: str) -> str:
    """Resolve the live canonical branch on GitHub, falling back to ``main`` post-merge."""
    preferred = CANONICAL_FIRST_PARTY_BRANCHES.get(github_repository, "main")
    if preferred == "main":
        return "main"
    cached = _LIVE_CANONICAL_BRANCH_CACHE.get(github_repository)
    if cached is not None:
        return cached
    proc = subprocess.run(
        (
            "git",
            "ls-remote",
            "--exit-code",
            "--heads",
            f"https://github.com/{github_repository}.git",
            preferred,
        ),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=15,
    )
    resolved = preferred if proc.returncode == 0 else "main"
    _LIVE_CANONICAL_BRANCH_CACHE[github_repository] = resolved
    return resolved


DOWNSTREAM_SYNC_REPOSITORIES: tuple[str, ...] = (
    "OpenHCSDev/agent-comms",
    "OpenHCSDev/toad",
    "OpenHCSDev/openhcs",
    "OpenHCSDev/personal-model",
    "OpenHCSDev/DQDock",
)


def is_published_repo_input(relative_path: str) -> bool:
    """Return whether ``relative_path`` affects a published distribution artifact."""
    return relative_path in PUBLISHED_REPO_INPUT_FILES or relative_path.startswith(
        PUBLISHED_REPO_INPUT_PREFIXES
    )


def _admitted_direct_git_url(url: str, github_repository: str) -> bool:
    branches_alt = "|".join(re.escape(b) for b in admitted_first_party_branches(github_repository))
    pattern = re.compile(
        rf"^git\+https://github\.com/{re.escape(github_repository)}(?:\.git)?@(?:{branches_alt})$",
        re.IGNORECASE,
    )
    return bool(pattern.fullmatch(url.strip()))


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

    @property
    def is_published_floor_target(self) -> bool:
        return (
            not self.requirement.url
            and not self.section.startswith("dependency-groups.")
            and self.section != "tool.uv.override-dependencies"
        )

    def _formatted_marker(self) -> str:
        req = self.requirement
        if ";" in self.raw:
            raw_marker = self.raw.split(";", 1)[1].strip().replace('"', "'")
            return f"; {raw_marker}"
        if req.marker:
            return "; " + str(req.marker).replace('"', "'")
        return ""

    def format_unpinned(self) -> str:
        """Format this requirement without any manual version specifier."""
        req = self.requirement
        extras = f"[{','.join(sorted(req.extras))}]" if req.extras else ""
        marker = self._formatted_marker()
        if req.url:
            return f"{req.name}{extras} @ {req.url}{marker}"
        return f"{req.name}{extras}{marker}"

    def format_open_floor(self, target_version: Version) -> str:
        """Format this requirement as an open ``>=target_version`` lower bound for wheel metadata."""
        req = self.requirement
        extras = f"[{','.join(sorted(req.extras))}]" if req.extras else ""
        marker = self._formatted_marker()
        return f"{req.name}{extras}>={target_version}{marker}"

    def record_git_pin_violation(self, github_repository: str, errors: list[str]) -> None:
        """Append a violation message if this git-committed requirement manually pins versions or refs."""
        req = self.requirement
        if len(req.specifier) > 0:
            errors.append(
                f"{self.section}: {self.raw!r} manually specifies version {str(req.specifier)!r} "
                f"on OpenHCSDev package {self.canonical_name} ({github_repository}); "
                f"declare unpinned {self.format_unpinned()!r} instead "
                "(CI tests against live origin/main and release-ops stamps PyPI floors automatically at publish time)."
            )
            return
        url_val = req.url or ""
        if url_val and not _admitted_direct_git_url(url_val, github_repository):
            errors.append(
                f"{self.section}: {self.raw!r} pins non-@main URL {url_val!r} "
                f"for {self.canonical_name} ({github_repository}); use bare {req.name!r} or @main."
            )


class UpstreamFirstPartyStatus(ABC):
    """Nominal audit outcome of an upstream OpenHCSDev package's PyPI vs GitHub ``main`` state."""

    @abstractmethod
    def record_release_audit(
        self,
        declared: DeclaredFirstPartyRequirement,
        errors: list[str],
    ) -> None:
        """Append any upstream-unreleased-main violations to ``errors``."""

    @abstractmethod
    def require_synced_version(self, package_name: str) -> Version:
        """Return the synced latest PyPI version or raise ``RuntimeError`` when upstream drifted."""

    @property
    def needs_upstream_release(self) -> bool:
        return False


@dataclass(frozen=True, slots=True)
class SyncedUpstreamFirstPartyStatus(UpstreamFirstPartyStatus):
    """Upstream ``main`` has zero unreleased package changes past ``latest_version`` on PyPI."""

    latest_version: Version
    github_repository: str

    def record_release_audit(
        self,
        declared: DeclaredFirstPartyRequirement,
        errors: list[str],
    ) -> None:
        del declared, errors

    def require_synced_version(self, package_name: str) -> Version:
        del package_name
        return self.latest_version


@dataclass(frozen=True, slots=True)
class DriftedUpstreamMainStatus(UpstreamFirstPartyStatus):
    """Upstream ``main`` has unreleased published-input commits past ``latest_version`` on PyPI."""

    latest_version: Version
    github_repository: str
    changed_inputs: tuple[str, ...]

    @property
    def needs_upstream_release(self) -> bool:
        return True

    def _drift_message(self, package_label: str) -> str:
        joined = ", ".join(self.changed_inputs[:8])
        return (
            f"{package_label} ({self.github_repository}) has unreleased main commits past "
            f"PyPI v{self.latest_version} touching {joined}; release {self.github_repository} "
            f"main to PyPI before publishing."
        )

    def record_release_audit(
        self,
        declared: DeclaredFirstPartyRequirement,
        errors: list[str],
    ) -> None:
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
    unpublished_on_pypi: bool = False

    @property
    def needs_upstream_release(self) -> bool:
        return self.unpublished_on_pypi

    def record_release_audit(
        self,
        declared: DeclaredFirstPartyRequirement,
        errors: list[str],
    ) -> None:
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
    if parsed.scheme != "https" or not parsed.netloc:
        raise RuntimeError(f"Expected plain https URL, got {url!r}")
    req = Request(url, headers=dict(headers))
    with urlopen(req, timeout=timeout) as resp:  # noqa: S310
        payload: bytes = resp.read()
        return payload


def _resolve_release_token(explicit_token: str = "") -> str:
    if explicit_token.strip():
        return explicit_token.strip()
    for env_key in ("RELEASE_TOKEN", "GH_RELEASE_TOKEN"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
    return ""


def _resolve_github_token(explicit_token: str = "") -> str:
    release_tok = _resolve_release_token(explicit_token)
    if release_tok:
        return release_tok
    for env_key in ("GH_TOKEN", "GITHUB_TOKEN"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
    return ""


def probe_upstream_first_party_status(
    package: NormalizedName,
    github_repository: str,
    *,
    github_token: str = "",
    url_reader: Callable[[str, Mapping[str, str], float], bytes] = _read_https_bytes,
) -> UpstreamFirstPartyStatus:
    """Compare PyPI's latest stable release of ``package`` against ``github_repository`` ``main``."""
    pypi_url = f"{PYPI_JSON_BASE_URL}/{quote(str(package), safe='')}/json"
    try:
        pypi_raw = url_reader(
            pypi_url,
            {"Accept": "application/json", "User-Agent": "openhcsdev-release-ops"},
            30.0,
        ).decode("utf-8")
        pypi_doc = BoundaryMap.from_json(pypi_raw, context=f"PyPI {package}")
        latest_raw = pypi_doc.require_map("info").require_str("version")
        latest_version = Version(latest_raw)
    except HTTPError as exc:
        if exc.code == 404:
            return UnavailableUpstreamStatus(
                github_repository,
                f"{package} is not published on PyPI yet; release {github_repository} main first.",
                unpublished_on_pypi=True,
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

    canonical_branch = resolve_live_canonical_branch(github_repository)
    compare_url = (
        f"{GITHUB_API_REPOS_BASE_URL}/{github_repository}/compare/"
        f"{quote(f'v{latest_version}', safe='')}...{quote(canonical_branch, safe='/')}"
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
                unpublished_on_pypi=True,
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


def _own_package_key(doc: BoundaryMap) -> str:
    raw_own_name = doc.submap_or_empty("project").optional_str("name")
    return str(canonicalize_name(raw_own_name)) if raw_own_name else ""


def collect_declared_first_party_requirements(
    pyproject_path: Path,
    *,
    repositories: Mapping[NormalizedName, str] = FIRST_PARTY_REPOSITORIES,
) -> tuple[DeclaredFirstPartyRequirement, ...]:
    """Extract all OpenHCSDev first-party requirement entries declared in ``pyproject_path``."""
    doc = BoundaryMap.from_toml(pyproject_path)
    own_key = _own_package_key(doc)

    project_map = doc.submap_or_empty("project")
    opt_map = project_map.submap_or_empty("optional-dependencies")
    build_map = doc.submap_or_empty("build-system")
    groups_map = doc.submap_or_empty("dependency-groups")
    uv_map = doc.submap_or_empty("tool").submap_or_empty("uv")

    raw_sections: list[tuple[str, tuple[str, ...]]] = [
        ("project.dependencies", project_map.optional_str_tuple("dependencies")),
        *(
            (f"project.optional-dependencies.{extra_name}", opt_map.optional_str_tuple(extra_name))
            for extra_name in opt_map.keys()
        ),
        ("build-system.requires", build_map.optional_str_tuple("requires")),
        *(
            (f"dependency-groups.{group_name}", groups_map.optional_string_elements(group_name))
            for group_name in groups_map.keys()
        ),
        ("tool.uv.override-dependencies", uv_map.optional_str_tuple("override-dependencies")),
    ]

    collected: list[DeclaredFirstPartyRequirement] = []
    for section_label, entries in raw_sections:
        for raw_entry in entries:
            parsed = Requirement(raw_entry)
            pkg_key = canonicalize_name(parsed.name)
            if str(pkg_key) != own_key and pkg_key in repositories:
                collected.append(DeclaredFirstPartyRequirement(section=section_label, raw=raw_entry))
    return tuple(collected)


def _audit_uv_sources(
    doc: BoundaryMap,
    *,
    own_key: str,
    repositories: Mapping[NormalizedName, str],
    errors: list[str],
) -> None:
    sources_map = doc.submap_or_empty("tool").submap_or_empty("uv").submap_or_empty("sources")
    for raw_pkg, entry in sources_map.entries_as_maps():
        pkg_key = canonicalize_name(raw_pkg)
        if str(pkg_key) == own_key or pkg_key not in repositories:
            continue
        for forbidden_key in ("rev", "tag", "version"):
            pinned_val = entry.optional_str(forbidden_key)
            if pinned_val:
                errors.append(
                    f"tool.uv.sources.{raw_pkg}: manual {forbidden_key}={pinned_val!r} pin is forbidden "
                    f"for OpenHCSDev package {pkg_key}; use branch = 'main'."
                )
        git_url = entry.optional_str("git")
        branch = entry.optional_str("branch")
        admitted_branches = admitted_first_party_branches(repositories[pkg_key])
        if git_url and branch not in admitted_branches:
            expected_msg = (
                f"branch = {admitted_branches[0]!r}"
                if len(admitted_branches) == 1
                else f"branch in {admitted_branches!r}"
            )
            errors.append(
                f"tool.uv.sources.{raw_pkg}: git source for OpenHCSDev package {pkg_key} "
                f"must specify {expected_msg} (got branch={branch!r})."
            )


def check_first_party_dependencies(
    pyproject_path: Path,
    *,
    repositories: Mapping[NormalizedName, str] = FIRST_PARTY_REPOSITORIES,
    verify_upstream_release: bool = False,
    upstream_probe: Callable[
        [NormalizedName, str], UpstreamFirstPartyStatus
    ] = probe_upstream_first_party_status,
) -> tuple[str, ...]:
    """Enforce zero manual OpenHCSDev version/SHA pins in ``pyproject_path`` (and optional upstream PyPI sync)."""
    doc = BoundaryMap.from_toml(pyproject_path)
    own_key = _own_package_key(doc)
    declared_reqs = collect_declared_first_party_requirements(
        pyproject_path,
        repositories=repositories,
    )
    errors: list[str] = []
    for req in declared_reqs:
        req.record_git_pin_violation(repositories[req.canonical_name], errors)
    _audit_uv_sources(doc, own_key=own_key, repositories=repositories, errors=errors)

    if verify_upstream_release and declared_reqs:
        statuses: dict[NormalizedName, UpstreamFirstPartyStatus] = {}
        for req in declared_reqs:
            if req.canonical_name not in statuses:
                statuses[req.canonical_name] = upstream_probe(
                    req.canonical_name,
                    repositories[req.canonical_name],
                )
            statuses[req.canonical_name].record_release_audit(req, errors)

    return tuple(errors)


def _replace_quoted_requirement(text: str, old_value: str, new_value: str, path: Path) -> str:
    for quote_char in ('"', "'"):
        old_token = f"{quote_char}{old_value}{quote_char}"
        if old_token in text:
            return text.replace(old_token, f"{quote_char}{new_value}{quote_char}", 1)
    raise RuntimeError(f"Could not locate quoted requirement {old_value!r} in {path}")


def unpin_first_party_dependencies(
    pyproject_path: Path,
    *,
    repositories: Mapping[NormalizedName, str] = FIRST_PARTY_REPOSITORIES,
) -> tuple[str, ...]:
    """Strip all manual version specifiers from OpenHCSDev first-party requirements in ``pyproject_path``."""
    declared_reqs = collect_declared_first_party_requirements(
        pyproject_path,
        repositories=repositories,
    )
    if not declared_reqs:
        return ()

    original_text = pyproject_path.read_text(encoding="utf-8")
    updated_text = original_text
    changes: list[str] = []

    for req in declared_reqs:
        candidate_literal = req.raw
        rewritten = req.format_unpinned()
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


def first_party_main_override_lines(
    pyproject_path: Path = Path("pyproject.toml"),
    *,
    excluded_packages: Collection[NormalizedName] = (),
    repositories: Mapping[NormalizedName, str] = FIRST_PARTY_REPOSITORIES,
) -> tuple[str, ...]:
    """Render uv ``--override`` lines pointing OpenHCSDev packages (preserving declared extras) to ``@main``."""
    excluded: set[NormalizedName] = {canonicalize_name(p) for p in excluded_packages}
    extras_by_pkg: dict[NormalizedName, set[str]] = {}
    if pyproject_path.is_file():
        doc = BoundaryMap.from_toml(pyproject_path)
        own_key = _own_package_key(doc)
        if own_key:
            excluded.add(canonicalize_name(own_key))
        for declared in collect_declared_first_party_requirements(
            pyproject_path,
            repositories=repositories,
        ):
            if declared.requirement.extras:
                extras_by_pkg.setdefault(declared.canonical_name, set()).update(
                    declared.requirement.extras
                )

    lines: list[str] = []
    for pkg in sorted(repositories):
        if pkg in excluded or pkg == canonicalize_name("release-ops"):
            continue
        repo = repositories[pkg]
        pkg_extras = sorted(extras_by_pkg.get(pkg, ()))
        extras_suffix = f"[{','.join(pkg_extras)}]" if pkg_extras else ""
        target_branch = resolve_live_canonical_branch(repo)
        lines.append(f"{pkg}{extras_suffix} @ git+https://github.com/{repo}.git@{target_branch}")
    return tuple(lines)


def stamp_first_party_release_floors(
    pyproject_path: Path,
    *,
    repositories: Mapping[NormalizedName, str] = FIRST_PARTY_REPOSITORIES,
    upstream_probe: Callable[
        [NormalizedName, str], UpstreamFirstPartyStatus
    ] = probe_upstream_first_party_status,
) -> tuple[str, ...]:
    """Rewrite OpenHCSDev dependencies in ``pyproject_path`` to ``>=<latest_pypi>`` for release wheel builds."""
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

    for req in declared_reqs:
        if not req.is_published_floor_target:
            continue
        candidate_literal = req.raw
        rewritten = req.format_open_floor(target_versions[req.canonical_name])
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


sync_first_party_dependencies = stamp_first_party_release_floors


def _auto_release_single_upstream_repo(
    package: NormalizedName,
    github_repository: str,
    release_token: str,
) -> Version:
    """Clone ``github_repository`` ``main``, bump/tag release if needed, and await PyPI publication."""
    with tempfile.TemporaryDirectory(prefix=f"auto-rel-{package}-") as td:
        clone_dir = Path(td) / "repo"
        authed_url = f"https://x-access-token:{release_token}@github.com/{github_repository}.git"
        subprocess.run(
            ("git", "clone", "--quiet", "--branch", "main", authed_url, str(clone_dir)),
            check=True,
        )
        subprocess.run(("git", "-C", str(clone_dir), "config", "user.name", "openhcs-release-bot"), check=True)
        subprocess.run(("git", "-C", str(clone_dir), "config", "user.email", "actions@github.com"), check=True)
        up_pyproject = clone_dir / "pyproject.toml"
        unpin_first_party_dependencies(up_pyproject)
        candidate = read_release_candidate(up_pyproject)
        tag_probe = subprocess.run(
            ("git", "-C", str(clone_dir), "rev-parse", "--verify", "--quiet", f"refs/tags/v{candidate.version}"),
            capture_output=True,
            text=True,
            check=False,
        )
        target_version = (
            next_patch_version(candidate.version)
            if tag_probe.returncode == 0
            else candidate.version
        )
        if target_version != candidate.version:
            write_package_version(up_pyproject, target_version)
        status_out = subprocess.run(
            ("git", "-C", str(clone_dir), "status", "--porcelain"),
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        if status_out:
            subprocess.run(("git", "-C", str(clone_dir), "add", "-A"), check=True)
            subprocess.run(
                ("git", "-C", str(clone_dir), "commit", "-m", f"chore(release): prepare v{target_version}"),
                check=True,
            )
            subprocess.run(("git", "-C", str(clone_dir), "push", "origin", "HEAD:main"), check=True)

        head_sha = subprocess.run(
            ("git", "-C", str(clone_dir), "rev-parse", "HEAD"),
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        prior_gh_token = os.environ.get("GH_TOKEN", "")
        os.environ["GH_TOKEN"] = release_token
        try:
            ReleaseCommit.from_sha(head_sha).successful_workflow_runs(
                github_repository,
                ("CI",),
                ReleaseCommandRunner(clone_dir),
                wait_seconds=900.0,
            )
        finally:
            if prior_gh_token:
                os.environ["GH_TOKEN"] = prior_gh_token
            else:
                os.environ.pop("GH_TOKEN", None)
        tag_name = f"v{target_version}"
        subprocess.run(
            ("git", "-C", str(clone_dir), "tag", "-a", tag_name, head_sha, "-m", f"Release {tag_name}"),
            check=True,
        )
        subprocess.run(("git", "-C", str(clone_dir), "push", "origin", f"refs/tags/{tag_name}"), check=True)
        probe = wait_for_release(
            str(package),
            str(target_version),
            timeout_seconds=900.0,
            poll_interval_seconds=10.0,
        )
        probe.require_wheel_url(
            f"PyPI publication did not complete for {package}=={target_version}"
        )
        return target_version


def ensure_upstream_first_party_released(
    pyproject_path: Path,
    *,
    repositories: Mapping[NormalizedName, str] = FIRST_PARTY_REPOSITORIES,
    release_token: str = "",
    upstream_probe: Callable[
        [NormalizedName, str], UpstreamFirstPartyStatus
    ] = probe_upstream_first_party_status,
) -> dict[NormalizedName, Version]:
    """Verify (and auto-release when ``release_token`` is set) all upstream OpenHCSDev ``main`` heads."""
    resolved_release_token = _resolve_release_token(release_token)
    declared_reqs = collect_declared_first_party_requirements(
        pyproject_path,
        repositories=repositories,
    )
    verified: dict[NormalizedName, Version] = {}
    for req in declared_reqs:
        if not req.is_published_floor_target:
            continue
        pkg = req.canonical_name
        if pkg in verified:
            continue
        repo = repositories[pkg]
        status = upstream_probe(pkg, repo)
        if status.needs_upstream_release and resolved_release_token:
            verified[pkg] = _auto_release_single_upstream_repo(pkg, repo, resolved_release_token)
        else:
            verified[pkg] = status.require_synced_version(str(pkg))
    return verified


def _verify_built_wheel_first_party_floors(
    dist_dir: Path,
    expected_floors: Mapping[NormalizedName, Version],
) -> None:
    if not expected_floors:
        return
    wheels = sorted(dist_dir.glob("*.whl"))
    if not wheels:
        raise RuntimeError(f"No wheel built in {dist_dir}")
    for wheel_path in wheels:
        with ZipFile(wheel_path) as zf:
            meta_names = [n for n in zf.namelist() if n.endswith(".dist-info/METADATA")]
            if len(meta_names) != 1:
                raise RuntimeError(f"Expected one METADATA file in {wheel_path.name}")
            msg = email.message_from_bytes(zf.read(meta_names[0]))
            raw_reqs = msg.get_all("Requires-Dist") or []
            for raw_req in raw_reqs:
                parsed = Requirement(raw_req)
                pkg = canonicalize_name(parsed.name)
                if pkg in expected_floors:
                    expected_spec = f">={expected_floors[pkg]}"
                    if expected_spec not in str(parsed.specifier):
                        raise RuntimeError(
                            f"Built wheel {wheel_path.name} Requires-Dist {raw_req!r} "
                            f"is missing stamped floor {expected_spec}"
                        )


def _default_distribution_builder(src_root: Path, target_dist: Path) -> None:
    subprocess.run(
        (sys.executable, "-m", "build", "--outdir", str(target_dist)),
        cwd=src_root,
        check=True,
    )


def build_release_distributions(
    repo_root: Path,
    *,
    dist_directory: Path = Path(),
    auto_release_upstream: bool = True,
    release_token: str = "",
    repositories: Mapping[NormalizedName, str] = FIRST_PARTY_REPOSITORIES,
    upstream_probe: Callable[
        [NormalizedName, str], UpstreamFirstPartyStatus
    ] = probe_upstream_first_party_status,
    builder: Callable[[Path, Path], None] = _default_distribution_builder,
) -> tuple[str, ...]:
    """Ephemerally stamp verified ``>=<latest_main>`` floors, build sdist + wheel, and restore ``pyproject.toml``."""
    resolved_root = repo_root.resolve()
    pyproject_path = resolved_root / "pyproject.toml"
    out_dir = dist_directory.resolve() if dist_directory != Path() else (resolved_root / "dist")

    pin_violations = check_first_party_dependencies(
        pyproject_path,
        repositories=repositories,
    )
    if pin_violations:
        raise RuntimeError("\n".join(pin_violations))

    verified_floors = ensure_upstream_first_party_released(
        pyproject_path,
        repositories=repositories,
        release_token=release_token if auto_release_upstream else "",
        upstream_probe=upstream_probe,
    )

    original_text = pyproject_path.read_text(encoding="utf-8")
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        stamped = stamp_first_party_release_floors(
            pyproject_path,
            repositories=repositories,
            upstream_probe=lambda pkg, repo: SyncedUpstreamFirstPartyStatus(
                verified_floors[pkg],
                repo,
            ),
        )
        builder(resolved_root, out_dir)
    finally:
        pyproject_path.write_text(original_text, encoding="utf-8")

    _verify_built_wheel_first_party_floors(out_dir, verified_floors)
    return stamped


def dispatch_downstream_first_party_sync(
    *,
    source_package: str = "",
    release_tag: str = "",
    downstream_repositories: Collection[str] = DOWNSTREAM_SYNC_REPOSITORIES,
    release_token: str = "",
) -> tuple[str, ...]:
    """Emit ``repository_dispatch`` (``first-party-main-updated``) to downstream repos when ``RELEASE_TOKEN`` is set."""
    token = _resolve_release_token(release_token)
    if not token:
        return ()
    payload = json.dumps(
        {
            "event_type": "first-party-main-updated",
            "client_payload": {
                "package": source_package,
                "release_tag": release_tag,
            },
        }
    ).encode("utf-8")
    dispatched: list[str] = []
    for target_repo in downstream_repositories:
        url = f"{GITHUB_API_REPOS_BASE_URL}/{target_repo}/dispatches"
        req = Request(
            url,
            data=payload,
            method="POST",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "User-Agent": "openhcsdev-release-ops",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urlopen(req, timeout=20.0):  # noqa: S310
                dispatched.append(target_repo)
        except HTTPError:
            continue
    return tuple(dispatched)
