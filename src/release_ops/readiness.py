"""Exact-commit CI workflow evidence, annotated tag validation, and ancestor baseline resolution."""

from __future__ import annotations

import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError
from urllib.parse import quote, urlparse
from urllib.request import urlopen

from packaging.version import Version

from release_ops.audit.wheel_deployment import validate_wheel_deployment
from release_ops.boundary import (
    BoundaryDecodeError,
    BoundaryMap,
    decode_json_map_tuple,
    decode_json_str_tuple,
)
from release_ops.pypi import (
    PYPI_JSON_BASE_URL,
    discover_local_projects,
    validate_local_floors,
    wait_for_published_candidates,
)
from release_ops.versioning import ProjectIdentity, discover_project_identity


class ReleaseReadinessError(RuntimeError):
    """Raised when release readiness cannot be proven."""


@dataclass(frozen=True)
class ReleaseCommandRunner:
    repository_root: Path

    def run(self, *command: str) -> str:
        try:
            result = subprocess.run(
                command,
                cwd=self.repository_root,
                capture_output=True,
                text=True,
                check=True,
            )
        except FileNotFoundError as exc:
            raise ReleaseReadinessError(
                f"Required command is unavailable: {command[0]}"
            ) from exc
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or str(exc)).strip()
            raise ReleaseReadinessError(
                f"Command failed ({' '.join(command)}): {detail}"
            ) from exc
        return result.stdout.rstrip()


@dataclass(frozen=True)
class ReleaseCommit:
    sha: str

    @classmethod
    def from_sha(cls, sha: str) -> ReleaseCommit:
        if re.fullmatch(r"[0-9a-f]{40}", sha) is None:
            raise ReleaseReadinessError(f"Invalid release commit SHA: {sha!r}")
        return cls(sha=sha)

    def successful_workflow_runs(
        self,
        repository: str,
        workflows: Sequence[str],
        command_runner: ReleaseCommandRunner,
        *,
        wait_seconds: float = 0.0,
    ) -> tuple[str, ...]:
        if re.fullmatch(r"[^/]+/[^/]+", repository) is None:
            raise ReleaseReadinessError(
                f"Invalid GitHub repository identity: {repository!r}"
            )
        return tuple(
            WorkflowGate(workflow).successful_run(
                repository,
                self,
                command_runner,
                wait_seconds=wait_seconds,
            )
            for workflow in workflows
        )


@dataclass(frozen=True)
class GitHubWorkflowRun:
    commit: ReleaseCommit
    status: str
    conclusion: str | None
    url: str

    @classmethod
    def from_boundary(cls, record: BoundaryMap) -> GitHubWorkflowRun:
        try:
            return cls(
                commit=ReleaseCommit.from_sha(record.require_str("headSha")),
                status=record.require_str("status"),
                conclusion=record.nullable_str("conclusion"),
                url=record.require_str("url"),
            )
        except BoundaryDecodeError as exc:
            raise ReleaseReadinessError("Malformed GitHub workflow run evidence.") from exc

    @classmethod
    def from_payload(cls, record: object) -> GitHubWorkflowRun:
        try:
            return cls.from_boundary(BoundaryMap.from_raw(record, context="workflow_run"))
        except BoundaryDecodeError as exc:
            raise ReleaseReadinessError("Malformed GitHub workflow run evidence.") from exc

    def proves_success(self, commit: ReleaseCommit) -> bool:
        if self.commit != commit:
            return False
        return self.status == "completed" and self.conclusion == "success"

    def is_in_flight(self, commit: ReleaseCommit) -> bool:
        return self.commit == commit and self.status != "completed"


@dataclass(frozen=True)
class WorkflowGate:
    workflow: str

    def _fetch_runs(
        self,
        repository: str,
        commit: ReleaseCommit,
        command_runner: ReleaseCommandRunner,
    ) -> tuple[GitHubWorkflowRun, ...]:
        output = command_runner.run(
            "gh",
            "run",
            "list",
            "--repo",
            repository,
            "--commit",
            commit.sha,
            "--workflow",
            self.workflow,
            "--limit",
            "10",
            "--json",
            "headSha,status,conclusion,url",
        )
        try:
            records = decode_json_map_tuple(output, context=f"{self.workflow} runs")
        except BoundaryDecodeError as exc:
            raise ReleaseReadinessError(
                f"Could not parse {self.workflow} workflow evidence: {exc}"
            ) from exc
        return tuple(GitHubWorkflowRun.from_boundary(run) for run in records)

    def successful_run(
        self,
        repository: str,
        commit: ReleaseCommit,
        command_runner: ReleaseCommandRunner,
        *,
        wait_seconds: float = 0.0,
        poll_interval_seconds: float = 30.0,
    ) -> str:
        deadline = time.monotonic() + max(0.0, wait_seconds)
        while True:
            runs = self._fetch_runs(repository, commit, command_runner)
            for run in runs:
                if run.proves_success(commit):
                    return run.url
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not any(run.is_in_flight(commit) for run in runs):
                raise ReleaseReadinessError(
                    f"No successful {self.workflow} run exists for {commit.sha}."
                )
            time.sleep(min(poll_interval_seconds, remaining))


def discover_declared_release_workflows(repo_root: Path) -> tuple[str, ...]:
    """Read ``required_workflows`` from ``.github/workflows/publish.yml`` when declared."""
    publish_wf = repo_root / ".github" / "workflows" / "publish.yml"
    if not publish_wf.is_file():
        return ("CI",)
    doc = BoundaryMap.from_yaml_optional(
        publish_wf.read_text(encoding="utf-8"),
        context=str(publish_wf),
    )
    if doc is None:
        return ("CI",)
    jobs = doc.optional_map("jobs")
    if jobs is None:
        return ("CI",)
    for _job_name, job in jobs.entries_as_maps():
        for step in job.optional_map_tuple("steps"):
            uses = step.optional_str("uses")
            if "verify-release-commit@" not in uses:
                continue
            with_block = step.optional_map("with")
            if with_block is None:
                continue
            raw_wf = with_block.optional_str("required_workflows")
            if raw_wf:
                return decode_json_str_tuple(raw_wf, context="required_workflows")
    return ("CI",)


@dataclass(frozen=True)
class ReleaseRepository:
    remote: str
    branch: str
    commit: ReleaseCommit
    github_repository: str

    @classmethod
    def inspect(cls, command_runner: ReleaseCommandRunner) -> ReleaseRepository:
        status = command_runner.run(
            "git", "status", "--porcelain", "--untracked-files=all"
        )
        if status:
            raise ReleaseReadinessError(
                "Release checkout has staged, unstaged, or untracked changes."
            )
        branch = command_runner.run("git", "branch", "--show-current")
        if branch != "main":
            raise ReleaseReadinessError(
                f"Release checkout is on {branch!r}; expected 'main'."
            )
        remote = command_runner.run("git", "config", "--get", f"branch.{branch}.remote")
        tracked_ref = command_runner.run(
            "git", "config", "--get", f"branch.{branch}.merge"
        )
        expected_ref = f"refs/heads/{branch}"
        if not remote or tracked_ref != expected_ref:
            raise ReleaseReadinessError(
                f"Branch {branch!r} does not track one {expected_ref!r} upstream."
            )
        commit = ReleaseCommit.from_sha(command_runner.run("git", "rev-parse", "HEAD"))
        upstream_rows = command_runner.run(
            "git", "ls-remote", remote, expected_ref
        ).splitlines()
        if len(upstream_rows) != 1:
            raise ReleaseReadinessError(
                f"Could not resolve exactly one {remote}/{branch} upstream commit."
            )
        upstream_sha, resolved_ref = upstream_rows[0].split(maxsplit=1)
        if resolved_ref != expected_ref or upstream_sha != commit.sha:
            raise ReleaseReadinessError(
                f"Local {commit.sha} does not match {remote}/{branch} at {upstream_sha}."
            )

        if (command_runner.repository_root / ".gitmodules").is_file():
            submodule_status = command_runner.run(
                "git", "submodule", "status", "--recursive"
            )
            invalid_submodules = tuple(
                line for line in submodule_status.splitlines() if not line.startswith(" ")
            )
            if invalid_submodules:
                raise ReleaseReadinessError(
                    "Recursive submodules are not at their recorded commits: "
                    + "; ".join(invalid_submodules)
                )
            dirty_submodules = command_runner.run(
                "git",
                "submodule",
                "foreach",
                "--recursive",
                "--quiet",
                "git status --porcelain --untracked-files=all",
            )
            if dirty_submodules:
                raise ReleaseReadinessError(
                    "Recursive submodules contain uncommitted or untracked files."
                )

        remote_url = command_runner.run("git", "remote", "get-url", remote)
        return cls(
            remote=remote,
            branch=branch,
            commit=commit,
            github_repository=cls.github_identity(remote_url),
        )

    @staticmethod
    def github_identity(remote_url: str) -> str:
        if remote_url.startswith("git@github.com:"):
            repository = remote_url.removeprefix("git@github.com:")
        else:
            parsed = urlparse(remote_url)
            if parsed.hostname != "github.com":
                raise ReleaseReadinessError(
                    f"Tracked release remote is not hosted on github.com: {remote_url}"
                )
            repository = parsed.path.lstrip("/")
        repository = repository.removesuffix(".git")
        if re.fullmatch(r"[^/]+/[^/]+", repository) is None:
            raise ReleaseReadinessError(
                f"Could not derive a GitHub repository from release remote: {remote_url}"
            )
        return repository


@dataclass(frozen=True)
class ReleaseReadiness:
    identity: ProjectIdentity
    package_version: Version
    repository: ReleaseRepository
    workflow_runs: tuple[str, ...]

    @classmethod
    def prove(
        cls,
        repo_root: Path,
        *,
        required_workflows: Sequence[str],
        pre_check_commands: Sequence[str] = (),
    ) -> ReleaseReadiness:
        cls._require_build_dependencies()
        identity = discover_project_identity(repo_root)
        package_version = identity.version
        runner = ReleaseCommandRunner(identity.repository_root)
        for raw_cmd in pre_check_commands:
            expanded = raw_cmd.replace("{version}", str(package_version))
            runner.run(*shlex.split(expanded))
        cls._require_unpublished_version(identity.package_name, package_version)
        repository = ReleaseRepository.inspect(runner)
        cls._require_release_tag_absent(repository, package_version, runner)
        workflow_runs = repository.commit.successful_workflow_runs(
            repository.github_repository,
            required_workflows,
            runner,
        )
        cls._require_build(identity.repository_root, runner)
        return cls(
            identity=identity,
            package_version=package_version,
            repository=repository,
            workflow_runs=workflow_runs,
        )

    @staticmethod
    def _require_build_dependencies() -> None:
        missing_modules = tuple(
            name
            for name in ("build", "packaging", "twine")
            if importlib.util.find_spec(name) is None
        )
        if missing_modules:
            raise ReleaseReadinessError(
                "Missing release dependencies: " + ", ".join(missing_modules)
            )
        if shutil.which("git") is None or shutil.which("gh") is None:
            raise ReleaseReadinessError("Release validation requires git and gh.")

    @staticmethod
    def _require_unpublished_version(package_name: str, package_version: Version) -> None:
        url = f"{PYPI_JSON_BASE_URL}/{quote(package_name, safe='')}/json"
        try:
            with urlopen(url, timeout=30) as response:
                raw_json = response.read().decode("utf-8")
            doc = BoundaryMap.from_json(raw_json, context=f"PyPI {package_name}")
            published_version = Version(doc.require_map("info").require_str("version"))
        except HTTPError as exc:
            if exc.code == 404:
                return
            raise ReleaseReadinessError(
                f"Could not query PyPI for {package_name}: HTTP {exc.code}"
            ) from exc
        except (OSError, BoundaryDecodeError, ValueError) as exc:
            raise ReleaseReadinessError(
                f"Could not prove latest published {package_name} version: {exc}"
            ) from exc
        if package_version <= published_version:
            raise ReleaseReadinessError(
                f"Package version {package_version} is not newer than PyPI version {published_version}."
            )

    @staticmethod
    def _require_release_tag_absent(
        repository: ReleaseRepository,
        package_version: Version,
        runner: ReleaseCommandRunner,
    ) -> None:
        tag = f"v{package_version}"
        tag_ref = f"refs/tags/{tag}"
        if runner.run("git", "tag", "--list", tag):
            raise ReleaseReadinessError(f"Release tag already exists locally: {tag_ref}")
        if runner.run("git", "ls-remote", "--tags", repository.remote, tag_ref):
            raise ReleaseReadinessError(
                f"Release tag already exists upstream: {tag_ref}"
            )

    @staticmethod
    def _require_build(repo_root: Path, runner: ReleaseCommandRunner) -> None:
        if discover_local_projects(repo_root):
            floor_errors = validate_local_floors(repo_root)
            if floor_errors:
                raise ReleaseReadinessError("\n".join(floor_errors))
            pubs = wait_for_published_candidates(
                repo_root, timeout_seconds=300.0, poll_interval_seconds=5.0
            )
            failed_pubs = [
                diag
                for p in pubs
                for diag in p.probe.failure_diagnostics(p.release_label)
            ]
            if failed_pubs:
                raise ReleaseReadinessError("\n".join(failed_pubs))

        with tempfile.TemporaryDirectory(prefix="release-ops-build-") as output_dir:
            runner.run(sys.executable, "-m", "build", "--outdir", output_dir)
            distributions = tuple(sorted(Path(output_dir).iterdir()))
            wheels = tuple(path for path in distributions if path.suffix == ".whl")
            if not distributions or not wheels:
                raise ReleaseReadinessError(
                    "The release build did not produce both validated distributions and a wheel."
                )
            for wheel in wheels:
                wheel_errors = validate_wheel_deployment(wheel)
                if wheel_errors:
                    raise ReleaseReadinessError("\n".join(wheel_errors))
            runner.run(
                sys.executable,
                "-m",
                "twine",
                "check",
                *(str(path) for path in distributions),
            )


def verify_checked_out_release_tag(
    repo_root: Path,
    *,
    requested_version: str | None = None,
) -> tuple[str, str, str, bool]:
    """Verify the checked-out annotated release tag in CI and return (sha, tag, version, owner_override)."""
    runner = ReleaseCommandRunner(repo_root)
    event_name = os.environ["GITHUB_EVENT_NAME"] if "GITHUB_EVENT_NAME" in os.environ else ""
    if requested_version:
        clean_ver = str(Version(requested_version.removeprefix("v")))
        release_tag = f"v{clean_ver}"
    elif event_name == "push":
        ref_name = os.environ["GITHUB_REF_NAME"] if "GITHUB_REF_NAME" in os.environ else ""
        if not ref_name.startswith("v"):
            raise ReleaseReadinessError(f"GITHUB_REF_NAME {ref_name!r} is not a v* release tag.")
        release_tag = ref_name
    else:
        raise ReleaseReadinessError("Expected --release-version or a tag push event.")

    obj_type = runner.run("git", "cat-file", "-t", f"refs/tags/{release_tag}")
    if obj_type != "tag":
        raise ReleaseReadinessError(f"Release ref {release_tag} is not an annotated tag.")
    release_sha = runner.run("git", "rev-list", "-n", "1", f"refs/tags/{release_tag}")
    head_sha = runner.run("git", "rev-parse", "HEAD")
    if head_sha != release_sha:
        raise ReleaseReadinessError(
            f"Checked-out commit {head_sha} does not match {release_tag} ({release_sha})."
        )
    release_version = str(Version(release_tag.removeprefix("v")))
    identity = discover_project_identity(repo_root)
    if str(identity.version) != release_version:
        raise ReleaseReadinessError(
            f"Declared package version {identity.version} does not match tag {release_tag}."
        )
    tag_message = runner.run("git", "tag", "-l", "--format=%(contents)", release_tag)
    owner_override = any(
        line.strip() == "Release-Gate: owner-override"
        for line in tag_message.splitlines()
    )
    return release_sha, release_tag, release_version, owner_override


@dataclass(frozen=True, slots=True)
class AncestorWorkflowRun:
    run_id: int
    head_sha: str

    @classmethod
    def from_boundary(cls, record: BoundaryMap) -> AncestorWorkflowRun:
        return cls(
            run_id=record.require_int("id"),
            head_sha=record.require_str("head_sha"),
        )

    @classmethod
    def from_payload(cls, record: object) -> AncestorWorkflowRun:
        try:
            return cls.from_boundary(BoundaryMap.from_raw(record, context="workflow_run"))
        except BoundaryDecodeError as exc:
            raise TypeError("GitHub workflow run needs integer id and string head_sha") from exc


@dataclass(frozen=True, slots=True)
class AncestorWorkflowJob:
    name: str
    successful: bool

    @classmethod
    def from_boundary(cls, record: BoundaryMap) -> AncestorWorkflowJob:
        status = record.require_str("status")
        conclusion = record.nullable_str("conclusion")
        return cls(
            name=record.require_str("name"),
            successful=status == "completed" and conclusion == "success",
        )

    @classmethod
    def from_payload(cls, record: object) -> AncestorWorkflowJob:
        try:
            return cls.from_boundary(BoundaryMap.from_raw(record, context="job"))
        except BoundaryDecodeError as exc:
            raise TypeError("GitHub job needs name, status, and nullable conclusion") from exc


def select_successful_job_baseline(
    runs: Sequence[AncestorWorkflowRun],
    *,
    current_head_sha: str,
    job_name: str,
    jobs_for_run: Callable[[int], Sequence[AncestorWorkflowJob]],
    is_ancestor: Callable[[str, str], bool],
) -> AncestorWorkflowRun | None:
    for run in runs:
        if run.head_sha == current_head_sha:
            continue
        if not is_ancestor(run.head_sha, current_head_sha):
            continue
        if any(
            job.name == job_name and job.successful for job in jobs_for_run(run.run_id)
        ):
            return run
    return None


def git_is_ancestor(repo_root: Path, candidate_sha: str, head_sha: str) -> bool:
    """Return whether ``candidate_sha`` exists locally and is an ancestor of ``head_sha``."""
    present = subprocess.run(
        ("git", "-C", str(repo_root), "cat-file", "-e", f"{candidate_sha}^{{commit}}"),
        check=False,
        capture_output=True,
    )
    if present.returncode != 0:
        return False
    completed = subprocess.run(
        ("git", "-C", str(repo_root), "merge-base", "--is-ancestor", candidate_sha, head_sha),
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode == 0:
        return True
    if completed.returncode == 1:
        return False
    detail = completed.stderr.strip() or completed.stdout.strip()
    raise RuntimeError(
        f"Git ancestry check failed for {candidate_sha} and {head_sha}: {detail}"
    )


def workflow_file_from_environment(environ: Mapping[str, str]) -> str:
    if "GITHUB_WORKFLOW_REF" not in environ or not environ["GITHUB_WORKFLOW_REF"]:
        raise RuntimeError("Required GitHub Actions environment variable is absent: GITHUB_WORKFLOW_REF")
    workflow_ref = environ["GITHUB_WORKFLOW_REF"]
    workflow_path = workflow_ref.split("@", maxsplit=1)[0]
    workflow_file = PurePosixPath(workflow_path).name
    if not workflow_file:
        raise RuntimeError(f"Cannot derive workflow file from {workflow_ref!r}")
    return workflow_file
