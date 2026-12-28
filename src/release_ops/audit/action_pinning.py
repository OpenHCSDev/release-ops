"""Verify immutable GitHub Actions SHA pins, expression budgets, and release_ops_ref consistency."""

from __future__ import annotations

import re
from pathlib import Path

from release_ops.boundary import BoundaryMap

USES_LINE = re.compile(r"^\s*(?:-\s*)?uses:\s*(?P<target>[^#\s]+)")
IMMUTABLE_ACTION = re.compile(r"[^@\s]+@[0-9a-f]{40}")
IMMUTABLE_CONTAINER = re.compile(r"docker://[^@\s]+@sha256:[0-9a-f]{64}")
RELEASE_OPS_REUSABLE_WF = re.compile(
    r"^OpenHCSDev/release-ops/\.github/workflows/[^@\s]+@(?P<sha>[0-9a-f]{40})$"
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
        if _exceeds_expression_budget(run_body):
            step_label = step.optional_str("name", default="<unnamed>") or "<unnamed>"
            errors.append(
                f"{scope_prefix}:{step_label}: expression run exceeds {GITHUB_EXPRESSION_SOURCE_LIMIT} chars"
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
            if target.startswith("./"):
                continue
            if IMMUTABLE_ACTION.fullmatch(target) is not None:
                continue
            if IMMUTABLE_CONTAINER.fullmatch(target) is not None:
                continue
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
                uses_target = job.optional_str("uses")
                wf_match = RELEASE_OPS_REUSABLE_WF.fullmatch(uses_target) if uses_target else None
                if wf_match is not None:
                    expected_sha = wf_match.group("sha")
                    with_block = job.optional_map("with")
                    actual_ref = (
                        with_block.optional_str("release_ops_ref")
                        if with_block is not None
                        else ""
                    ) or None
                    if actual_ref != expected_sha:
                        errors.append(
                            f"{rel_path}:{job_name}: release_ops_ref {actual_ref!r} must match workflow SHA {expected_sha!r}"
                        )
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
