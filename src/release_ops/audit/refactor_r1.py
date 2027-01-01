from __future__ import annotations

import gc
"""Changed-file R1 ratchet using NominalRefactorAdvisor declarations and certificates."""

import argparse
from contextlib import contextmanager
import json
import os
import subprocess
import sys
import tarfile
import time
from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import Iterator, Sequence

from release_ops.audit.first_party_deps import (
    FIRST_PARTY_REPOSITORIES,
    collect_declared_first_party_requirements,
    resolve_live_canonical_branch,
)
from dataclasses import dataclass, fields, replace
from pathlib import Path
from tempfile import TemporaryDirectory


def git(repo: Path, *arguments: str) -> bytes:
    return subprocess.run(
        ("git", "-C", str(repo), *arguments),
        check=True,
        stdout=subprocess.PIPE,
    ).stdout


@dataclass(frozen=True)
class SourceRevision:
    repo: Path
    revision: str

    def require_repository(self) -> None:
        if (
            Path(git(self.repo, "rev-parse", "--show-toplevel").decode().strip())
            != self.repo.resolve()
        ):
            raise RuntimeError(
                f"Recorded source repository is not initialized: {self.repo}"
            )

    def surviving_paths(self, paths: tuple[str, ...]) -> tuple[str, ...]:
        self.require_repository()
        if not paths:
            return ()
        members = set(
            git(
                self.repo,
                "--literal-pathspecs",
                "ls-tree",
                "-r",
                "--name-only",
                "-z",
                self.revision,
                "--",
                *paths,
            ).split(b"\0")
        )
        return tuple(path for path in paths if path.encode() in members)

    def materialize(
        self,
        destination: Path,
        roots: tuple[str, ...] = (),
    ) -> tuple[Path, ...]:
        self.require_repository()
        if roots:
            roots = tuple(
                root
                for root in roots
                if git(self.repo, "ls-tree", self.revision, "--", root)
            )
            if not roots:
                return ()
        members: list[Path] = []
        with subprocess.Popen(
            ("git", "-C", str(self.repo), "archive", self.revision, *roots),
            stdout=subprocess.PIPE,
        ) as process:
            try:
                with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
                    for member in archive:
                        if not member.name.endswith(".py"):
                            continue
                        if not member.isfile():
                            raise ValueError(
                                f"Non-regular Python source: {member.name}"
                            )
                        filtered = tarfile.data_filter(member, str(destination))
                        path = destination / filtered.name
                        source = archive.extractfile(member)
                        if source is None:
                            raise ValueError(f"Missing Python source: {member.name}")
                        with source:
                            content = source.read()
                        if not path.is_file() or path.read_bytes() != content:
                            path.parent.mkdir(parents=True, exist_ok=True)
                            path.write_bytes(content)
                        members.append(path)
                returncode = process.wait()
                if returncode:
                    raise subprocess.CalledProcessError(returncode, process.args)
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
        if git(self.repo, "ls-tree", self.revision, "--", "pyproject.toml"):
            pyproject_bytes = git(self.repo, "show", f"{self.revision}:pyproject.toml")
            pyproject_dest = destination / "pyproject.toml"
            if not pyproject_dest.is_file() or pyproject_dest.read_bytes() != pyproject_bytes:
                pyproject_dest.write_bytes(pyproject_bytes)
        for entry in git(self.repo, "ls-tree", "-r", "-z", self.revision).split(b"\0"):
            if not entry:
                continue
            metadata, path_bytes = entry.split(b"\t", 1)
            mode, _kind, object_id = metadata.decode().split()
            if mode != "160000":
                continue
            path = path_bytes.decode()
            child = replace(self, repo=self.repo / path, revision=object_id)
            members.extend(child.materialize(destination / path))
        return tuple(members)


@dataclass(frozen=True)
class StagedSourceRevision(SourceRevision):
    def materialize(
        self,
        destination: Path,
        roots: tuple[str, ...] = (),
    ) -> tuple[Path, ...]:
        members = super().materialize(destination, roots)
        retained = set(members)
        for path in destination.rglob("*.py"):
            if path not in retained:
                path.unlink()
        pyproject_dest = destination / "pyproject.toml"
        if pyproject_dest.is_file() and not git(
            self.repo, "ls-tree", self.revision, "--", "pyproject.toml"
        ):
            pyproject_dest.unlink()
        return members


class _SchemaProjectedRecord:
    """Project frozen dataclass fields and declared report properties without restating field names."""

    _report_properties: tuple[str, ...] = ()

    def to_report(self) -> dict[str, object]:
        payload: dict[str, object] = {}
        for declared in fields(self):  # type: ignore[arg-type]
            payload[declared.name] = _project_value(getattr(self, declared.name))
        for prop_name in self._report_properties:
            payload[prop_name] = _project_value(getattr(self, prop_name))
        return payload


def _project_value(value: object) -> object:
    if isinstance(value, _SchemaProjectedRecord):
        return value.to_report()
    if isinstance(value, tuple):
        return [_project_value(item) for item in value]
    return value


@dataclass(frozen=True, order=True)
class R1Count(_SchemaProjectedRecord):
    check: str
    file: str
    count: int


@dataclass(frozen=True)
class R1Assessment(_SchemaProjectedRecord, ABC):
    base: str
    head: str
    changed: tuple[str, ...]

    @property
    @abstractmethod
    def increased(self) -> tuple[R1Count, ...]:
        """Positive changed-file deltas admitted by this assessment."""


@dataclass(frozen=True)
class R1EmptyReportScope(R1Assessment):
    _report_properties = ("reason", "increased")

    @property
    def reason(self) -> str:
        return "no_surviving_changed_python"

    @property
    def increased(self) -> tuple[R1Count, ...]:
        return ()


@dataclass(frozen=True)
class R1Comparison(R1Assessment):
    _report_properties = ("increased",)

    before: tuple[R1Count, ...]
    after: tuple[R1Count, ...]

    @property
    def increased(self) -> tuple[R1Count, ...]:
        baseline = {(item.check, item.file): item.count for item in self.before}
        return tuple(
            R1Count(
                item.check,
                item.file,
                item.count - baseline.get((item.check, item.file), 0),
            )
            for item in self.after
            if item.count > baseline.get((item.check, item.file), 0)
        )


def discover_default_roots(repo: Path) -> tuple[str, ...]:
    roots: list[str] = []
    for candidate in ("src", "openhcs", "scripts", "benchmark"):
        if (repo / candidate).exists():
            roots.append(candidate)
    return tuple(roots) if roots else ("src",)


def scan_counts(
    snapshot: Path,
    roots: tuple[str, ...],
    changed: tuple[str, ...],
    *,
    cache_root: Path,
) -> tuple[R1Count, ...]:
    from nominal_refactor_advisor import ProgramGraph, evaluate_all_laws

    resolved_snapshot = snapshot.resolve()
    context = tuple(
        resolved_snapshot / root for root in roots if (resolved_snapshot / root).exists()
    )
    dependency_context = resolved_snapshot / "external"
    siblings = (
        tuple(sorted(path for path in dependency_context.iterdir() if path.is_dir()))
        if dependency_context.is_dir()
        else ()
    )
    graph = ProgramGraph.build(
        resolved_snapshot,
        subtrees=context,
        sibling_roots=siblings,
        include_tests=False,
        cache_dir=cache_root,
    )
    counts: Counter[tuple[str, str]] = Counter()
    selected = set(changed)
    for finding in evaluate_all_laws(graph):
        loc_path = Path(finding.location.path).resolve()
        if not loc_path.is_relative_to(resolved_snapshot):
            continue
        rel_path = loc_path.relative_to(resolved_snapshot).as_posix()
        if rel_path in selected:
            counts[finding.pattern_id, rel_path] += 1
    return tuple(
        R1Count(check, path, count) for (check, path), count in sorted(counts.items())
    )


@contextmanager
def _first_party_ast_virtual_env(repo: Path, work: Path) -> Iterator[None]:
    """Materialize declared OpenHCSDev first-party AST sources via ``.pth`` when ``VIRTUAL_ENV`` and ``external/`` are absent."""
    existing_venv = os.environ.get("VIRTUAL_ENV", "").strip()
    pyproject_path = repo / "pyproject.toml"
    if existing_venv or (repo / "external").is_dir() or not pyproject_path.is_file():
        yield
        return

    declared = sorted(
        {
            req.canonical_name
            for req in collect_declared_first_party_requirements(pyproject_path)
            if req.canonical_name in FIRST_PARTY_REPOSITORIES
        }
    )
    if not declared:
        yield
        return

    fp_venv = work / "fp_ast_venv"
    sp_dir = fp_venv / "lib" / "python3" / "site-packages"
    srcs_dir = work / "fp_ast_srcs"
    sp_dir.mkdir(parents=True, exist_ok=True)
    srcs_dir.mkdir(parents=True, exist_ok=True)
    pth_lines: list[str] = []
    for pkg in declared:
        gh_repo = FIRST_PARTY_REPOSITORIES[pkg]
        branch = resolve_live_canonical_branch(gh_repo)
        dest = srcs_dir / str(pkg)
        proc = subprocess.run(
            (
                "git",
                "clone",
                "--quiet",
                "--depth",
                "1",
                "--branch",
                branch,
                f"https://github.com/{gh_repo}.git",
                str(dest),
            ),
            check=False,
        )
        if proc.returncode == 0 and dest.is_dir():
            src_sub = dest / "src"
            pth_lines.append(str(src_sub if src_sub.is_dir() else dest))

    if not pth_lines:
        yield
        return

    (sp_dir / "first_party_ast.pth").write_text("\n".join(pth_lines) + "\n", encoding="utf-8")
    os.environ["VIRTUAL_ENV"] = str(fp_venv)
    try:
        yield
    finally:
        os.environ.pop("VIRTUAL_ENV", None)


def compare_r1(
    repo: Path,
    base: str,
    head: str,
    scratch_root: Path,
    *,
    budget_seconds: float = 600.0,
    roots: tuple[str, ...] = (),
) -> R1Assessment:
    active_roots = roots if roots else discover_default_roots(repo)
    resolved_base, resolved_head = (
        git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
        for ref in (base, head)
    )
    changed = tuple(
        path.decode()
        for path in git(
            repo,
            "diff",
            "--no-renames",
            "--name-only",
            "-z",
            resolved_base,
            resolved_head,
            "--",
            *active_roots,
        ).split(b"\0")
        if path.endswith(b".py")
    )
    if not SourceRevision(repo, resolved_head).surviving_paths(changed):
        return R1EmptyReportScope(resolved_base, resolved_head, changed)

    started = time.monotonic()
    scratch_root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="r1-", dir=scratch_root) as temporary:
        work = Path(temporary)
        snapshot = work / "source"
        snapshot.mkdir()
        results: list[tuple[R1Count, ...]] = []
        with _first_party_ast_virtual_env(repo, work):
            for revision in (resolved_base, resolved_head):
                if time.monotonic() - started > budget_seconds:
                    raise TimeoutError(
                        f"NRA R1 scan exceeded budget of {budget_seconds:g}s"
                    )
                StagedSourceRevision(repo, revision).materialize(snapshot, active_roots)
                try:
                    results.append(
                        scan_counts(
                            snapshot,
                            active_roots,
                            changed,
                            cache_root=work / "nra",
                        )
                    )
                finally:
                    gc.collect()
        if time.monotonic() - started > budget_seconds:
            raise TimeoutError(
                f"NRA R1 scan exceeded budget of {budget_seconds:g}s"
            )
        return R1Comparison(resolved_base, resolved_head, changed, results[0], results[1])


def run_r1_cli(
    repo: Path,
    base: str,
    head: str,
    scratch_root: Path,
    *,
    budget_seconds: float = 600.0,
    roots: tuple[str, ...] = (),
) -> int:
    assessment = compare_r1(
        repo,
        base,
        head,
        scratch_root,
        budget_seconds=budget_seconds,
        roots=roots,
    )
    print(json.dumps(assessment.to_report(), indent=2))
    return int(bool(assessment.increased))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--scratch-root", required=True, type=Path)
    parser.add_argument("--budget-seconds", type=float, default=600.0)
    parser.add_argument("--source-root", dest="source_roots", action="append", default=[])
    args = parser.parse_args(argv)
    return run_r1_cli(
        args.root.resolve(),
        args.base,
        args.head,
        args.scratch_root,
        budget_seconds=args.budget_seconds,
        roots=tuple(args.source_roots),
    )


if __name__ == "__main__":
    raise SystemExit(main())
