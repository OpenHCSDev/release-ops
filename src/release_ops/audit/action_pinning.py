"""Verify immutable GitHub Actions SHA pins, expression budgets, and release_ops_ref consistency."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

USES_LINE = re.compile(r"^\s*(?:-\s*)?uses:\s*(?P<target>[^#\s]+)")
IMMUTABLE_ACTION = re.compile(r"[^@\s]+@[0-9a-f]{40}")
IMMUTABLE_CONTAINER = re.compile(r"docker://[^@\s]+@sha256:[0-9a-f]{64}")
RELEASE_OPS_REUSABLE_WF = re.compile(
    r"^OpenHCSDev/release-ops/\.github/workflows/[^@\s]+@(?P<sha>[0-9a-f]{40})$"
)
GITHUB_EXPRESSION_SOURCE_LIMIT = 21_000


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

        parsed = yaml.safe_load(raw_text)
        if not isinstance(parsed, dict):
            continue

        # Composite action steps
        runs_block = parsed.get("runs")
        if isinstance(runs_block, dict) and isinstance(runs_block.get("steps"), list):
            for step in runs_block["steps"]:
                if isinstance(step, dict):
                    run_body = step.get("run")
                    if (
                        isinstance(run_body, str)
                        and "${{" in run_body
                        and len(run_body) > GITHUB_EXPRESSION_SOURCE_LIMIT
                    ):
                        errors.append(
                            f"{rel_path}:{step.get('name', '<unnamed>')}: expression run exceeds {GITHUB_EXPRESSION_SOURCE_LIMIT} chars"
                        )

        match parsed:
            case {"jobs": dict() as jobs}:
                for job_name, job in jobs.items():
                    match job:
                        case {"uses": str() as uses_target}:
                            wf_match = RELEASE_OPS_REUSABLE_WF.fullmatch(uses_target)
                            if wf_match is not None:
                                expected_sha = wf_match.group("sha")
                                match job:
                                    case {"with": {"release_ops_ref": str() as actual_ref}}:
                                        pass
                                    case _:
                                        actual_ref = None
                                if actual_ref != expected_sha:
                                    errors.append(
                                        f"{rel_path}:{job_name}: release_ops_ref {actual_ref!r} must match workflow SHA {expected_sha!r}"
                                    )
                    match job:
                        case {"steps": list() as steps}:
                            for step in steps:
                                match step:
                                    case {"run": str() as run_body} if "${{" in run_body and len(run_body) > GITHUB_EXPRESSION_SOURCE_LIMIT:
                                        step_label = step["name"] if "name" in step else "<unnamed>"
                                        errors.append(
                                            f"{rel_path}:{job_name}:{step_label}: expression run exceeds {GITHUB_EXPRESSION_SOURCE_LIMIT} chars"
                                        )

    dependabot_path = resolved_root / ".github" / "dependabot.yml"
    if dependabot_path.is_file():
        cfg = yaml.safe_load(dependabot_path.read_text(encoding="utf-8"))
        updates = cfg.get("updates") if isinstance(cfg, dict) else None
        gh_updates = [
            item
            for item in (updates if isinstance(updates, list) else ())
            if isinstance(item, dict) and item.get("package-ecosystem") == "github-actions"
        ]
        if not gh_updates:
            errors.append(".github/dependabot.yml: missing github-actions package-ecosystem entry")

    return tuple(errors)
