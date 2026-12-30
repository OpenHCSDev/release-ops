"""End-to-end tests for pyproject.toml Android spec discovery, closure, assembly, bundle-check, and ELF verification."""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

import pytest

from release_ops.android import (
    AndroidPackagingError,
    assemble_android_app_folder,
    check_assembled_android_bundle,
    compute_apk_closure,
    discover_android_project_spec,
    run_full_bundle_check,
    verify_apk_python_version,
    verify_apk_qt_build_ids,
)


def _create_sample_formgen_repo(
    repo_root: Path,
    *,
    body_extra: str = "",
    pyproject_extra: str = "",
) -> None:
    pkg_dir = repo_root / "src" / "demo_studio"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text('"""Demo Studio."""\n\n__version__ = "1.2.3"\n', encoding="utf-8")
    (pkg_dir / "apk_env.py").write_text(
        '"""Isolated APK environment hook."""\n\nimport os\n\ndef enter() -> None:\n    os.environ.setdefault("DEMO_APK_READY", "1")\n',
        encoding="utf-8",
    )
    (pkg_dir / "qt_app.py").write_text(
        '"""Demo Qt mobile client."""\n\nimport json\nimport os\n\ndef launch() -> str:\n    return json.dumps({"ready": os.environ.get("DEMO_APK_READY", "")})\n'
        + body_extra,
        encoding="utf-8",
    )
    (repo_root / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n\n'
        '[project]\nname = "demo-studio"\ndynamic = ["version"]\n\n'
        '[project.gui-scripts]\ndemo-studio = "demo_studio.qt_app:launch"\n\n'
        '[tool.release-ops.android]\ntitle = "Demo Studio"\nenter_callable = "demo_studio.apk_env:enter"\n'
        + pyproject_extra,
        encoding="utf-8",
    )


def test_discover_spec_and_full_bundle_check_prunes_stale_entries(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _create_sample_formgen_repo(repo)

    spec = discover_android_project_spec(repo)
    assert spec.title == "Demo Studio"
    assert spec.package_slug == "demostudio"
    assert spec.package_domain == "org.openhcsdev"
    assert spec.activity_fqcn == "org.openhcsdev.demostudio.FormGenQtActivity"
    assert spec.entrypoint.render() == "demo_studio.qt_app:launch"
    assert spec.enter_environment.render() == "demo_studio.apk_env:enter"

    app_dir = tmp_path / "assembled_app"
    stale_pkg = app_dir / "obsolete_pkg"
    stale_pkg.mkdir(parents=True)
    (stale_pkg / "__init__.py").write_text("x = 1\n", encoding="utf-8")
    (app_dir / "stray.py").write_text("y = 2\n", encoding="utf-8")

    runtime_py = Path(sys.executable)
    resolved_spec, shipped, loaded = run_full_bundle_check(
        repo,
        runtime_python=runtime_py,
        app_dirs=(app_dir,),
    )
    assert resolved_spec.package_slug == "demostudio"
    assert "demo_studio" in shipped
    assert "demo_studio.qt_app" in loaded
    assert not stale_pkg.exists()
    assert not (app_dir / "stray.py").exists()
    assert (app_dir / "main.py").is_file()
    assert (app_dir / "keepalive.aar").is_file()
    assert (
        app_dir
        / "keepalive-src"
        / "java"
        / "org"
        / "openhcsdev"
        / "demostudio"
        / "FormGenQtActivity.java"
    ).is_file()
    with zipfile.ZipFile(app_dir / "keepalive.aar") as aar:
        manifest_xml = aar.read("AndroidManifest.xml").decode("utf-8")
    assert "org.openhcsdev.demostudio.FormGenQtActivity" in manifest_xml
    assert "org.openhcsdev.demostudio.ConnectedService" in manifest_xml


def test_bundle_check_blocks_android_absent_c_extensions_and_unshipped_lazy_imports(
    tmp_path: Path,
) -> None:
    # 1. Eager import of C extensions absent on Android Bionic (_posixshmem, _bz2) must fail closure & -S -B probes
    for ext_mod in ("_posixshmem", "_bz2"):
        bad_eager_repo = tmp_path / f"bad_eager_{ext_mod}"
        _create_sample_formgen_repo(
            bad_eager_repo,
            body_extra=f"\nimport {ext_mod}\n",
        )
        with pytest.raises(AndroidPackagingError, match="Android Python APK omits C extension"):
            run_full_bundle_check(bad_eager_repo, runtime_python=Path(sys.executable))

    # 2. Function-local lazy import of an unshipped heavy package (numpy/zmq) must fail BFS check
    bad_lazy_repo = tmp_path / "bad_lazy"
    _create_sample_formgen_repo(
        bad_lazy_repo,
        body_extra="\ndef hidden_heavy_path() -> object:\n    import unshipped_heavy_cuda_pkg\n    return unshipped_heavy_cuda_pkg\n",
    )
    closure_file = tmp_path / "lazy_closure.json"
    lazy_app = tmp_path / "lazy_app"
    spec = discover_android_project_spec(bad_lazy_repo)
    compute_apk_closure(spec, runtime_python=Path(sys.executable), output_path=closure_file)
    assemble_android_app_folder(
        spec,
        closure_path=closure_file,
        app_dir=lazy_app,
        runtime_python=Path(sys.executable),
    )
    with pytest.raises(AndroidPackagingError, match="NEW LAZY.*unshipped_heavy_cuda_pkg"):
        check_assembled_android_bundle(
            spec,
            app_dir=lazy_app,
            runtime_python=Path(sys.executable),
        )


def test_verify_apk_python_version_and_qt_elf_build_ids(tmp_path: Path) -> None:
    build_id_bytes = bytes.fromhex("0123456789abcdef0123456789abcdef01234567")
    elf_note = b"\x7fELF" + b"\x04\x00\x00\x00\x14\x00\x00\x00\x03\x00\x00\x00GNU\x00" + build_id_bytes

    qt_dir = tmp_path / "qt"
    qt_dir.mkdir()
    (qt_dir / "libQt6Gui_arm64-v8a.so").write_bytes(elf_note + b"toolchain-unstripped")
    (qt_dir / "BUILT").write_text("qt 6.12.0 + patches : Gui\n", encoding="utf-8")

    apk_path = tmp_path / "demostudio-1.2.3-debug.apk"
    with zipfile.ZipFile(apk_path, "w") as apk:
        apk.writestr("lib/arm64-v8a/libpython3.14.so", b"header\x003.14.8\x00footer")
        apk.writestr("lib/arm64-v8a/libQt6Gui_arm64-v8a.so", elf_note + b"apk-stripped")

    verify_apk_python_version(apk_path, "3.14.8")
    stamp = verify_apk_qt_build_ids(apk_path, qt_dir)
    assert stamp == "qt 6.12.0 + patches : Gui"

    with pytest.raises(AndroidPackagingError, match="expected 3.14.2"):
        verify_apk_python_version(apk_path, "3.14.2")
