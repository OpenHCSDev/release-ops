"""Unit tests for nominal package identity and version-authority resolution."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from packaging.version import Version

from release_ops.cli import main
from release_ops.versioning import (
    ModuleDunderVersion,
    Pep621StaticVersion,
    VersionAuthorityError,
    bump_project_version,
    discover_project_identity,
)


def test_pep621_static_version_roundtrip(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "demo-pkg"\nversion = "1.2.3"\ndependencies = ["packaging==24.0"]\n\n[tool.demo]\nversion = "9.9.9"\n',
        encoding="utf-8",
    )
    identity = discover_project_identity(tmp_path)
    assert identity.package_name == "demo-pkg"
    assert str(identity.canonical_name) == "demo-pkg"
    assert isinstance(identity.authority, Pep621StaticVersion)
    assert identity.version == Version("1.2.3")

    new_version, owning_path = bump_project_version(tmp_path)
    assert new_version == Version("1.2.4")
    assert owning_path == pyproject
    text = pyproject.read_text(encoding="utf-8")
    assert 'version = "1.2.4"' in text
    assert 'version = "9.9.9"' in text


def test_hatch_dynamic_dunder_version_roundtrip_and_git_commit(tmp_path: Path) -> None:
    subprocess.run(("git", "init", "-b", "main", str(tmp_path)), check=True)
    subprocess.run(("git", "-C", str(tmp_path), "config", "user.name", "Test"), check=True)
    subprocess.run(("git", "-C", str(tmp_path), "config", "user.email", "test@example.com"), check=True)

    pkg_init = tmp_path / "src" / "sample_lib" / "__init__.py"
    pkg_init.parent.mkdir(parents=True)
    pkg_init.write_text('"""Sample."""\n\n__version__ = "0.5.4"\n', encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "sample-lib"\ndynamic = ["version"]\n\n[tool.hatch.version]\npath = "src/sample_lib/__init__.py"\n',
        encoding="utf-8",
    )
    subprocess.run(("git", "-C", str(tmp_path), "add", "."), check=True)
    subprocess.run(("git", "-C", str(tmp_path), "commit", "-m", "init"), check=True)

    identity = discover_project_identity(tmp_path)
    assert isinstance(identity.authority, ModuleDunderVersion)
    assert identity.version == Version("0.5.4")

    assert main(["version", "--root", str(tmp_path), "bump", "0.6.0", "--commit"]) == 0
    assert discover_project_identity(tmp_path).version == Version("0.6.0")
    last_msg = subprocess.run(
        ("git", "-C", str(tmp_path), "log", "-1", "--pretty=%s"),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert last_msg == "chore(release): bump version to 0.6.0"

    with pytest.raises(VersionAuthorityError):
        bump_project_version(tmp_path, "0.5.9")


def test_stage_ci_candidate_version_supports_pep621_and_dunder(tmp_path: Path) -> None:
    pep_dir = tmp_path / "pep"
    pep_dir.mkdir()
    (pep_dir / "pyproject.toml").write_text(
        '[project]\nname = "pep-app"\nversion = "0.8.16"\n',
        encoding="utf-8",
    )
    assert main(["version", "--root", str(pep_dir), "stage-candidate", "--run-id", "52215"]) == 0
    assert discover_project_identity(pep_dir).version == Version("0.8.16.dev52215")

    dunder_dir = tmp_path / "dunder"
    pkg = dunder_dir / "openhcs"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text('__version__ = "0.8.16"\n', encoding="utf-8")
    (dunder_dir / "pyproject.toml").write_text(
        '[project]\nname = "openhcs"\ndynamic = ["version"]\n',
        encoding="utf-8",
    )
    assert main(["version", "--root", str(dunder_dir), "stage-candidate", "--run-id", "999"]) == 0
    assert discover_project_identity(dunder_dir).version == Version("0.8.16.dev999")
