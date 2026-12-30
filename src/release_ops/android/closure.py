"""Import-closure discovery for Android Qt6 thin-client bundles."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from release_ops.android.recipe_built import probe_script_path
from release_ops.android.spec import (
    ANDROID_ABSENT_C_EXTENSIONS,
    AndroidPackagingError,
    AndroidProjectSpec,
)
from release_ops.boundary import BoundaryDecodeError, BoundaryMap


@dataclass(frozen=True, slots=True)
class ClosurePackageEntry:
    """One top-level Python package or single-file module in the APK closure."""

    name: str
    root: Path


@dataclass(frozen=True, slots=True)
class ClosureManifest:
    """Typed import closure traced from an application's Android startup path."""

    packages: tuple[ClosurePackageEntry, ...]
    made_at_runtime: tuple[str, ...]

    @property
    def import_names(self) -> frozenset[str]:
        return frozenset(entry.name for entry in self.packages)

    @classmethod
    def from_json_file(cls, path: Path) -> ClosureManifest:
        try:
            doc = BoundaryMap.from_json(
                path.read_text(encoding="utf-8"),
                context=f"closure manifest {path}",
            )
            entries = tuple(
                ClosurePackageEntry(
                    name=item.require_str("name", non_empty=True),
                    root=Path(item.require_str("root", non_empty=True)),
                )
                for item in doc.optional_map_tuple("packages")
            )
            runtime_names = doc.optional_str_tuple("made_at_runtime")
        except (OSError, BoundaryDecodeError) as exc:
            raise AndroidPackagingError(f"Invalid closure manifest {path}: {exc}") from exc
        return cls(packages=entries, made_at_runtime=runtime_names)


def compute_apk_closure(
    spec: AndroidProjectSpec,
    *,
    runtime_python: Path,
    output_path: Path,
) -> ClosureManifest:
    """Execute ``spec``'s startup & DeclaredFamily discovery in an isolated temp environment."""
    resolved_python = runtime_python.absolute()
    if not resolved_python.is_file():
        raise AndroidPackagingError(f"Runtime Python executable not found: {resolved_python}")

    with TemporaryDirectory(prefix="openhcs-android-closure-") as temp_root:
        kept_dir = Path(temp_root) / "kept"
        scratch_app = kept_dir / "app"
        scratch_app.mkdir(parents=True, exist_ok=True)
        (scratch_app / "cacert.pem").write_text("", encoding="utf-8")

        cli_args: list[str] = [
            str(resolved_python),
            str(probe_script_path()),
            "closure",
            "--enter",
            spec.enter_environment.render(),
            "--entrypoint",
            spec.entrypoint.render(),
            "--own-import-package",
            spec.identity.import_package_name,
            "--output",
            str(output_path.resolve()),
        ]
        for ext_name in ANDROID_ABSENT_C_EXTENSIONS:
            cli_args.extend(("--blocked", ext_name))
        for search_path in spec.source_search_paths():
            cli_args.extend(("--search-path", str(search_path)))
        for load_target in spec.load_targets:
            cli_args.extend(("--load-target", load_target.render()))
        for family in spec.acquire_families:
            cli_args.extend(("--acquire-family", family.render()))

        child_env = dict(os.environ.items()) | {
            "OPENHCS_APK_APP_DIR": str(scratch_app),
            "HOME": str(kept_dir / "home"),
            "XDG_STATE_HOME": str(kept_dir / "state"),
            "XDG_CONFIG_HOME": str(kept_dir / "config"),
            "QT_QPA_PLATFORM": "offscreen",
        }
        proc = subprocess.run(
            tuple(cli_args),
            cwd=str(spec.identity.repository_root),
            env=child_env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip()
            raise AndroidPackagingError(
                f"Android closure probe failed for {spec.identity.package_name}:\n{detail}"
            )

    return ClosureManifest.from_json_file(output_path.resolve())
