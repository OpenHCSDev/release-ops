"""End-to-end Android SDK/Qt6 toolchain provisioning and buildozer APK builder."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from release_ops.android.apk_verify import (
    verify_apk_python_version,
    verify_apk_qt_build_ids,
)
from release_ops.android.assemble import assemble_android_app_folder
from release_ops.android.bundle_check import check_assembled_android_bundle
from release_ops.android.closure import compute_apk_closure
from release_ops.android.recipe_built import assets_root
from release_ops.android.spec import AndroidPackagingError, AndroidProjectSpec


@contextmanager
def _exclusive_build_lock(lock_file: Path) -> Iterator[None]:
    with lock_file.open("w", encoding="utf-8") as lock_handle:
        if os.name == "posix":
            import fcntl

            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        yield


def provision_android_toolchain(toolchain_dir: Path) -> None:
    """Provision Android SDK 35, NDKs, PySide6 6.12.0 wheels, buildozer, and patched libQt6Gui."""
    script = assets_root() / "toolchain.sh"
    subprocess.run((str(script), str(toolchain_dir.resolve())), check=True)


def _query_python_version(runtime_python: Path) -> str:
    proc = subprocess.run(
        (str(runtime_python), "-c", "import platform; print(platform.python_version())"),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def build_android_apk(
    spec: AndroidProjectSpec,
    *,
    runtime_python: Path,
    toolchain_dir: Path,
    app_dir: Path,
    profile_paths: tuple[Path, ...] = (),
) -> Path:
    """Assemble, bundle-check, run buildozer android debug, and ELF-verify the resulting APK."""
    resolved_runtime = runtime_python.absolute()
    resolved_toolchain = toolchain_dir.resolve()
    resolved_app = app_dir.resolve()
    resolved_app.mkdir(parents=True, exist_ok=True)

    with _exclusive_build_lock(resolved_app / ".build.lock"):

        sdk_dir = resolved_toolchain / "sdk"
        legacy_sdkm = sdk_dir / "tools" / "bin" / "sdkmanager"
        cmdline_sdkm = sdk_dir / "cmdline-tools" / "latest" / "bin" / "sdkmanager"
        if not legacy_sdkm.is_file():
            if not cmdline_sdkm.is_file():
                raise AndroidPackagingError(
                    f"Missing Android SDK in {sdk_dir}; run 'release-ops android toolchain --toolchain-dir {resolved_toolchain}'."
                )
            tools_link = sdk_dir / "tools"
            if not tools_link.exists():
                tools_link.symlink_to(Path("cmdline-tools") / "latest")

        subprocess.run(
            (str(assets_root() / "qt_libs.sh"), str(resolved_toolchain)),
            check=True,
        )

        closure_path = resolved_app / "closure.json"
        compute_apk_closure(spec, runtime_python=resolved_runtime, output_path=closure_path)
        assemble_android_app_folder(
            spec,
            closure_path=closure_path,
            app_dir=resolved_app,
            runtime_python=resolved_runtime,
            toolchain_dirs=(resolved_toolchain,),
            profile_paths=profile_paths,
        )
        check_assembled_android_bundle(
            spec,
            app_dir=resolved_app,
            runtime_python=resolved_runtime,
        )

        python_version = _query_python_version(resolved_runtime)
        buildozer_bin = resolved_toolchain / "venv314" / "bin" / "buildozer"
        if not buildozer_bin.is_file():
            raise AndroidPackagingError(f"Missing buildozer binary: {buildozer_bin}")

        env_snapshot = dict(os.environ.items())
        xdg_cfg = env_snapshot.get("XDG_CONFIG_HOME", "").strip() or str(Path.home() / ".config")
        current_path = env_snapshot.get("PATH", "")
        build_env = env_snapshot | {
            "XDG_CONFIG_HOME": xdg_cfg,
            "VIRTUAL_ENV": str(resolved_toolchain / "venv314"),
            "PATH": f"{resolved_toolchain / 'venv314' / 'bin'}:{current_path}",
        }

        build_log = resolved_app / "build.log"
        with build_log.open("w", encoding="utf-8") as log_out:
            proc = subprocess.run(
                (str(buildozer_bin), "android", "debug"),
                cwd=str(resolved_app),
                env=build_env,
                stdout=log_out,
                stderr=subprocess.STDOUT,
                timeout=3000,
                check=False,
            )
        if proc.returncode != 0:
            tail = "\n".join(build_log.read_text(encoding="utf-8", errors="replace").splitlines()[-35:])
            raise AndroidPackagingError(f"buildozer android debug failed:\n{tail}")

        apks = sorted(
            resolved_app.glob(spec.debug_apk_glob),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if not apks:
            raise AndroidPackagingError(
                f"buildozer completed without producing {spec.debug_apk_glob} in {resolved_app}."
            )
        built_apk = apks[0]
        verify_apk_python_version(built_apk, python_version)
        verify_apk_qt_build_ids(built_apk, resolved_toolchain / "qt")
        return built_apk
