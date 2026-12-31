"""Unit tests for AST typing bans/ratchets, workflow SHA-pin checks, and readiness helpers."""

from __future__ import annotations

import subprocess
from pathlib import Path

from release_ops.audit.action_pinning import check_repository_workflows
from release_ops.audit.no_typing_any import (
    BANNED_CAST_SYMBOL,
    BANNED_SYMBOL,
    ratchet_repository,
    scan_source,
)
from release_ops.readiness import (
    AncestorWorkflowJob,
    AncestorWorkflowRun,
    select_successful_job_baseline,
    verify_checked_out_release_tag,
)


def test_no_typing_any_and_cast_scanner_precision() -> None:
    bad_any = f"from typing import {BANNED_SYMBOL}\ndef f(x: {BANNED_SYMBOL}) -> None:\n    pass\n"
    assert len(scan_source(bad_any, Path("pkg/mod.py"))) == 2

    bad_cast = f"import typing as t\ny = t.{BANNED_CAST_SYMBOL}(int, 3)\n"
    assert len(scan_source(bad_cast, Path("pkg/mod.py"))) == 1

    clean = '"""Docstring mentioning Any or cast in English prose."""\ndef f(mv: memoryview) -> object:\n    return mv.cast("B")\n'
    assert scan_source(clean, Path("pkg/mod.py")) == ()


def test_no_typing_any_ratchet_allows_reduction_and_blocks_growth(tmp_path: Path) -> None:
    subprocess.run(("git", "init", "-b", "main", str(tmp_path)), check=True)
    subprocess.run(("git", "-C", str(tmp_path), "config", "user.name", "Test"), check=True)
    subprocess.run(("git", "-C", str(tmp_path), "config", "user.email", "test@example.com"), check=True)

    mod = tmp_path / "src" / "legacy.py"
    mod.parent.mkdir(parents=True)
    mod.write_text(
        f"from typing import {BANNED_SYMBOL}\ndef a(x: {BANNED_SYMBOL}) -> None:\n    pass\n",
        encoding="utf-8",
    )
    subprocess.run(("git", "-C", str(tmp_path), "add", "."), check=True)
    subprocess.run(("git", "-C", str(tmp_path), "commit", "-m", "base"), check=True)
    base_sha = subprocess.run(
        ("git", "-C", str(tmp_path), "rev-parse", "HEAD"),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    # Keep same count -> allowed
    mod.write_text(
        f"from typing import {BANNED_SYMBOL}\ndef b(y: {BANNED_SYMBOL}) -> int:\n    return 1\n",
        encoding="utf-8",
    )
    subprocess.run(("git", "-C", str(tmp_path), "commit", "-am", "neutral"), check=True)
    assert ratchet_repository(tmp_path, base=base_sha, head="HEAD") == ()

    # Increase count -> blocked
    mod.write_text(
        f"from typing import {BANNED_SYMBOL}\ndef b(y: {BANNED_SYMBOL}) -> {BANNED_SYMBOL}:\n    return y\n",
        encoding="utf-8",
    )
    subprocess.run(("git", "-C", str(tmp_path), "commit", "-am", "regression"), check=True)
    regressions = ratchet_repository(tmp_path, base=base_sha, head="HEAD")
    assert regressions
    assert "increased by +1" in regressions[0]


def test_action_pinning_enforces_immutable_shas_and_matching_release_ops_ref(
    tmp_path: Path,
) -> None:
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    sha_a = "a" * 40
    sha_b = "b" * 40
    (wf_dir / "ci.yml").write_text(
        f"name: CI\non: push\njobs:\n  g:\n    uses: OpenHCSDev/release-ops/.github/workflows/guardrails.yml@{sha_a}\n    with:\n      release_ops_ref: {sha_b}\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@v4\n",
        encoding="utf-8",
    )
    errors = check_repository_workflows(tmp_path)
    assert len(errors) == 3
    assert any("mutable action dependency actions/checkout@v4" in e for e in errors)
    assert any("release_ops_ref" in e for e in errors)

    (wf_dir / "ci.yml").write_text(
        f"name: CI\non: push\njobs:\n  g:\n    uses: OpenHCSDev/release-ops/.github/workflows/guardrails.yml@{sha_a}\n    with:\n      release_ops_ref: {sha_a}\n",
        encoding="utf-8",
    )
    sha_errors = check_repository_workflows(tmp_path)
    assert any("mutable action dependency OpenHCSDev/release-ops" in e for e in sha_errors)

    # First-party OpenHCSDev/* @main workflows are admitted without manual SHA pinning
    (wf_dir / "ci.yml").write_text(
        "name: CI\non: push\njobs:\n  r:\n    uses: OpenHCSDev/release-ops/.github/workflows/ratchet.yml@main\n",
        encoding="utf-8",
    )
    assert check_repository_workflows(tmp_path) == ()

    # Mismatched explicit release_ops_ref on @main is flagged
    (wf_dir / "ci.yml").write_text(
        f"name: CI\non: push\njobs:\n  r:\n    uses: OpenHCSDev/release-ops/.github/workflows/ratchet.yml@main\n    with:\n      release_ops_ref: {sha_a}\n",
        encoding="utf-8",
    )
    main_mismatch = check_repository_workflows(tmp_path)
    assert len(main_mismatch) == 1
    assert "must be 'main'" in main_mismatch[0]

    (wf_dir / "ci.yml").write_text(
        "name: CI\non: push\njobs:\n  g:\n    uses: OpenHCSDev/release-ops/.github/workflows/guardrails.yml@main\n",
        encoding="utf-8",
    )
    gh_action_dir = tmp_path / ".github" / "actions" / "helper"
    gh_action_dir.mkdir(parents=True)
    (gh_action_dir / "action.yml").write_text(
        "name: Helper\nruns:\n  using: composite\n  steps:\n    - uses: actions/setup-python@v5\n",
        encoding="utf-8",
    )
    gh_errors = check_repository_workflows(tmp_path)
    assert len(gh_errors) == 1
    assert ".github/actions/helper/action.yml" in gh_errors[0]
    (gh_action_dir / "action.yml").write_text(
        f"name: Helper\nruns:\n  using: composite\n  steps:\n    - uses: actions/setup-python@{sha_a}\n",
        encoding="utf-8",
    )
    assert check_repository_workflows(tmp_path) == ()


def test_verify_checked_out_release_tag_and_owner_override(tmp_path: Path) -> None:
    subprocess.run(("git", "init", "-b", "main", str(tmp_path)), check=True)
    subprocess.run(("git", "-C", str(tmp_path), "config", "user.name", "Test"), check=True)
    subprocess.run(("git", "-C", str(tmp_path), "config", "user.email", "test@example.com"), check=True)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "2.0.0"\n',
        encoding="utf-8",
    )
    subprocess.run(("git", "-C", str(tmp_path), "add", "."), check=True)
    subprocess.run(("git", "-C", str(tmp_path), "commit", "-m", "release 2.0.0"), check=True)
    subprocess.run(
        (
            "git",
            "-C",
            str(tmp_path),
            "tag",
            "-a",
            "v2.0.0",
            "-m",
            "Release 2.0.0\n\nRelease-Gate: owner-override",
        ),
        check=True,
    )
    sha, tag, version, override = verify_checked_out_release_tag(
        tmp_path,
        requested_version="2.0.0",
    )
    assert len(sha) == 40
    assert tag == "v2.0.0"
    assert version == "2.0.0"
    assert override is True


def test_select_successful_job_baseline_picks_newest_ancestor() -> None:
    runs = (
        AncestorWorkflowRun(run_id=30, head_sha="head"),
        AncestorWorkflowRun(run_id=20, head_sha="unrelated"),
        AncestorWorkflowRun(run_id=10, head_sha="parent"),
    )
    selected = select_successful_job_baseline(
        runs,
        current_head_sha="head",
        job_name="pytest",
        jobs_for_run=lambda rid: (AncestorWorkflowJob("pytest", successful=(rid == 10)),),
        is_ancestor=lambda cand, head: (cand, head) == ("parent", "head"),
    )
    assert selected == AncestorWorkflowRun(run_id=10, head_sha="parent")


def test_r1_assessment_report_projection_and_publish_workflow_discovery(tmp_path: Path) -> None:
    from release_ops.audit.refactor_r1 import R1Comparison, R1Count, R1EmptyReportScope
    from release_ops.readiness import discover_declared_release_workflows

    import json

    empty = R1EmptyReportScope(base="a" * 40, head="b" * 40, changed=("pkg/gone.py",))
    empty_json = json.dumps(empty.to_report(), sort_keys=True)
    assert empty.reason == "no_surviving_changed_python"
    assert empty.increased == ()
    assert '"reason": "no_surviving_changed_python"' in empty_json
    assert '"changed": ["pkg/gone.py"]' in empty_json

    comp = R1Comparison(
        base="a" * 40,
        head="b" * 40,
        changed=("pkg/mod.py",),
        before=(R1Count("mapping_read", "pkg/mod.py", 1),),
        after=(R1Count("mapping_read", "pkg/mod.py", 3),),
    )
    assert comp.increased == (R1Count("mapping_read", "pkg/mod.py", 2),)
    comp_json = json.dumps(comp.to_report(), sort_keys=True)
    assert '"increased": [{"check": "mapping_read", "count": 2, "file": "pkg/mod.py"}]' in comp_json

    assert discover_declared_release_workflows(tmp_path) == ("CI",)
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True, exist_ok=True)
    sha = "a" * 40
    (wf_dir / "publish.yml").write_text(
        f'name: Publish\non: push\njobs:\n  verify:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: OpenHCSDev/release-ops/actions/verify-release-commit@{sha}\n        with:\n          required_workflows: \'["integration-tests.yml", "docs.yml"]\'\n',
        encoding="utf-8",
    )
    assert discover_declared_release_workflows(tmp_path) == ("integration-tests.yml", "docs.yml")
