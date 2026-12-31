"""Unit tests for OpenHCSDev unpinned latest-main first-party dependency enforcement."""

from __future__ import annotations

import io
import json
from collections.abc import Mapping
from pathlib import Path
from urllib.error import HTTPError

import pytest
from packaging.utils import NormalizedName, canonicalize_name
from packaging.version import Version

from release_ops.audit.first_party_deps import (
    DriftedUpstreamMainStatus,
    SyncedUpstreamFirstPartyStatus,
    UpstreamFirstPartyStatus,
    check_first_party_dependencies,
    probe_upstream_first_party_status,
    sync_first_party_dependencies,
)

DEMO_REPOS: Mapping[NormalizedName, str] = {
    canonicalize_name("arraybridge"): "OpenHCSDev/ArrayBridge",
    canonicalize_name("zmqruntime"): "OpenHCSDev/ZMQRuntime",
    canonicalize_name("pyqt-reactive"): "OpenHCSDev/PyQT-reactive",
}


def test_check_first_party_dependencies_rejects_caps_exact_pins_bare_and_stale_floors(
    tmp_path: Path,
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "polystore"\nversion = "0.7.0"\n'
        'dependencies = [\n'
        '    "numpy>=1.26.0",\n'
        '    "arraybridge>=0.5.3,<0.6",\n'
        '    "zmqruntime==0.6.10",\n'
        ']\n\n'
        '[project.optional-dependencies]\n'
        'qt = ["pyqt-reactive"]\n',
        encoding="utf-8",
    )
    versions = {
        canonicalize_name("arraybridge"): Version("0.5.4"),
        canonicalize_name("zmqruntime"): Version("0.7.0"),
        canonicalize_name("pyqt-reactive"): Version("0.11.0"),
    }

    def _synced_probe(pkg: NormalizedName, repo: str) -> UpstreamFirstPartyStatus:
        return SyncedUpstreamFirstPartyStatus(versions[pkg], repo)

    errors = check_first_party_dependencies(
        pyproject,
        repositories=DEMO_REPOS,
        upstream_probe=_synced_probe,
    )
    assert len(errors) == 3
    assert any("manually pins or caps OpenHCSDev package arraybridge (<0.6)" in err for err in errors)
    assert any("manually pins or caps OpenHCSDev package zmqruntime (==0.6.10)" in err for err in errors)
    assert any("omits a version floor for OpenHCSDev package pyqt-reactive" in err for err in errors)

    changes = sync_first_party_dependencies(
        pyproject,
        repositories=DEMO_REPOS,
        upstream_probe=_synced_probe,
    )
    assert len(changes) == 3
    assert (
        check_first_party_dependencies(
            pyproject,
            repositories=DEMO_REPOS,
            upstream_probe=_synced_probe,
        )
        == ()
    )
    rewritten_text = pyproject.read_text(encoding="utf-8")
    assert '"arraybridge>=0.5.4"' in rewritten_text
    assert '"zmqruntime>=0.7.0"' in rewritten_text
    assert '"pyqt-reactive>=0.11.0"' in rewritten_text


def test_check_and_sync_reject_unreleased_upstream_main_commits(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "arraypipe"\nversion = "0.51.0"\n'
        'dependencies = ["arraybridge>=0.5.4"]\n',
        encoding="utf-8",
    )

    def _drifted_probe(pkg: NormalizedName, repo: str) -> UpstreamFirstPartyStatus:
        del pkg
        return DriftedUpstreamMainStatus(
            latest_version=Version("0.5.4"),
            github_repository=repo,
            changed_inputs=("src/arraybridge/wire_frame.py",),
        )

    errors = check_first_party_dependencies(
        pyproject,
        repositories=DEMO_REPOS,
        upstream_probe=_drifted_probe,
    )
    assert len(errors) == 1
    assert "unreleased main commits past PyPI v0.5.4" in errors[0]

    with pytest.raises(RuntimeError, match="unreleased main commits past PyPI v0.5.4"):
        sync_first_party_dependencies(
            pyproject,
            repositories=DEMO_REPOS,
            upstream_probe=_drifted_probe,
        )


def test_probe_upstream_ignores_ci_and_docs_only_commits_on_main() -> None:
    def _reader(url: str, _headers: Mapping[str, str], _timeout: float) -> bytes:
        if "pypi.org" in url:
            return json.dumps({"info": {"version": "0.5.4"}}).encode("utf-8")
        if "api.github.com" in url:
            return json.dumps(
                {
                    "files": [
                        {"filename": ".github/workflows/ci.yml"},
                        {"filename": "docs/index.rst"},
                        {"filename": "README.md"},
                    ]
                }
            ).encode("utf-8")
        raise AssertionError(url)

    status = probe_upstream_first_party_status(
        canonicalize_name("metaclass-registry"),
        "OpenHCSDev/metaclass-registry",
        url_reader=_reader,
    )
    assert status == SyncedUpstreamFirstPartyStatus(
        latest_version=Version("0.5.4"),
        github_repository="OpenHCSDev/metaclass-registry",
    )


def test_probe_upstream_flags_src_changes_or_missing_tag() -> None:
    def _src_drift_reader(url: str, _headers: Mapping[str, str], _timeout: float) -> bytes:
        if "pypi.org" in url:
            return json.dumps({"info": {"version": "0.2.0"}}).encode("utf-8")
        return json.dumps({"files": [{"filename": "src/ui_theme/effects.py"}]}).encode("utf-8")

    drifted = probe_upstream_first_party_status(
        canonicalize_name("ui-theme"),
        "OpenHCSDev/ui-theme",
        url_reader=_src_drift_reader,
    )
    assert drifted == DriftedUpstreamMainStatus(
        latest_version=Version("0.2.0"),
        github_repository="OpenHCSDev/ui-theme",
        changed_inputs=("src/ui_theme/effects.py",),
    )

    def _missing_tag_reader(url: str, _headers: Mapping[str, str], _timeout: float) -> bytes:
        if "pypi.org" in url:
            return json.dumps({"info": {"version": "0.2.0"}}).encode("utf-8")
        raise HTTPError(url, 404, "Not Found", hdrs=None, fp=io.BytesIO(b""))  # type: ignore[arg-type]

    missing_tag = probe_upstream_first_party_status(
        canonicalize_name("ui-theme"),
        "OpenHCSDev/ui-theme",
        url_reader=_missing_tag_reader,
    )
    with pytest.raises(RuntimeError, match="GitHub tag v0.2.0 is missing"):
        missing_tag.require_synced_version("ui-theme")


def test_sync_first_party_dependencies_preserves_single_quoted_markers(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        """[project]
name = "sample-app"
version = "0.1.0"
# Comment with apostrophe: 2.x's API
dependencies = [
    "openhcs-basicpy>=1.3.0; platform_system != 'Darwin' or platform_machine != 'x86_64'",
    "polystore[bioformats]>=0.7.0",
]

[project.optional-dependencies]
viz = [
    "polystore[bioformats]>=0.7.0",
]
""",
        encoding="utf-8",
    )

    def probe(pkg: NormalizedName, repo: str) -> UpstreamFirstPartyStatus:
        versions = {
            canonicalize_name("openhcs-basicpy"): Version("1.3.1"),
            canonicalize_name("polystore"): Version("0.7.1"),
        }
        return SyncedUpstreamFirstPartyStatus(versions[pkg], repo)

    changes = sync_first_party_dependencies(pyproject, upstream_probe=probe)
    assert len(changes) == 3
    rendered = pyproject.read_text(encoding="utf-8")
    assert "\"openhcs-basicpy>=1.3.1; platform_system != 'Darwin' or platform_machine != 'x86_64'\"" in rendered
    assert rendered.count('"polystore[bioformats]>=0.7.1"') == 2
