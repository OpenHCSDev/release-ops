"""Standalone stdlib-only runtime probe executed inside target Python environments."""

from __future__ import annotations

import argparse
import compileall
import importlib
import importlib.abc
import importlib.machinery
import importlib.metadata
import json
import platform
import py_compile
import sys
import sysconfig
from abc import ABC, abstractmethod
from dataclasses import dataclass
from operator import attrgetter
from pathlib import Path
from types import ModuleType


def _spec_file_origin(spec: importlib.machinery.ModuleSpec) -> str:
    if spec.has_location:
        return spec.origin or ""
    return ""


def _module_origin(module: ModuleType) -> str:
    spec = module.__spec__
    if spec:
        return _spec_file_origin(spec)
    return ""


def _invoke_callable_spec(spec: str) -> object:
    mod_name, _sep, attr_name = spec.partition(":")
    mod = importlib.import_module(mod_name)
    fn = attrgetter(attr_name)(mod)
    if isinstance(fn, type):
        return fn
    if not callable(fn):
        raise SystemExit(f"Target {spec!r} is not callable")
    return fn()


def _verify_callable_spec(spec: str) -> None:
    mod_name, _sep, attr_name = spec.partition(":")
    mod = importlib.import_module(mod_name)
    if not callable(vars(mod).get(attr_name)):
        raise SystemExit(f"Entrypoint {spec!r} is not callable")


class _AndroidAbsentExtensionBlocker(importlib.abc.MetaPathFinder):
    """Raise ModuleNotFoundError when desktop code imports C extensions omitted on Android Bionic."""

    def __init__(self, blocked: frozenset[str]) -> None:
        self._blocked = blocked

    def find_spec(
        self,
        fullname: str,
        path: object = None,
        target: object = None,
    ) -> None:
        del path, target
        top = fullname.split(".")[0]
        if fullname in self._blocked or top in self._blocked:
            raise ModuleNotFoundError(
                f"Android Python APK omits C extension {fullname!r}"
            )
        return None


def _install_absent_extension_blocker(blocked_names: list[str]) -> None:
    if not blocked_names:
        return
    blocked = frozenset(blocked_names)
    for loaded_name in tuple(sys.modules):
        if loaded_name in blocked or loaded_name.split(".")[0] in blocked:
            del sys.modules[loaded_name]
    sys.meta_path.insert(0, _AndroidAbsentExtensionBlocker(blocked))


class _ModuleRootResolution(ABC):
    """Nominal presence/absence resolution for a loaded top-level Python module's filesystem root."""

    @abstractmethod
    def record_package(
        self,
        top: str,
        seen_tops: set[str],
        packages: list[tuple[str, str]],
        made_at_runtime: list[str],
    ) -> None:
        """Record a shipped package root or runtime-synthesized module."""


@dataclass(frozen=True, slots=True)
class _PresentModuleRoot(_ModuleRootResolution):
    root: Path

    def record_package(
        self,
        top: str,
        seen_tops: set[str],
        packages: list[tuple[str, str]],
        made_at_runtime: list[str],
    ) -> None:
        if not self.root.exists():
            made_at_runtime.append(top)
            return
        seen_tops.add(top)
        resolved_root = self.root.parent if self.root.name == "__init__.py" else self.root
        packages.append((top, str(resolved_root)))


@dataclass(frozen=True, slots=True)
class _AbsentModuleRoot(_ModuleRootResolution):
    def record_package(
        self,
        top: str,
        seen_tops: set[str],
        packages: list[tuple[str, str]],
        made_at_runtime: list[str],
    ) -> None:
        del top, seen_tops, packages, made_at_runtime


def _resolve_module_root(root_module: ModuleType) -> _ModuleRootResolution:
    root_file = _module_origin(root_module)
    if root_file:
        return _PresentModuleRoot(Path(root_file).resolve())
    spec_obj = root_module.__spec__
    locations = tuple(spec_obj.submodule_search_locations or ()) if spec_obj else ()
    if len(locations) == 1:
        return _PresentModuleRoot(Path(locations[0]).resolve())
    return _AbsentModuleRoot()


def _run_closure_probe(args: argparse.Namespace) -> int:
    for extra in reversed(args.search_paths):
        if extra not in sys.path:
            sys.path.insert(0, extra)

    stdlib = Path(sysconfig.get_paths().get("stdlib", "")).resolve()
    _install_absent_extension_blocker(args.blocked)
    before = set(sys.modules)
    _invoke_callable_spec(args.enter)
    entry_mod_name = args.entrypoint.partition(":")[0]
    enter_top = args.enter.partition(":")[0].split(".")[0]
    entry_top = entry_mod_name.split(".")[0]

    importlib.import_module(entry_mod_name)
    for load_spec in args.load_targets:
        _invoke_callable_spec(load_spec)

    for fam_spec in args.acquire_families:
        fam_mod_name, _sep, fam_attr = fam_spec.partition(":")
        fam_mod = importlib.import_module(fam_mod_name)
        acquire_fn = attrgetter(f"{fam_attr}.acquire_declarations")(fam_mod)
        if not callable(acquire_fn):
            raise SystemExit(f"DeclaredFamily {fam_spec!r} lacks acquire_declarations")
        acquire_fn()

    always_keep = frozenset({args.own_import_package, enter_top, entry_top})
    packages: list[tuple[str, str]] = []
    seen_tops: set[str] = set()
    made_at_runtime: list[str] = []

    for name, module in sorted(sys.modules.items()):
        top = name.split(".")[0]
        if top in seen_tops or top in sys.builtin_module_names:
            continue
        if name in before and top not in always_keep:
            continue
        if module is sys.modules.get("__main__"):
            made_at_runtime.append(top)
            continue
        origin = _module_origin(module)
        if not origin:
            continue
        path = Path(origin).resolve()
        in_site = "site-packages" in path.parts or "dist-packages" in path.parts
        if path.is_relative_to(stdlib) and not in_site:
            continue
        root_mod = sys.modules.get(top)
        if root_mod:
            _resolve_module_root(root_mod).record_package(
                top,
                seen_tops,
                packages,
                made_at_runtime,
            )

    payload = {
        "packages": [
            {"name": pkg_name, "root": pkg_root}
            for pkg_name, pkg_root in sorted(packages)
        ],
        "made_at_runtime": sorted(set(made_at_runtime)),
    }
    output_file = Path(args.output)
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return 0


def _run_metadata_probe(args: argparse.Namespace) -> int:
    ca_path = ""
    try:
        import certifi  # type: ignore[import-untyped,import-not-found]

        ca_path = str(certifi.where())
    except ImportError:
        for candidate in ("/etc/ssl/certs/ca-certificates.crt", "/etc/ssl/cert.pem"):
            if Path(candidate).is_file():
                ca_path = candidate
                break

    pyside_ver = ""
    pyside_icon = ""
    try:
        import PySide6  # type: ignore[import-not-found]

        pyside_ver = str(PySide6.__version__)
        pyside_file = _module_origin(PySide6)
        if pyside_file:
            icon_candidate = (
                Path(pyside_file).resolve().parent
                / "scripts"
                / "deploy_lib"
                / "pyside_icon.jpg"
            )
            if icon_candidate.is_file():
                pyside_icon = str(icon_candidate)
    except ImportError:
        pass

    dist_versions: dict[str, str] = {}
    for dist_name in args.query_dists:
        try:
            dist_versions[dist_name] = importlib.metadata.version(dist_name)
        except importlib.metadata.PackageNotFoundError:
            pass

    paths_map = sysconfig.get_paths()
    site_dirs: list[str] = []
    for key in ("purelib", "platlib"):
        val = paths_map.get(key, "")
        if val and val not in site_dirs:
            site_dirs.append(val)

    print(
        json.dumps(
            {
                "python_version": platform.python_version(),
                "cache_tag": sys.implementation.cache_tag,
                "ca_bundle": ca_path,
                "pyside6_version": pyside_ver,
                "pyside6_icon": pyside_icon,
                "dist_versions": dist_versions,
                "site_dirs": site_dirs,
            }
        )
    )
    return 0


def _run_compile_bytecode(args: argparse.Namespace) -> int:
    for raw_target in args.targets:
        target = Path(raw_target)
        if target.is_dir():
            ok = compileall.compile_dir(
                target,
                workers=1,
                quiet=1,
                optimize=args.optimize,
                invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
            )
        else:
            ok = compileall.compile_file(
                target,
                quiet=1,
                optimize=args.optimize,
                invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
            )
        if not ok:
            raise SystemExit(f"Bytecode compilation failed for {target}")
    return 0


def _run_sandbox_import(args: argparse.Namespace) -> int:
    _install_absent_extension_blocker(args.blocked)
    sys.path[:0] = [args.app_dir, args.recipes_dir]

    _invoke_callable_spec(args.enter)
    _verify_callable_spec(args.entrypoint)
    for load_spec in args.load_targets:
        _invoke_callable_spec(load_spec)

    print(json.dumps(sorted(sys.modules)))
    return 0


def _build_probe_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="mode", required=True)

    p_cl = sub.add_parser("closure")
    p_cl.add_argument("--blocked", action="append", default=[])
    p_cl.add_argument("--search-path", dest="search_paths", action="append", default=[])
    p_cl.add_argument("--enter", required=True)
    p_cl.add_argument("--entrypoint", required=True)
    p_cl.add_argument("--load-target", dest="load_targets", action="append", default=[])
    p_cl.add_argument("--acquire-family", dest="acquire_families", action="append", default=[])
    p_cl.add_argument("--own-import-package", required=True)
    p_cl.add_argument("--output", required=True)
    p_cl.set_defaults(func=_run_closure_probe)

    p_md = sub.add_parser("metadata")
    p_md.add_argument("--query-dist", dest="query_dists", action="append", default=[])
    p_md.set_defaults(func=_run_metadata_probe)

    p_cp = sub.add_parser("compile")
    p_cp.add_argument("--optimize", type=int, required=True)
    p_cp.add_argument("--target", dest="targets", action="append", default=[])
    p_cp.set_defaults(func=_run_compile_bytecode)

    p_sb = sub.add_parser("sandbox-import")
    p_sb.add_argument("--app-dir", required=True)
    p_sb.add_argument("--recipes-dir", required=True)
    p_sb.add_argument("--blocked", action="append", default=[])
    p_sb.add_argument("--enter", required=True)
    p_sb.add_argument("--entrypoint", required=True)
    p_sb.add_argument("--load-target", dest="load_targets", action="append", default=[])
    p_sb.set_defaults(func=_run_sandbox_import)

    return parser


def main(argv: list[str]) -> int:
    parser = _build_probe_parser()
    parsed = parser.parse_args(argv[1:])
    return int(parsed.func(parsed))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
