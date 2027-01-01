"""Enforce immutable 40-char Action SHAs on third-party actions, @main on OpenHCSDev first-party workflows, and YAML expression budgets."""

from __future__ import annotations

import re
from pathlib import Path

from release_ops.boundary import BoundaryMap

USES_LINE = re.compile(r"^\s*(?:-\s*)?uses:\s*(?P<target>[^#\s]+)")
IMMUTABLE_ACTION = re.compile(r"[^@\s]+@[0-9a-f]{40}")
IMMUTABLE_CONTAINER = re.compile(r"docker://[^@\s]+@sha256:[0-9a-f]{64}")
FIRST_PARTY_MAIN_ACTION = re.compile(r"OpenHCSDev/[^@\s]+@main")
RELEASE_OPS_REUSABLE_WF = re.compile(
    r"^OpenHCSDev/release-ops/\.github/workflows/[^@\s]+@(?P<ref>main|[0-9a-f]{40})$"
)
GITHUB_EXPRESSION_SOURCE_LIMIT = 21_000


def _exceeds_expression_budget(run_body: str) -> bool:
    if "${{" not in run_body:
        return False
    return len(run_body) > GITHUB_EXPRESSION_SOURCE_LIMIT


def _check_steps_budget(
    steps: tuple[BoundaryMap, ...],
    scope_prefix: str,
    errors: list[str],
) -> None:
    for step in steps:
        run_body = step.optional_str("run")
        step_label = step.optional_str("name", default="<unnamed>") or "<unnamed>"
        if _exceeds_expression_budget(run_body):
            errors.append(
                f"{scope_prefix}:{step_label}: expression run exceeds {GITHUB_EXPRESSION_SOURCE_LIMIT} chars"
            )
        for pinned_match in FIRST_PARTY_PINNED_GIT_URL.finditer(run_body):
            errors.append(
                f"{scope_prefix}:{step_label}: manual OpenHCSDev ref pin {pinned_match.group(0)!r} forbidden; use @main"
            )


FIRST_PARTY_PINNED_GIT_URL = re.compile(
    r"github\.com/OpenHCSDev/[A-Za-z0-9_.-]+(?:\.git)?@(?!main\b|salvage/clean-core\b)[0-9a-fA-FvV][0-9A-Za-z_./-]*"
)


def _is_admitted_uses_target(target: str) -> bool:
    if target.startswith("./"):
        return True
    if target.lower().startswith("openhcsdev/"):
        return bool(FIRST_PARTY_MAIN_ACTION.fullmatch(target))
    return bool(
        IMMUTABLE_ACTION.fullmatch(target)
        or IMMUTABLE_CONTAINER.fullmatch(target)
    )


def _check_release_ops_ref_alignment(
    rel_path: str,
    job_name: str,
    job: BoundaryMap,
    errors: list[str],
) -> None:
    uses_target = job.optional_str("uses")
    if not uses_target:
        return
    wf_matches = tuple(RELEASE_OPS_REUSABLE_WF.finditer(uses_target))
    if not wf_matches:
        return
    expected_ref = wf_matches[0].group("ref")
    raw_ref = job.submap_or_empty("with").optional_str("release_ops_ref").strip()
    if expected_ref == "main":
        if raw_ref and raw_ref != "main":
            errors.append(
                f"{rel_path}:{job_name}: release_ops_ref {raw_ref!r} must be 'main' (or omitted) when calling workflow @main"
            )
        return
    actual_display = raw_ref if raw_ref else None
    if raw_ref != expected_ref:
        errors.append(
            f"{rel_path}:{job_name}: release_ops_ref {actual_display!r} must match workflow SHA {expected_ref!r}"
        )


def check_repository_workflows(repo_root: Path) -> tuple[str, ...]:
    """Return all action-pinning, expression-length, or Dependabot ownership errors."""
    errors: list[str] = []
    resolved_root = repo_root.resolve()
    yaml_files: list[Path] = []
    workflow_dir = resolved_root / ".github" / "workflows"
    if workflow_dir.is_dir():
        yaml_files.extend(sorted(workflow_dir.glob("*.y*ml")))
    for actions_dir in (resolved_root / "actions", resolved_root / ".github" / "actions"):
        if actions_dir.is_dir():
            yaml_files.extend(sorted(actions_dir.glob("*/action.y*ml")))

    for yaml_path in yaml_files:
        rel_path = yaml_path.relative_to(resolved_root).as_posix()
        raw_text = yaml_path.read_text(encoding="utf-8")
        for line_number, line in enumerate(raw_text.splitlines(), start=1):
            match = USES_LINE.match(line)
            if match is None:
                continue
            target = match.group("target").strip("'\"")
            if not _is_admitted_uses_target(target):
                errors.append(f"{rel_path}:{line_number}: mutable action dependency {target}")

        doc = BoundaryMap.from_yaml_optional(raw_text, context=rel_path)
        if doc is None:
            continue

        runs_block = doc.optional_map("runs")
        if runs_block is not None:
            _check_steps_budget(runs_block.optional_map_tuple("steps"), rel_path, errors)

        jobs_block = doc.optional_map("jobs")
        if jobs_block is not None:
            for job_name, job in jobs_block.entries_as_maps():
                _check_release_ops_ref_alignment(rel_path, job_name, job, errors)
                _check_steps_budget(
                    job.optional_map_tuple("steps"),
                    f"{rel_path}:{job_name}",
                    errors,
                )

    dependabot_path = resolved_root / ".github" / "dependabot.yml"
    if dependabot_path.is_file():
        cfg = BoundaryMap.from_yaml_optional(
            dependabot_path.read_text(encoding="utf-8"),
            context=".github/dependabot.yml",
        )
        updates = cfg.optional_map_tuple("updates") if cfg is not None else ()
        has_gh_actions = any(
            item.optional_str("package-ecosystem") == "github-actions"
            for item in updates
        )
        if not has_gh_actions:
            errors.append(".github/dependabot.yml: missing github-actions package-ecosystem entry")

    return tuple(errors)
