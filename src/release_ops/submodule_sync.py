"""Topologically synchronize first-party ``external/*`` submodules and publish dirty releases."""

from __future__ import annotations

import ast
import re
import subprocess
import tomllib
from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import NormalizedName, canonicalize_name
from packaging.version import Version

from release_ops.boundary import BoundaryMap
from release_ops.pypi import (
    CandidateRequirementCompatibility,
    PyPIReleaseProbe,
    ReleaseCandidate,
    discover_local_projects,
    read_project_metadata,
    read_release_candidate,
    validate_local_floors,
    wait_for_release,
)
from release_ops.versioning import VERSION_ASSIGNMENT_RE, discover_project_identity

PUBLISHED_INPUT_PATHS = ("pyproject.toml", "src")
PYTHON_RELEASE_PROBES = ("3.10.0", "3.11.0", "3.12.0", "3.13.0", "3.14.0")
QUOTED_LITERAL_PATTERN = re.compile(r"""(?P<quote>["'])(?P<value>[^"\\\n]+)(?P=quote)""")


def _run_git(repo_path: Path, *arguments: str) -> str:
    result = subprocess.run(
        ("git", "-C", str(repo_path), *arguments),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "git command failed").strip()
        raise RuntimeError(f"git -C {repo_path} {' '.join(arguments)} failed: {detail}")
    return result.stdout.strip()


def _tag_exists(repo_path: Path, tag_name: str) -> bool:
    probe = subprocess.run(
        ("git", "-C", str(repo_path), "rev-parse", "--verify", "--quiet", f"refs/tags/{tag_name}"),
        capture_output=True,
        text=True,
        check=False,
    )
    return probe.returncode == 0


def _published_inputs_changed_since_tag(
    repo_path: Path,
    tag_name: str,
    target_ref: str,
) -> tuple[str, ...]:
    diff = subprocess.run(
        ("git", "-C", str(repo_path), "diff", "--name-only", tag_name, target_ref, "--", *PUBLISHED_INPUT_PATHS),
        capture_output=True,
        text=True,
        check=False,
    )
    if diff.returncode != 0:
        detail = (diff.stderr or diff.stdout or "git diff failed").strip()
        raise RuntimeError(
            f"Could not diff {repo_path} between {tag_name} and {target_ref}: {detail}"
        )
    return tuple(line for line in diff.stdout.splitlines() if line)


def _read_requires_python(pyproject_path: Path) -> SpecifierSet:
    doc = BoundaryMap.from_toml(pyproject_path)
    raw_spec = doc.require_map("project").optional_str("requires-python")
    return SpecifierSet(raw_spec.strip()) if raw_spec.strip() else SpecifierSet("")


def validate_requires_python_compatibility(repo_root: Path) -> tuple[str, ...]:
    """Ensure no dependency narrows ``requires-python`` past any downstream consumer."""
    candidates = discover_local_projects(repo_root)
    specs_by_name: dict[NormalizedName, tuple[str, SpecifierSet]] = {
        candidate.canonical_name: (
            candidate.name,
            _read_requires_python(candidate.path),
        )
        for candidate in candidates
    }
    errors: list[str] = []

    def _check_consumer(
        consumer_label: str,
        consumer_spec: SpecifierSet,
        dependencies: Sequence[Requirement],
    ) -> None:
        for requirement in dependencies:
            dep_key = canonicalize_name(requirement.name)
            if dep_key not in specs_by_name:
                continue
            dep_label, dep_spec = specs_by_name[dep_key]
            unsupported = [
                probe
                for probe in PYTHON_RELEASE_PROBES
                if consumer_spec.contains(probe) and not dep_spec.contains(probe)
            ]
            if unsupported:
                errors.append(
                    f"{consumer_label} (requires-python '{consumer_spec}') supports Python "
                    f"{', '.join(unsupported)}, which {dep_label} (requires-python '{dep_spec}') rejects."
                )

    for candidate in candidates:
        _, spec = specs_by_name[candidate.canonical_name]
        _check_consumer(candidate.name, spec, candidate.dependencies)

    root_pyproject = repo_root / "pyproject.toml"
    root_meta = read_project_metadata(root_pyproject)
    _check_consumer(
        root_meta.name,
        _read_requires_python(root_pyproject),
        root_meta.dependencies,
    )
    return tuple(errors)


def _refresh_tracked_uv_lock_if_present(repo_path: Path) -> None:
    if not (repo_path / "uv.lock").is_file():
        return
    tracked = subprocess.run(
        ("git", "-C", str(repo_path), "ls-files", "--error-unmatch", "uv.lock"),
        capture_output=True,
        text=True,
        check=False,
    )
    if tracked.returncode != 0:
        return
    lock_run = subprocess.run(
        ("uv", "lock", "--no-python-downloads"),
        cwd=str(repo_path),
        capture_output=True,
        text=True,
        check=False,
    )
    if lock_run.returncode != 0:
        detail = (lock_run.stderr or lock_run.stdout or "uv lock failed").strip()
        raise RuntimeError(f"uv lock refresh failed in {repo_path}: {detail}")


def next_patch_version(version: Version) -> Version:
    return Version(f"{version.major}.{version.minor}.{version.micro + 1}")


def rewrite_requirement_floor(
    declared_requirement: str,
    target_versions: Mapping[NormalizedName, Version],
    *,
    tighten_existing_compatible: bool,
) -> str:
    """Raise a first-party requirement's lower bound while preserving caps, extras, and markers."""
    requirement = Requirement(declared_requirement)
    dep_key = canonicalize_name(requirement.name)
    if dep_key not in target_versions:
        return declared_requirement
    target_version = target_versions[dep_key]

    candidate = ReleaseCandidate(
        name=requirement.name,
        version=target_version,
        dependencies=(),
        path=Path("pyproject.toml"),
    )
    compatibility = CandidateRequirementCompatibility(requirement, candidate)
    if tighten_existing_compatible:
        if compatibility.accepts_candidate and compatibility.requires_candidate_floor:
            return declared_requirement
    elif compatibility.accepts_candidate:
        return declared_requirement

    zero_probe = Version("0.0.0dev0")
    infinity_probe = Version("999999.0.0")
    kept_clauses: list[str] = []
    for specifier in requirement.specifier:
        clause_set = SpecifierSet(str(specifier))
        if not clause_set.contains(zero_probe, prereleases=True):
            continue
        if clause_set.contains(infinity_probe, prereleases=True) or clause_set.contains(
            target_version,
            prereleases=True,
        ):
            kept_clauses.append(str(specifier))
        else:
            kept_clauses.append(f"<{compatibility.breaking_release_boundary}")

    all_clauses = [f">={target_version}", *sorted(kept_clauses)]
    extras = f"[{','.join(sorted(requirement.extras))}]" if requirement.extras else ""
    marker = f"; {requirement.marker}" if requirement.marker else ""
    return f"{requirement.name}{extras}{','.join(all_clauses)}{marker}"


def _replace_quoted_literal(text: str, old_value: str, new_value: str, path: Path) -> str:
    for quote in ('"', "'"):
        old_token = f"{quote}{old_value}{quote}"
        if old_token in text:
            return text.replace(old_token, f"{quote}{new_value}{quote}", 1)
    raise RuntimeError(f"Could not locate quoted requirement {old_value!r} in {path}")


def _iter_declared_requirement_literals(
    text: str,
    own_name: NormalizedName,
    target_versions: Mapping[NormalizedName, Version],
) -> tuple[str, ...]:
    literals: list[str] = []
    for match in QUOTED_LITERAL_PATTERN.finditer(text):
        candidate_literal = match.group("value")
        try:
            parsed_req = Requirement(candidate_literal)
        except ValueError:
            continue
        req_name = canonicalize_name(parsed_req.name)
        if req_name == own_name or req_name not in target_versions:
            continue
        if parsed_req.specifier or parsed_req.extras:
            literals.append(candidate_literal)
    return tuple(dict.fromkeys(literals))


def raise_first_party_floors(
    pyproject_path: Path,
    target_versions: Mapping[NormalizedName, Version],
    *,
    tighten_existing_compatible: bool,
) -> bool:
    """Update PEP 621 and build-system first-party dependency floors in place."""
    text = pyproject_path.read_text(encoding="utf-8")
    own_name = read_project_metadata(pyproject_path).canonical_name
    updated_text = text

    for entry in _iter_declared_requirement_literals(text, own_name, target_versions):
        rewritten = rewrite_requirement_floor(
            entry,
            target_versions,
            tighten_existing_compatible=tighten_existing_compatible,
        )
        if rewritten != entry:
            updated_text = _replace_quoted_literal(
                updated_text,
                entry,
                rewritten,
                pyproject_path,
            )

    if updated_text == text:
        return False
    tomllib.loads(updated_text)
    pyproject_path.write_text(updated_text, encoding="utf-8")
    return True


def _sync_companion_dunder_file(path: Path, new_version: Version) -> bool:
    text = path.read_text(encoding="utf-8")
    updated, count = VERSION_ASSIGNMENT_RE.subn(
        rf"\g<1>{new_version}\g<3>",
        text,
        count=1,
    )
    if count == 0 or updated == text:
        return False
    ast.parse(updated, filename=str(path))
    path.write_text(updated, encoding="utf-8")
    return True


def write_package_version(pyproject_path: Path, new_version: Version) -> tuple[Path, ...]:
    """Write a package's authoritative PEP 621 or dynamic version and keep ``src/*/__init__.py`` synced."""
    project_root = pyproject_path.parent
    identity = discover_project_identity(project_root)
    touched: list[Path] = []
    if identity.version != new_version:
        identity.authority.write_version(new_version)
        touched.append(identity.authority.owning_path)

    for init_file in sorted((project_root / "src").glob("*/__init__.py")):
        if init_file.resolve() == identity.authority.owning_path.resolve():
            continue
        if _sync_companion_dunder_file(init_file, new_version):
            touched.append(init_file)

    verified = read_release_candidate(pyproject_path)
    if verified.version != new_version:
        raise RuntimeError(
            f"Version write verification failed for {pyproject_path}: "
            f"expected {new_version}, read {verified.version}"
        )
    return tuple(touched)


def topological_candidates(
    candidates: Sequence[ReleaseCandidate],
) -> tuple[ReleaseCandidate, ...]:
    """Order first-party packages so every dependency precedes its dependents."""
    by_name: dict[NormalizedName, ReleaseCandidate] = {
        candidate.canonical_name: candidate for candidate in candidates
    }
    in_degree: dict[NormalizedName, int] = {name: 0 for name in by_name}
    dependents: dict[NormalizedName, list[NormalizedName]] = {
        name: [] for name in by_name
    }

    for candidate in candidates:
        internal_deps = (
            {canonicalize_name(req.name) for req in candidate.dependencies}
            & by_name.keys()
        ) - {candidate.canonical_name}
        for dep_name in internal_deps:
            in_degree[candidate.canonical_name] += 1
            dependents[dep_name].append(candidate.canonical_name)

    ready = sorted(name for name, degree in in_degree.items() if degree == 0)
    ordered: list[ReleaseCandidate] = []
    while ready:
        current = ready.pop(0)
        ordered.append(by_name[current])
        for dependent in sorted(dependents[current]):
            in_degree[dependent] -= 1
            if in_degree[dependent] == 0:
                ready.append(dependent)
                ready.sort()

    if len(ordered) != len(by_name):
        unresolved = sorted(set(by_name) - {item.canonical_name for item in ordered})
        raise RuntimeError(
            f"Cycle detected in first-party dependency graph: {', '.join(unresolved)}"
        )
    return tuple(ordered)


@dataclass(frozen=True)
class ReleaseExecutionOptions:
    fetch: bool
    push: bool
    timeout_seconds: float
    poll_interval_seconds: float
    waiter: Callable[..., PyPIReleaseProbe]


class SubmoduleReleaseDisposition(ABC):
    """Nominal release state for one first-party submodule at ``origin/main``."""

    def target_version(self, declared_version: Version) -> Version:
        return declared_version

    @property
    @abstractmethod
    def status_label(self) -> str:
        """Return a concise machine-stable disposition label."""

    @abstractmethod
    def prepare_release_tree(
        self,
        pyproject_path: Path,
        target_version: Version,
        upstream_versions: Mapping[NormalizedName, Version],
    ) -> bool:
        """Apply any required metadata mutations before committing/tagging."""

    @abstractmethod
    def materialize_release(
        self,
        step: SubmoduleSyncStep,
        resolved_versions: Mapping[NormalizedName, Version],
        options: ReleaseExecutionOptions,
    ) -> str:
        """Materialize any commit/tag mutations and return the resulting submodule SHA."""


@dataclass(frozen=True)
class AlreadyReleasedDisposition(SubmoduleReleaseDisposition):
    @property
    def status_label(self) -> str:
        return "already_released"

    def prepare_release_tree(
        self,
        pyproject_path: Path,
        target_version: Version,
        upstream_versions: Mapping[NormalizedName, Version],
    ) -> bool:
        del pyproject_path, target_version, upstream_versions
        return False

    def materialize_release(
        self,
        step: SubmoduleSyncStep,
        resolved_versions: Mapping[NormalizedName, Version],
        options: ReleaseExecutionOptions,
    ) -> str:
        del resolved_versions, options
        return step.origin_main_sha


class _TagPublishingDisposition(SubmoduleReleaseDisposition):
    def materialize_release(
        self,
        step: SubmoduleSyncStep,
        resolved_versions: Mapping[NormalizedName, Version],
        options: ReleaseExecutionOptions,
    ) -> str:
        sub_root = step.submodule_path
        pyproject_path = sub_root / "pyproject.toml"
        base_sha = step.origin_main_sha
        if options.fetch:
            _run_git(sub_root, "fetch", "origin", "main", "--tags", "--quiet")
            base_sha = _run_git(sub_root, "rev-parse", "origin/main")
        _run_git(sub_root, "checkout", "-B", "main", base_sha, "--quiet")
        modified = self.prepare_release_tree(
            pyproject_path,
            step.planned_version,
            resolved_versions,
        )
        if modified:
            if options.push:
                _refresh_tracked_uv_lock_if_present(sub_root)
            _run_git(sub_root, "add", "-A")
            _run_git(sub_root, "commit", "-m", f"Release {step.name} {step.planned_version}")
        release_sha = _run_git(sub_root, "rev-parse", "HEAD")
        tag_name = f"v{step.planned_version}"
        if not _tag_exists(sub_root, tag_name):
            _run_git(
                sub_root,
                "tag",
                "-a",
                tag_name,
                "-m",
                f"Release {step.name} {step.planned_version}",
            )
        if options.push:
            if modified:
                _run_git(sub_root, "push", "origin", "main")
            _run_git(sub_root, "push", "origin", f"refs/tags/{tag_name}")
            probe = options.waiter(
                step.name,
                str(step.planned_version),
                timeout_seconds=options.timeout_seconds,
                poll_interval_seconds=options.poll_interval_seconds,
            )
            probe.require_wheel_url(
                f"PyPI publication did not complete for {step.name}=={step.planned_version}"
            )
        return release_sha


@dataclass(frozen=True)
class UntaggedDeclaredVersionDisposition(_TagPublishingDisposition):
    @property
    def status_label(self) -> str:
        return "tag_declared_version"

    def prepare_release_tree(
        self,
        pyproject_path: Path,
        target_version: Version,
        upstream_versions: Mapping[NormalizedName, Version],
    ) -> bool:
        del target_version
        return raise_first_party_floors(
            pyproject_path,
            upstream_versions,
            tighten_existing_compatible=True,
        )


@dataclass(frozen=True)
class PatchBumpDisposition(_TagPublishingDisposition):
    changed_paths: tuple[str, ...]

    def target_version(self, declared_version: Version) -> Version:
        return next_patch_version(declared_version)

    @property
    def status_label(self) -> str:
        return "bump_patch_and_tag"

    def prepare_release_tree(
        self,
        pyproject_path: Path,
        target_version: Version,
        upstream_versions: Mapping[NormalizedName, Version],
    ) -> bool:
        floors_changed = raise_first_party_floors(
            pyproject_path,
            upstream_versions,
            tighten_existing_compatible=True,
        )
        touched = write_package_version(pyproject_path, target_version)
        return floors_changed or bool(touched)


@dataclass(frozen=True)
class SubmoduleSyncSummaryRow:
    package: str
    submodule: str
    before_sha: str
    after_sha: str
    gitlink_changed: bool
    current_version: str
    target_version: str
    status: str


@dataclass(frozen=True)
class SubmoduleSyncStep:
    name: str
    canonical_name: NormalizedName
    submodule_path: Path
    recorded_sha: str
    origin_main_sha: str
    declared_version: Version
    planned_version: Version
    disposition: SubmoduleReleaseDisposition

    @property
    def gitlink_changed(self) -> bool:
        return self.recorded_sha != self.origin_main_sha

    def with_recorded_sha(self, recorded_sha: str) -> SubmoduleSyncStep:
        return replace(self, recorded_sha=recorded_sha)

    def with_origin_main_sha(self, origin_main_sha: str) -> SubmoduleSyncStep:
        return replace(self, origin_main_sha=origin_main_sha)

    def to_summary_row(self) -> dict[str, object]:
        row = SubmoduleSyncSummaryRow(
            package=self.name,
            submodule=self.submodule_path.name,
            before_sha=self.recorded_sha[:12],
            after_sha=self.origin_main_sha[:12],
            gitlink_changed=self.gitlink_changed,
            current_version=str(self.declared_version),
            target_version=str(self.planned_version),
            status=self.disposition.status_label,
        )
        return asdict(row)


def _select_disposition(
    candidate: ReleaseCandidate,
    origin_main_sha: str,
    planned_versions: Mapping[NormalizedName, Version],
) -> SubmoduleReleaseDisposition:
    repo_path = candidate.path.parent
    tag_name = f"v{candidate.version}"
    if not _tag_exists(repo_path, tag_name):
        return UntaggedDeclaredVersionDisposition()

    changed_paths = _published_inputs_changed_since_tag(
        repo_path,
        tag_name,
        origin_main_sha,
    )
    if changed_paths:
        return PatchBumpDisposition(changed_paths=changed_paths)

    for requirement in candidate.dependencies:
        dep_key = canonicalize_name(requirement.name)
        if dep_key not in planned_versions:
            continue
        dep_candidate = ReleaseCandidate(
            name=requirement.name,
            version=planned_versions[dep_key],
            dependencies=(),
            path=candidate.path,
        )
        if not CandidateRequirementCompatibility(requirement, dep_candidate).accepts_candidate:
            return PatchBumpDisposition(changed_paths=("pyproject.toml",))

    return AlreadyReleasedDisposition()


def _is_selected(
    canonical_name: NormalizedName,
    selected_names: Collection[NormalizedName],
) -> bool:
    return not selected_names or canonical_name in selected_names


def fetch_submodules_origin_main(
    repo_root: Path,
    *,
    selected_names: Collection[NormalizedName] = (),
) -> None:
    for pyproject_path in sorted((repo_root / "external").glob("*/pyproject.toml")):
        candidate = read_release_candidate(pyproject_path)
        if _is_selected(candidate.canonical_name, selected_names):
            _run_git(pyproject_path.parent, "fetch", "origin", "main", "--tags", "--quiet")


def sync_submodules_to_origin_main(
    repo_root: Path,
    *,
    fetch: bool = True,
    selected_names: Collection[NormalizedName] = (),
) -> tuple[SubmoduleSyncStep, ...]:
    if fetch:
        fetch_submodules_origin_main(repo_root, selected_names=selected_names)

    recorded_shas: dict[Path, str] = {}
    for pyproject_path in sorted((repo_root / "external").glob("*/pyproject.toml")):
        candidate = read_release_candidate(pyproject_path)
        sub_root = pyproject_path.parent
        recorded_shas[sub_root] = _run_git(sub_root, "rev-parse", "HEAD")
        if _is_selected(candidate.canonical_name, selected_names):
            _run_git(sub_root, "checkout", "--detach", "origin/main", "--quiet")

    ordered = topological_candidates(discover_local_projects(repo_root))
    planned_versions: dict[NormalizedName, Version] = {}
    steps: list[SubmoduleSyncStep] = []

    for candidate in ordered:
        sub_root = candidate.path.parent
        if not _is_selected(candidate.canonical_name, selected_names):
            origin_sha = recorded_shas[sub_root]
            disposition: SubmoduleReleaseDisposition = AlreadyReleasedDisposition()
        else:
            origin_sha = _run_git(sub_root, "rev-parse", "origin/main")
            disposition = _select_disposition(candidate, origin_sha, planned_versions)

        target_version = disposition.target_version(candidate.version)
        planned_versions[candidate.canonical_name] = target_version
        steps.append(
            SubmoduleSyncStep(
                name=candidate.name,
                canonical_name=candidate.canonical_name,
                submodule_path=sub_root,
                recorded_sha=recorded_shas[sub_root],
                origin_main_sha=origin_sha,
                declared_version=candidate.version,
                planned_version=target_version,
                disposition=disposition,
            )
        )
    return tuple(steps)


def plan_origin_main_sync(
    repo_root: Path,
    *,
    fetch: bool = True,
    selected_names: Collection[NormalizedName] = (),
) -> tuple[SubmoduleSyncStep, ...]:
    if fetch:
        fetch_submodules_origin_main(repo_root, selected_names=selected_names)

    original_shas = {
        pyproject_path.parent: _run_git(pyproject_path.parent, "rev-parse", "HEAD")
        for pyproject_path in sorted((repo_root / "external").glob("*/pyproject.toml"))
    }
    try:
        steps = sync_submodules_to_origin_main(
            repo_root,
            fetch=False,
            selected_names=selected_names,
        )
    finally:
        for sub_root, original_sha in original_shas.items():
            _run_git(sub_root, "checkout", "--detach", original_sha, "--quiet")

    return tuple(
        step.with_recorded_sha(original_shas[step.submodule_path]) for step in steps
    )


def execute_topological_releases(
    repo_root: Path,
    *,
    fetch: bool = True,
    push: bool = False,
    timeout_seconds: float = 600.0,
    poll_interval_seconds: float = 5.0,
    selected_names: Collection[NormalizedName] = (),
    waiter: Callable[..., PyPIReleaseProbe] = wait_for_release,
) -> tuple[SubmoduleSyncStep, ...]:
    steps = sync_submodules_to_origin_main(
        repo_root,
        fetch=fetch,
        selected_names=selected_names,
    )
    py_compat_errors = validate_requires_python_compatibility(repo_root)
    if py_compat_errors:
        raise RuntimeError(
            "Cross-package requires-python incompatibility detected before release:\n"
            + "\n".join(py_compat_errors)
        )

    options = ReleaseExecutionOptions(
        fetch=fetch,
        push=push,
        timeout_seconds=timeout_seconds,
        poll_interval_seconds=poll_interval_seconds,
        waiter=waiter,
    )
    resolved_versions: dict[NormalizedName, Version] = {}
    completed: list[SubmoduleSyncStep] = []

    for step in steps:
        release_sha = step.disposition.materialize_release(
            step,
            resolved_versions,
            options,
        )
        resolved_versions[step.canonical_name] = step.planned_version
        completed.append(step.with_origin_main_sha(release_sha))

    raise_first_party_floors(
        repo_root / "pyproject.toml",
        resolved_versions,
        tighten_existing_compatible=True,
    )
    if not selected_names:
        validation_errors = validate_local_floors(repo_root, require_external=True)
        if validation_errors:
            raise RuntimeError(
                "Post-release floor validation failed:\n" + "\n".join(validation_errors)
            )
    return tuple(completed)


def parse_selected_packages(raw_packages: str) -> frozenset[NormalizedName]:
    return frozenset(
        canonicalize_name(token.strip())
        for token in raw_packages.split(",")
        if token.strip()
    )
