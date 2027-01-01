"""Verify [tool.release-ops.android] remote_studio = true generates zero-domain-import APK launch."""

from __future__ import annotations

from pathlib import Path

from release_ops.android.spec import RemoteStudioLaunch, discover_android_project_spec


def test_discover_remote_studio_android_spec(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname = 'dqdock'\nversion = '0.14.0'\n"
        "[tool.release-ops.android]\n"
        "title = 'DQDock Studio'\n"
        "package_name = 'dqdock'\n"
        "service_namespace = 'dqdock'\n"
        "remote_studio = true\n",
        encoding="utf-8",
    )
    spec = discover_android_project_spec(tmp_path)
    assert isinstance(spec.launch_mode, RemoteStudioLaunch)
    assert spec.entrypoint.render() == "pyqt_reactive.remote_studio:run_remote_studio_apk"
    assert spec.load_targets == ()
    main_src = spec.launch_mode.synthesize_main_py(spec.enter_environment, spec.title)
    assert "run_remote_studio_apk" in main_src
    assert "dqdock" in main_src
