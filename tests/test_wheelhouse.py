"""Unit tests for wheelhouse source selection, published requirement decoding, and local listing."""

from __future__ import annotations

from pathlib import Path
from zipfile import ZipFile

import pytest

from release_ops.cli import main
from release_ops.wheelhouse import (
    BuildRootWheel,
    PrebuiltRootWheel,
    decode_published_wheel_requirements,
    select_root_wheel_source,
)


def _write_clean_wheel(wheel_path: Path, pkg: str, ver: str) -> None:
    with ZipFile(wheel_path, "w") as zf:
        zf.writestr(f"{pkg}/__init__.py", f"__version__ = '{ver}'\n")
        zf.writestr(
            f"{pkg}-{ver}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: {pkg}\nVersion: {ver}\n",
        )
        zf.writestr(f"{pkg}-{ver}.dist-info/RECORD", "")


def test_select_root_wheel_source_and_decode_requirements(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo-app"\nversion = "1.0.0"\ndependencies = ["leaf-pkg>=0.2.0"]\n',
        encoding="utf-8",
    )
    leaf = tmp_path / "external" / "leaf-pkg"
    leaf.mkdir(parents=True)
    (leaf / "pyproject.toml").write_text(
        '[project]\nname = "leaf-pkg"\nversion = "0.2.0"\ndependencies = []\n',
        encoding="utf-8",
    )

    build_src = select_root_wheel_source(tmp_path)
    assert isinstance(build_src, BuildRootWheel)

    wheel_file = tmp_path / "demo_app-1.0.0-py3-none-any.whl"
    _write_clean_wheel(wheel_file, "demo_app", "1.0.0")
    prebuilt = select_root_wheel_source(tmp_path, wheel_file)
    assert isinstance(prebuilt, PrebuiltRootWheel)
    assert prebuilt.resolve_validated_wheel(tmp_path) == wheel_file.resolve()

    reqs = decode_published_wheel_requirements('["https://files.pythonhosted.org/leaf.whl#sha256=abc"]')
    assert reqs == ("https://files.pythonhosted.org/leaf.whl#sha256=abc",)
    with pytest.raises(ValueError):
        decode_published_wheel_requirements('{"bad": 1}')

    assert main(["list-local-projects", "--root", str(tmp_path)]) == 0
    assert capsys.readouterr().out.strip() == str(leaf.resolve())
