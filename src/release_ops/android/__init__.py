"""Shared pyproject.toml-driven Android Qt6 APK assembly, verification, and CI build tooling."""

from __future__ import annotations

from release_ops.android.apk_verify import (
    verify_apk_python_version,
    verify_apk_qt_build_ids,
)
from release_ops.android.assemble import assemble_android_app_folder
from release_ops.android.build import build_android_apk, provision_android_toolchain
from release_ops.android.bundle_check import (
    ANDROID_ABSENT_C_EXTENSIONS,
    ShippedTree,
    check_assembled_android_bundle,
    run_full_bundle_check,
)
from release_ops.android.closure import (
    ClosureManifest,
    ClosurePackageEntry,
    compute_apk_closure,
)
from release_ops.android.spec import (
    AndroidPackagingError,
    AndroidProjectSpec,
    CallableTarget,
    discover_android_project_spec,
)

__all__ = [
    "ANDROID_ABSENT_C_EXTENSIONS",
    "AndroidPackagingError",
    "AndroidProjectSpec",
    "CallableTarget",
    "ClosureManifest",
    "ClosurePackageEntry",
    "ShippedTree",
    "assemble_android_app_folder",
    "build_android_apk",
    "check_assembled_android_bundle",
    "compute_apk_closure",
    "discover_android_project_spec",
    "provision_android_toolchain",
    "run_full_bundle_check",
    "verify_apk_python_version",
    "verify_apk_qt_build_ids",
]
