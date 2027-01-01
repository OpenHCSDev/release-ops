"""Unit tests for PyPI release probes, wheel deployment audits, and Windows wheel signing."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

from release_ops.audit.wheel_deployment import validate_wheel_deployment
from release_ops.desktop.wheel_signing import sign_wheel
from release_ops.pypi import (
    materialize_release_files,
    probe_release,
    release_project_apply,
    release_project_resolve,
    validate_local_floors,
)


def _build_minimal_wheel(wheel_path: Path, files: dict[str, bytes]) -> None:
    with ZipFile(wheel_path, "w") as zf:
        record_lines: list[str] = []
        for member, payload in files.items():
            zf.writestr(member, payload)
            record_lines.append(f"{member},sha256=dummy,{len(payload)}")
        record_lines.append("demo-0.1.0.dist-info/RECORD,,")
        zf.writestr("demo-0.1.0.dist-info/RECORD", "\n".join(record_lines) + "\n")


def test_wheel_deployment_catches_developer_home_paths_and_accepts_clean_wheel(
    tmp_path: Path,
) -> None:
    clean_wheel = tmp_path / "demo-0.1.0-py3-none-any.whl"
    _build_minimal_wheel(
        clean_wheel,
        {
            "demo/__init__.py": b"__version__ = '0.1.0'\n",
            "demo-0.1.0.dist-info/METADATA": b"Metadata-Version: 2.1\nName: demo\nVersion: 0.1.0\n",
        },
    )
    assert validate_wheel_deployment(clean_wheel) == ()

    leaked_wheel = tmp_path / "leaked-0.1.0-py3-none-any.whl"
    _build_minimal_wheel(
        leaked_wheel,
        {
            "demo/__init__.py": b"BAD = '/home/" + b"alice/secret.txt'\n",
            "demo-0.1.0.dist-info/METADATA": b"Metadata-Version: 2.1\nName: demo\nVersion: 0.1.0\n",
        },
    )
    errors = validate_wheel_deployment(leaked_wheel)
    assert len(errors) == 1
    assert "developer-home paths" in errors[0]


def test_sign_windows_wheel_updates_native_binary_and_record_digest(
    tmp_path: Path,
) -> None:
    wheel_path = tmp_path / "demo-0.1.0-cp312-cp312-win_amd64.whl"
    _build_minimal_wheel(
        wheel_path,
        {
            "demo/__init__.py": b"x = 1\n",
            "demo/_fast.pyd": b"UNSIGNED_PE",
            "demo-0.1.0.dist-info/METADATA": b"Metadata-Version: 2.1\nName: demo\nVersion: 0.1.0\n",
        },
    )

    def _fake_signer(binary_path: Path) -> None:
        binary_path.write_bytes(binary_path.read_bytes() + b"_SIGNED")

    signed_members = sign_wheel(wheel_path, signer=_fake_signer)
    assert signed_members == ("demo/_fast.pyd",)
    with ZipFile(wheel_path) as zf:
        assert zf.read("demo/_fast.pyd") == b"UNSIGNED_PE_SIGNED"
        record_text = zf.read("demo-0.1.0.dist-info/RECORD").decode("utf-8")
        assert "demo/_fast.pyd,sha256=" in record_text
        assert "demo/_fast.pyd,sha256=dummy" not in record_text


def test_pypi_probe_and_materialize_verify_sha256(tmp_path: Path) -> None:
    wheel_bytes = b"PK_FAKE_WHEEL"
    wheel_sha = hashlib.sha256(wheel_bytes).hexdigest()
    wheel_name = "demo-1.0.0-py3-none-any.whl"
    wheel_url = f"https://files.pythonhosted.org/packages/demo/{wheel_name}"
    metadata_json = json.dumps(
        {
            "info": {"version": "1.0.0"},
            "urls": [
                {
                    "filename": wheel_name,
                    "url": wheel_url,
                    "digests": {"sha256": wheel_sha},
                }
            ],
        }
    ).encode("utf-8")
    simple_html = f'<a href="{wheel_url}#sha256={wheel_sha}">{wheel_name}</a>'.encode("utf-8")

    def _fetcher(url: str, _timeout: float) -> bytes:
        if url.endswith("/json"):
            return metadata_json
        if "/simple/" in url:
            return simple_html
        if url == wheel_url:
            return wheel_bytes
        raise AssertionError(f"Unexpected URL {url}")

    probe = probe_release("demo", "1.0.0", fetcher=_fetcher)
    assert probe.failure_diagnostics("demo==1.0.0") == ()
    assert probe.require_wheel_url() == f"{wheel_url}#sha256={wheel_sha}"

    out_dir = tmp_path / "dist"
    files = materialize_release_files("demo", "1.0.0", out_dir, fetcher=_fetcher)
    assert files == (out_dir / wheel_name,)
    assert (out_dir / wheel_name).read_bytes() == wheel_bytes


def test_first_party_floor_validation_and_pin_apply(tmp_path: Path) -> None:
    sub_dir = tmp_path / "external" / "leaf-pkg"
    sub_dir.mkdir(parents=True)
    (sub_dir / "pyproject.toml").write_text(
        '[project]\nname = "leaf-pkg"\nversion = "0.4.2"\ndependencies = []\n',
        encoding="utf-8",
    )
    root_pyproject = tmp_path / "pyproject.toml"
    root_pyproject.write_text(
        '[build-system]\nrequires = ["hatchling", "leaf-pkg"]\nbuild-backend = "hatchling.build"\n\n'
        '[project]\nname = "host-app"\nversion = "1.0.0"\ndependencies = [\n'
        '    "leaf-pkg; platform_system != \'Darwin\'",\n    "PyYAML>=6.0",\n]\n\n'
        '[project.optional-dependencies]\nextra = ["leaf-pkg[viz]"]\n',
        encoding="utf-8",
    )
    assert validate_local_floors(tmp_path) == ()
    pins = release_project_resolve(root_pyproject)
    assert pins == {"leaf-pkg": "0.4.2"}
    release_project_apply(root_pyproject, pins)
    rendered = root_pyproject.read_text(encoding="utf-8")
    assert '"leaf-pkg>=0.4.2"' in rendered
    assert '"leaf-pkg>=0.4.2; platform_system != \'Darwin\'"' in rendered
    assert '"leaf-pkg[viz]>=0.4.2"' in rendered
    assert len(validate_local_floors(tmp_path)) == 1
