"""Verify SourceRevision.materialize preserves root pyproject.toml for NRA strata/config."""

from __future__ import annotations

import subprocess
from pathlib import Path

from release_ops.audit.refactor_r1 import StagedSourceRevision


def test_staged_source_revision_materializes_pyproject_toml(tmp_path: Path) -> None:
    repo = tmp_path / "sample_repo"
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "pyproject.toml").write_text(
        "[project]\nname = 'pkg'\nversion = '0.1.0'\n"
        "[tool.nominal-refactor-advisor.strata.core]\nmodules = ['pkg']\n",
        encoding="utf-8",
    )
    (repo / "src" / "pkg" / "__init__.py").write_text("X = 1\n", encoding="utf-8")

    subprocess.run(("git", "init"), cwd=repo, check=True, capture_output=True)
    subprocess.run(("git", "config", "user.email", "ci@openhcs.org"), cwd=repo, check=True)
    subprocess.run(("git", "config", "user.name", "CI"), cwd=repo, check=True)
    subprocess.run(("git", "add", "-A"), cwd=repo, check=True)
    subprocess.run(("git", "commit", "-m", "init"), cwd=repo, check=True, capture_output=True)

    dest = tmp_path / "snapshot"
    dest.mkdir()
    StagedSourceRevision(repo, "HEAD").materialize(dest, ("src",))
    assert (dest / "pyproject.toml").is_file()
    assert "tool.nominal-refactor-advisor.strata.core" in (dest / "pyproject.toml").read_text(
        encoding="utf-8"
    )
    assert (dest / "src" / "pkg" / "__init__.py").is_file()
