"""Unit tests for OpenHCSDev zero-manual-pin enforcement, CI live-main overrides, and ephemeral release floor stamping."""

from __future__ import annotations

import io
import json
from collections.abc import Mapping
from pathlib import Path
from urllib.error import HTTPError
from zipfile import ZipFile

import pytest
from packaging.utils import NormalizedName, canonicalize_name
from packaging.version import Version

from release_ops.audit.first_party_deps import (
    DriftedUpstreamMainStatus,
    SyncedUpstreamFirstPartyStatus,
    UpstreamFirstPartyStatus,
    build_release_distributions,
    check_first_party_dependencies,
    first_party_main_override_lines,
    probe_upstream_first_party_status,
    stamp_first_party_release_floors,
    unpin_first_party_dependencies,
)

DEMO_REPOS: Mapping[NormalizedName, str] = {
    canonicalize_name("arraybridge"): "OpenHCSDev/ArrayBridge",
    canonicalize_name("arraypipe"): "OpenHCSDev/arraypipe",
    canonicalize_name("zmqruntime"): "OpenHCSDev/ZMQRuntime",
    canonicalize_name("pyqt-reactive"): "OpenHCSDev/PyQT-reactive",
}


def test_check_first_party_dependencies_forbids_manual_version_and_uv_rev_pins(
    tmp_path: Path,
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "polystore"\nversion = "0.7.1"\n'
        'dependencies = [\n'
        '    "numpy>=1.26.0",\n'
        '    "arraybridge>=0.5.5",\n'
        '    "zmqruntime==0.8.2",\n'
        ']\n\n'
        '[project.optional-dependencies]\n'
        'qt = ["pyqt-reactive"]\n\n'
        '[tool.uv.sources]\n'
        'arraypipe = { git = "https://github.com/OpenHCSDev/arraypipe", rev = "deadbeef" }\n',
        encoding="utf-8",
    )

    errors = check_first_party_dependencies(pyproject, repositories=DEMO_REPOS)
    assert len(errors) == 4
    assert any("arraybridge>=0.5.5" in e and "manually specifies version" in e for e in errors)
    assert any("zmqruntime==0.8.2" in e and "manually specifies version" in e for e in errors)
    assert any("rev='deadbeef' pin is forbidden" in e for e in errors)
    assert any("must specify branch = 'main'" in e for e in errors)


def test_unpin_first_party_dependencies_preserves_extras_and_markers(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "openhcs"\nversion = "0.4.0"\n'
        'dependencies = [\n'
        '    "numpy>=1.26.0",\n'
        '    "arraypipe[mcp,qt]>=0.52.1",\n'
        "    \"pyqt-reactive>=0.12.2; sys_platform != 'win32'\",\n"
        ']\n',
        encoding="utf-8",
    )

    changes = unpin_first_party_dependencies(pyproject, repositories=DEMO_REPOS)
    assert len(changes) == 2
    assert check_first_party_dependencies(pyproject, repositories=DEMO_REPOS) == ()
    content = pyproject.read_text(encoding="utf-8")
    assert '"numpy>=1.26.0"' in content
    assert '"arraypipe[mcp,qt]"' in content
    assert "pyqt-reactive; sys_platform != 'win32'" in content


def test_first_party_main_override_lines_preserves_extras_and_excludes_self(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "arraybridge"\nversion = "0.5.5"\n'
        'dependencies = ["arraypipe[mcp,qt]", "zmqruntime"]\n',
        encoding="utf-8",
    )
    lines = first_party_main_override_lines(pyproject, repositories=DEMO_REPOS)
    assert not any(line.startswith("arraybridge ") for line in lines)
    assert "arraypipe[mcp,qt] @ git+https://github.com/OpenHCSDev/arraypipe.git@main" in lines
    assert "zmqruntime @ git+https://github.com/OpenHCSDev/ZMQRuntime.git@main" in lines


def test_build_release_distributions_stamps_wheel_metadata_and_restores_git_pyproject(
    tmp_path: Path,
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    original = (
        '[project]\nname = "polystore"\nversion = "0.7.2"\n'
        'dependencies = [\n'
        '    "numpy>=1.26.0",\n'
        '    "arraybridge",\n'
        '    "arraypipe[mcp]",\n'
        ']\n'
    )
    pyproject.write_text(original, encoding="utf-8")

    versions = {
        canonicalize_name("arraybridge"): Version("0.5.5"),
        canonicalize_name("arraypipe"): Version("0.52.1"),
    }

    def _synced_probe(pkg: NormalizedName, repo: str) -> UpstreamFirstPartyStatus:
        return SyncedUpstreamFirstPartyStatus(versions[pkg], repo)

    seen_during_build: list[str] = []

    def _fake_builder(src_root: Path, out_dir: Path) -> None:
        in_build_toml = (src_root / "pyproject.toml").read_text(encoding="utf-8")
        seen_during_build.append(in_build_toml)
        whl = out_dir / "polystore-0.7.2-py3-none-any.whl"
        with ZipFile(whl, "w") as zf:
            zf.writestr(
                "polystore-0.7.2.dist-info/METADATA",
                "Metadata-Version: 2.1\nName: polystore\nVersion: 0.7.2\n"
                "Requires-Dist: numpy>=1.26.0\n"
                "Requires-Dist: arraybridge>=0.5.5\n"
                "Requires-Dist: arraypipe[mcp]>=0.52.1\n",
            )

    stamped = build_release_distributions(
        tmp_path,
        repositories=DEMO_REPOS,
        upstream_probe=_synced_probe,
        builder=_fake_builder,
    )
    assert stamped == ("arraybridge -> arraybridge>=0.5.5", "arraypipe[mcp] -> arraypipe[mcp]>=0.52.1")
    assert '"arraybridge>=0.5.5"' in seen_during_build[0]
    assert '"arraypipe[mcp]>=0.52.1"' in seen_during_build[0]
    # pyproject.toml on disk MUST be restored byte-for-byte to bare unpinned form
    assert pyproject.read_text(encoding="utf-8") == original


def test_build_release_distributions_refuses_drifted_upstream_without_release_token(
    tmp_path: Path,
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "polystore"\nversion = "0.7.2"\ndependencies = ["arraybridge"]\n',
        encoding="utf-8",
    )

    def _drifted_probe(pkg: NormalizedName, repo: str) -> UpstreamFirstPartyStatus:
        del pkg
        return DriftedUpstreamMainStatus(Version("0.5.5"), repo, ("src/arraybridge/core.py",))

    with pytest.raises(RuntimeError, match="unreleased main commits"):
        build_release_distributions(
            tmp_path,
            auto_release_upstream=False,
            repositories=DEMO_REPOS,
            upstream_probe=_drifted_probe,
        )


def test_probe_upstream_first_party_status_detects_published_input_drift() -> None:
    def _reader(url: str, _headers: Mapping[str, str], _timeout: float) -> bytes:
        if "pypi.org" in url:
            return json.dumps({"info": {"version": "0.8.2"}}).encode("utf-8")
        if "/compare/v0.8.2...main" in url:
            return json.dumps(
                {"files": [{"filename": "README.md"}, {"filename": "src/zmqruntime/core.py"}]}
            ).encode("utf-8")
        raise HTTPError(url, 404, "not found", None, io.BytesIO(b""))  # type: ignore[arg-type]

    status = probe_upstream_first_party_status(
        canonicalize_name("zmqruntime"),
        "OpenHCSDev/ZMQRuntime",
        url_reader=_reader,
    )
    assert isinstance(status, DriftedUpstreamMainStatus)
    assert status.changed_inputs == ("src/zmqruntime/core.py",)


def test_stamp_first_party_release_floors_preserves_single_quoted_markers(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "openhcs"\nversion = "0.4.0"\n'
        'dependencies = [\n'
        "    \"pyqt-reactive; sys_platform != 'win32'\",\n"
        ']\n',
        encoding="utf-8",
    )

    def _probe(_pkg: NormalizedName, repo: str) -> UpstreamFirstPartyStatus:
        return SyncedUpstreamFirstPartyStatus(Version("0.12.2"), repo)

    changes = stamp_first_party_release_floors(
        pyproject,
        repositories=DEMO_REPOS,
        upstream_probe=_probe,
    )
    assert changes == (
        "pyqt-reactive; sys_platform != 'win32' -> pyqt-reactive>=0.12.2; sys_platform != 'win32'",
    )



def test_canonical_clean_core_branch_admitted_in_uv_sources(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        """[project]
name = "demo-consumer"
version = "0.1.0"
dependencies = ["nominal-refactor-advisor", "dqdock"]

[tool.uv.sources]
nominal-refactor-advisor = { git = "https://github.com/OpenHCSDev/NominalRefactorAdvisor", branch = "salvage/clean-core" }
dqdock = { git = "https://github.com/OpenHCSDev/DQDock", branch = "salvage/clean-core" }
""",
        encoding="utf-8",
    )
    assert check_first_party_dependencies(pyproject) == ()
