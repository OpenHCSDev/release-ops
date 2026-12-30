from __future__ import annotations

import gc
"""Changed-file R1 ratchet using NominalRefactorAdvisor declarations and certificates."""

import argparse
import json
import subprocess
import sys
import tarfile
from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import Sequence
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


def run_compact_nra_analysis(
    context: tuple[Path, ...],
    reports: tuple[Path, ...],
    *,
    cache_root: Path,
):
    from nominal_refactor_advisor.analysis import (
        AnalysisPathScope,
        analyze_compact_roots_with_cache,
    )
    from nominal_refactor_advisor.detectors._record_checks import (
        RedundantTypeCheckDetector,
    )
    from nominal_refactor_advisor.detectors._semantic_descent import (
        UnmodeledRecordShapeDetector,
    )

    return analyze_compact_roots_with_cache(
        context,
        detector_types=(RedundantTypeCheckDetector, UnmodeledRecordShapeDetector),
        report_scope=AnalysisPathScope(context, reports),
        parse_workers=1,
        cache_dir=cache_root / "parse",
        analysis_cache_dir=cache_root / "analysis",
        include_semantic_descent_graph=True,
    )


def scan_counts(
    snapshot: Path,
    roots: tuple[str, ...],
    changed: tuple[str, ...],
    *,
    cache_root: Path,
) -> tuple[R1Count, ...]:
    from nominal_refactor_advisor.detectors._record_checks import RedundantTypeCheckDetector
    from nominal_refactor_advisor.semantic_descent import (
        PresentationProjectionKind,
        ResolvedDescentCertificate,
        SemanticAuthorityKind,
    )

    context = tuple(snapshot / root for root in roots if (snapshot / root).exists())
    dependency_context = snapshot / "external"
    if dependency_context.exists():
        context += (dependency_context,)
    reports = tuple(snapshot / path for path in changed if (snapshot / path).is_file())
    if not reports:
        return ()
    result = run_compact_nra_analysis(context, reports, cache_root=cache_root)
    print(
        f"R1 {snapshot.name}: NRA cache={result.cache_status.value}, "
        f"projections={result.projection_count}, "
        f"prepare={result.preparation_seconds:.3f}s, "
        f"analysis={result.analysis_seconds:.3f}s",
        file=sys.stderr,
    )
    graph = result.semantic_descent_graph
    if graph is None:
        raise RuntimeError("NRA omitted the required schema/descent context")
    counts: Counter[tuple[str, str]] = Counter()
    selected = set(changed)
    redundant_id = RedundantTypeCheckDetector().detector_id
    for finding in result.findings:
        sites = finding.evidence[:1] if finding.detector_id == redundant_id else finding.evidence
        for site in sites:
            path = Path(site.file_path).relative_to(snapshot).as_posix()
            if path in selected:
                counts[finding.detector_id, path] += 1
    for certificate in graph.missing_descent_certificates:
        resolved = ResolvedDescentCertificate.from_graph(graph, certificate)
        if resolved.projection.kind is not PresentationProjectionKind.MAPPING_READ:
            continue
        if resolved.authority.kind is not SemanticAuthorityKind.DATACLASS_SCHEMA:
            continue
        path = (
            Path(resolved.projection.location.file_path)
            .relative_to(snapshot)
            .as_posix()
        )
        if path in selected:
            counts[resolved.projection.kind.value, path] += 1
    return tuple(
        R1Count(check, path, count) for (check, path), count in sorted(counts.items())
    )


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

    from nominal_refactor_advisor.deadline import ScanDeadline, ScanDeadlineExceeded, enforce_scan_deadline

    scratch_root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="r1-", dir=scratch_root) as temporary:
        work = Path(temporary)
        snapshot = work / "source"
        snapshot.mkdir()
        results: list[tuple[R1Count, ...]] = []
        try:
            with enforce_scan_deadline(ScanDeadline.start(budget_seconds)):
                for revision in (resolved_base, resolved_head):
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
        except ScanDeadlineExceeded as exc:
            raise TimeoutError(str(exc)) from exc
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
