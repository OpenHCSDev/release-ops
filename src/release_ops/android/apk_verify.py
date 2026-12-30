"""ELF binary verification for built Android APKs (CPython version & patched Qt6 GNU build IDs)."""

from __future__ import annotations

import re
import zipfile
from pathlib import Path

from release_ops.android.spec import AndroidPackagingError

LIBPYTHON_MEMBER_RE = re.compile(r"lib/[^/]+/libpython3\.\d+\.so")
C_PY_VERSION_RE = re.compile(rb"\x00(3\.\d+\.\d+)\x00")
ELF_GNU_BUILD_ID_RE = re.compile(
    rb"\x04\x00\x00\x00\x14\x00\x00\x00\x03\x00\x00\x00GNU\x00(.{20})",
    re.DOTALL,
)


def _extract_gnu_build_id(elf_bytes: bytes, label: str) -> str:
    for match in ELF_GNU_BUILD_ID_RE.finditer(elf_bytes):
        return match.group(1).hex()
    raise AndroidPackagingError(f"{label} carries no NT_GNU_BUILD_ID ELF note.")


def verify_apk_python_version(apk_path: Path, expected_version: str) -> None:
    """Ensure ``apk_path`` embeds the exact CPython ``expected_version`` shared library."""
    resolved_apk = apk_path.resolve()
    wanted = expected_version.strip().encode("ascii")
    with zipfile.ZipFile(resolved_apk) as archive:
        members = [
            name for name in archive.namelist() if LIBPYTHON_MEMBER_RE.fullmatch(name)
        ]
        if not members:
            raise AndroidPackagingError(f"{resolved_apk} contains no libpython3.*.so.")
        for member in members:
            found = set(C_PY_VERSION_RE.findall(archive.read(member)))
            if found != {wanted}:
                decoded = sorted(item.decode("ascii", errors="replace") for item in found)
                raise AndroidPackagingError(
                    f"{member} in {resolved_apk.name} embeds Python {decoded}, expected {expected_version}."
                )


def verify_apk_qt_build_ids(apk_path: Path, qt_dir: Path) -> str:
    """Ensure every ``libQt6*.so`` built in ``qt_dir`` matches the APK's ELF GNU build ID."""
    resolved_apk = apk_path.resolve()
    resolved_qt = qt_dir.resolve()
    libraries = sorted(resolved_qt.glob("*.so"))
    if not libraries:
        raise AndroidPackagingError(f"{resolved_qt} contains no built Qt .so libraries.")

    with zipfile.ZipFile(resolved_apk) as archive:
        names = archive.namelist()
        for library in libraries:
            pattern = re.compile(rf"lib/[^/]+/{re.escape(library.name)}")
            packaged = [name for name in names if pattern.fullmatch(name)]
            if not packaged:
                raise AndroidPackagingError(
                    f"{resolved_apk.name} is missing {library.name}."
                )
            wanted_id = _extract_gnu_build_id(library.read_bytes(), str(library))
            for member in packaged:
                actual_id = _extract_gnu_build_id(archive.read(member), member)
                if actual_id != wanted_id:
                    raise AndroidPackagingError(
                        f"{member} GNU build ID {actual_id} does not match toolchain {library} ({wanted_id})."
                    )

    stamp_file = resolved_qt / "BUILT"
    stamp_header = (
        stamp_file.read_text(encoding="utf-8").splitlines()[0]
        if stamp_file.is_file()
        else resolved_qt.as_posix()
    )
    return stamp_header
