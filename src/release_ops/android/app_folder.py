"""Declared non-package entries inside an assembled Android buildozer application directory."""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path

from release_ops.android.spec import AndroidProjectSpec


@dataclass(frozen=True, slots=True)
class AppFolderEntry:
    """One non-closure file or directory permitted inside the assembled APK folder."""

    pattern: str
    written_by: str
    ships: bool
    folder: bool = False


BUILD_CACHE_ENTRY = AppFolderEntry(
    pattern=".buildozer",
    written_by="buildozer cache",
    ships=False,
    folder=True,
)

STATIC_APP_ENTRIES: tuple[AppFolderEntry, ...] = (
    AppFolderEntry("main.py", "assemble: synthesized APK entry point", ships=True),
    AppFolderEntry("profile.json", "assemble: initial held UI profile", ships=True),
    AppFolderEntry("cacert.pem", "assemble: TLS CA bundle", ships=True),
    AppFolderEntry("wal", "assemble: optional pywal palette directory", ships=True, folder=True),
    AppFolderEntry("__pycache__", "assemble: top-level module bytecode", ships=True, folder=True),
    AppFolderEntry("*.dist-info", "assemble: PEP 376 distribution metadata", ships=True, folder=True),
    AppFolderEntry("jar", "assemble: extracted PySide6 Android jars", ships=False, folder=True),
    AppFolderEntry("p4a-recipes", "assemble: rendered python-for-android recipes", ships=False, folder=True),
    AppFolderEntry("keepalive-src", "assemble: rendered keep-alive Java sources", ships=False, folder=True),
    AppFolderEntry("buildozer.spec", "assemble: rendered buildozer configuration", ships=False),
    AppFolderEntry("keepalive.aar", "assemble: merged keep-alive AndroidManifest AAR", ships=False),
    AppFolderEntry("closure.json", "closure: traced import closure manifest", ships=False),
    AppFolderEntry(".build.lock", "build: concurrent buildozer flock", ships=False),
    AppFolderEntry("build.log", "build: buildozer execution log", ships=False),
    BUILD_CACHE_ENTRY,
    AppFolderEntry("bin", "buildozer: default output folder", ships=False, folder=True),
)


def declared_entries(spec: AndroidProjectSpec) -> tuple[AppFolderEntry, ...]:
    return (
        *STATIC_APP_ENTRIES,
        AppFolderEntry(spec.apk_glob, "buildozer: built APK output", ships=False),
    )


def is_declared_entry(name: str, spec: AndroidProjectSpec) -> bool:
    return any(fnmatch(name, entry.pattern) for entry in declared_entries(spec))


def stale_entries(
    app_dir: Path,
    closure_names: frozenset[str],
    spec: AndroidProjectSpec,
) -> tuple[Path, ...]:
    if not app_dir.is_dir():
        return ()
    return tuple(
        sorted(
            path
            for path in app_dir.iterdir()
            if path.name not in closure_names and not is_declared_entry(path.name, spec)
        )
    )


def excluded_folders_csv(spec: AndroidProjectSpec) -> str:
    return ", ".join(
        entry.pattern
        for entry in declared_entries(spec)
        if entry.folder and not entry.ships
    )


def excluded_files_csv(spec: AndroidProjectSpec) -> str:
    return ", ".join(
        entry.pattern
        for entry in declared_entries(spec)
        if not entry.folder and not entry.ships
    )
