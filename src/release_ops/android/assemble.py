"""Assemble an Android app directory from a traced closure, bytecode, keepalive AAR, and p4a recipes."""

from __future__ import annotations

import os
import shutil
import subprocess
import zipfile
from pathlib import Path
from string import Template

from release_ops.android.app_folder import (
    BUILD_CACHE_ENTRY,
    excluded_files_csv,
    excluded_folders_csv,
    stale_entries,
)
from release_ops.android.closure import ClosureManifest
from release_ops.android.recipe_built import (
    RuntimeEnvironmentFacts,
    assets_root,
    probe_script_path,
    python_optimize_level,
    query_runtime_environment_facts,
    recipe_import_names,
)
from release_ops.android.spec import AndroidPackagingError, AndroidProjectSpec
from release_ops.boundary import BoundaryDecodeError, BoundaryMap
from release_ops.versioning import discover_project_identity

ANDROID_API_LEVEL = "35"
ANDROID_MIN_API_LEVEL = "28"
EMPTY_ZIP_BYTES = b"PK\x05\x06" + bytes(18)


def _synthesize_main_py(spec: AndroidProjectSpec) -> str:
    return spec.launch_mode.synthesize_main_py(spec.enter_environment, spec.title)


def _render_keepalive_sources_and_aar(spec: AndroidProjectSpec, app_dir: Path) -> None:
    keepalive_assets = assets_root() / "keepalive"
    keepalive_out = app_dir / "keepalive-src" / "java" / Path(*spec.java_package.split("."))
    if (app_dir / "keepalive-src").exists():
        shutil.rmtree(app_dir / "keepalive-src")
    keepalive_out.mkdir(parents=True, exist_ok=True)

    substitutions = {
        "java_package": spec.java_package,
        "package_slug": spec.package_slug,
        "notification_title": spec.notification_title,
        "title_slug": spec.title_slug,
        "minapi": ANDROID_MIN_API_LEVEL,
        "api": ANDROID_API_LEVEL,
    }
    for template_name, java_name in (
        ("FormGenQtActivity.java.in", "FormGenQtActivity.java"),
        ("ConnectedService.java.in", "ConnectedService.java"),
        ("AttachChooser.java.in", "AttachChooser.java"),
    ):
        rendered = Template(
            (keepalive_assets / template_name).read_text(encoding="utf-8")
        ).substitute(substitutions)
        (keepalive_out / java_name).write_text(rendered, encoding="utf-8")

    manifest_xml = Template(
        (keepalive_assets / "AndroidManifest.xml.in").read_text(encoding="utf-8")
    ).substitute(substitutions)
    with zipfile.ZipFile(app_dir / "keepalive.aar", "w") as aar:
        aar.writestr("AndroidManifest.xml", manifest_xml)
        aar.writestr("classes.jar", EMPTY_ZIP_BYTES)
        aar.writestr("R.txt", "")


def _render_p4a_recipes(
    spec: AndroidProjectSpec,
    facts: RuntimeEnvironmentFacts,
    app_dir: Path,
) -> Path:
    recipes_assets = assets_root() / "recipes"
    recipes_out = app_dir / "p4a-recipes"
    if recipes_out.exists():
        shutil.rmtree(recipes_out)
    recipes_out.mkdir(parents=True, exist_ok=True)

    qt_csv = ",".join(spec.qt_modules)
    for recipe_dir in sorted(recipes_assets.iterdir()):
        template_file = recipe_dir / "recipe.py.in"
        if not template_file.is_file():
            continue
        recipe_ver = facts.dist_versions.get(recipe_dir.name, "")
        if "${recipe_version}" in template_file.read_text(encoding="utf-8") and not recipe_ver:
            continue
        dest_dir = recipes_out / recipe_dir.name
        dest_dir.mkdir(parents=True, exist_ok=True)
        rendered = Template(template_file.read_text(encoding="utf-8")).substitute(
            {
                "python_version": facts.python_version,
                "qt_modules_csv": qt_csv,
                "recipe_version": recipe_ver,
            }
        )
        (dest_dir / "__init__.py").write_text(rendered, encoding="utf-8")
    return recipes_out


def _populate_toolchain_buildozer_spec(
    spec: AndroidProjectSpec,
    facts: RuntimeEnvironmentFacts,
    requirements_csv: str,
    app_dir: Path,
    toolchain_dir: Path,
    recipes_out: Path,
) -> None:
    if not facts.pyside6_version:
        raise AndroidPackagingError(
            "PySide6 must be installed in runtime_python to assemble buildozer.spec."
        )
    resolved_toolchain = toolchain_dir.resolve()
    sdk_dir = resolved_toolchain / "sdk"
    ndk_root = sdk_dir / "ndk"
    if not ndk_root.is_dir() or not any(ndk_root.iterdir()):
        raise AndroidPackagingError(f"Missing Android NDK under {ndk_root}.")
    ndk_dir = max(ndk_root.iterdir())

    wheels_dir = resolved_toolchain / "wheels"
    matching_wheels = sorted(
        wheels_dir.glob(f"pyside6-{facts.pyside6_version}-*android_aarch64.whl")
    )
    if not matching_wheels:
        raise AndroidPackagingError(
            f"No PySide6 {facts.pyside6_version} Android wheel found in {wheels_dir}."
        )
    pyside_wheel = matching_wheels[0]

    jar_root = app_dir / "jar"
    if jar_root.exists():
        shutil.rmtree(jar_root)
    with zipfile.ZipFile(pyside_wheel) as archive:
        for member in archive.namelist():
            if member.startswith("PySide6/jar/") and member.endswith(".jar"):
                archive.extract(member, jar_root)

    qt_libs_dir = resolved_toolchain / "qt"
    built_stamp = qt_libs_dir / "BUILT"
    if not built_stamp.is_file() or not built_stamp.read_text(encoding="utf-8").startswith(
        f"qt {facts.pyside6_version} + "
    ):
        raise AndroidPackagingError(
            f"{qt_libs_dir} lacks patched Qt {facts.pyside6_version} libraries; "
            f"run 'release-ops android toolchain --toolchain-dir {resolved_toolchain}'."
        )

    jars = ["Qt6Android.jar", "Qt6AndroidBindings.jar"]
    if any(module.startswith(("Quick", "Qml")) for module in spec.qt_modules):
        jars.append("Qt6AndroidQuick.jar")

    spec_template = (assets_root() / "buildozer.spec.in").read_text(encoding="utf-8")
    rendered_spec = Template(spec_template).substitute(
        title=spec.title,
        package_name=spec.package_slug,
        package_domain=spec.package_domain,
        version=str(spec.identity.version),
        requirements=requirements_csv,
        app=app_dir,
        build_dir=app_dir / BUILD_CACHE_ENTRY.pattern / facts.python_version,
        sdk=sdk_dir,
        ndk=ndk_dir,
        recipes=recipes_out,
        keepalive_src=app_dir / "keepalive-src",
        entrypoint_class=spec.activity_fqcn,
        jars=",".join(str(jar_root / "PySide6" / "jar" / jar) for jar in jars),
        qt_modules=",".join(spec.qt_modules),
        qt_libs=qt_libs_dir / "*.so",
        icon=facts.pyside6_icon,
        exclude_dirs=excluded_folders_csv(spec),
        exclude_files=excluded_files_csv(spec),
    )
    (app_dir / "buildozer.spec").write_text(rendered_spec, encoding="utf-8")



def _stage_hatch_wheel_force_includes(package_root: Path, target_dir: Path) -> None:
    """Materialize ``[tool.hatch.build.targets.wheel.force-include]`` assets for editable source checkouts."""
    matches = [
        cand / "pyproject.toml"
        for cand in (package_root.parent.parent, package_root.parent)
        if (cand / "pyproject.toml").is_file()
    ]
    if not matches:
        return
    pyproject_file = matches[0]
    try:
        doc = BoundaryMap.from_toml(pyproject_file)
    except BoundaryDecodeError:
        return
    force_inc = (
        doc.submap_or_empty("tool")
        .submap_or_empty("hatch")
        .submap_or_empty("build")
        .submap_or_empty("targets")
        .submap_or_empty("wheel")
        .submap_or_empty("force-include")
        .to_str_dict()
    )
    prefix = f"{package_root.name}/"
    repo_root = pyproject_file.parent
    for rel_src, rel_dst in force_inc.items():
        if not rel_dst.startswith(prefix):
            continue
        src_path = repo_root / rel_src
        dst_path = target_dir / rel_dst[len(prefix):]
        if not src_path.exists():
            continue
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        if src_path.is_dir():
            if dst_path.exists():
                shutil.rmtree(dst_path)
            shutil.copytree(src_path, dst_path)
        else:
            shutil.copy2(src_path, dst_path)




def _normalize_dist_prefix(name: str) -> str:
    return "".join("_" if ch in "-." else ch.lower() for ch in name)


def _stage_package_dist_info(package_root: Path, resolved_app: Path) -> None:
    """Materialize minimal PEP 376 ``.dist-info/METADATA`` so ``importlib.metadata`` works under ``-S`` and on Android."""
    pkg_stem = package_root.stem if package_root.is_file() else package_root.name
    norm_pkg = _normalize_dist_prefix(pkg_stem)

    # 1. Check sibling .dist-info directories in site-packages
    parent = package_root.parent
    if parent.is_dir():
        for dist_dir in sorted(parent.glob("*.dist-info")):
            dist_prefix = _normalize_dist_prefix(dist_dir.name.split("-", 1)[0])
            top_txt = dist_dir / "top_level.txt"
            top_names = (
                {ln.strip() for ln in top_txt.read_text(encoding="utf-8").splitlines() if ln.strip()}
                if top_txt.is_file()
                else set()
            )
            if dist_prefix == norm_pkg or pkg_stem in top_names:
                meta_src = dist_dir / "METADATA"
                if meta_src.is_file():
                    dst_info = resolved_app / dist_dir.name
                    dst_info.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(meta_src, dst_info / "METADATA")
                    if top_txt.is_file():
                        shutil.copy2(top_txt, dst_info / "top_level.txt")
                    return

    # 2. Check editable/source checkout pyproject.toml
    for cand in (package_root.parent.parent, package_root.parent):
        pyproject = cand / "pyproject.toml"
        if pyproject.is_file() and "[project]" in pyproject.read_text(encoding="utf-8"):
            ident = discover_project_identity(cand)
            dist_slug = _normalize_dist_prefix(str(ident.canonical_name))
            ver_str = str(ident.version)
            dst_info = resolved_app / f"{dist_slug}-{ver_str}.dist-info"
            dst_info.mkdir(parents=True, exist_ok=True)
            (dst_info / "METADATA").write_text(
                f"Metadata-Version: 2.1\nName: {ident.canonical_name}\nVersion: {ver_str}\n",
                encoding="utf-8",
            )
            (dst_info / "top_level.txt").write_text(f"{pkg_stem}\n", encoding="utf-8")
            return


def _discover_wal_files() -> tuple[Path, ...]:
    env_snapshot = dict(os.environ.items())
    raw_wal_dir = env_snapshot.get("PYWAL_CACHE_DIR", "").strip()
    if raw_wal_dir:
        candidate = Path(raw_wal_dir) / "colors.json"
        return (candidate,) if candidate.is_file() else ()
    raw_xdg = env_snapshot.get("XDG_CACHE_HOME", "").strip()
    cache_base = Path(raw_xdg) if raw_xdg else (Path.home() / ".cache")
    candidate = cache_base / "wal" / "colors.json"
    return (candidate,) if candidate.is_file() else ()


def assemble_android_app_folder(
    spec: AndroidProjectSpec,
    *,
    closure_path: Path,
    app_dir: Path,
    runtime_python: Path,
    toolchain_dirs: tuple[Path, ...] = (),
    profile_paths: tuple[Path, ...] = (),
) -> tuple[str, ...]:
    """Populate ``app_dir`` with pruned closure packages, -O1 bytecode, main.py, and Android assets."""
    resolved_app = app_dir.resolve()
    resolved_python = runtime_python.absolute()
    resolved_app.mkdir(parents=True, exist_ok=True)

    facts = query_runtime_environment_facts(resolved_python, spec.extra_recipes)
    manifest = ClosureManifest.from_json_file(closure_path.resolve())
    requirements_csv = spec.buildozer_requirements(
        manifest.import_names,
        facts.dist_versions,
    )
    built_by_recipes = recipe_import_names(requirements_csv)
    shipped_entries = tuple(
        entry for entry in manifest.packages if entry.name not in built_by_recipes
    )
    closure_names = frozenset(entry.root.name for entry in shipped_entries)

    for leftover in (*stale_entries(resolved_app, closure_names, spec), *resolved_app.glob("*.dist-info"), resolved_app / "__pycache__"):
        if leftover.is_dir():
            shutil.rmtree(leftover)
        elif leftover.exists():
            leftover.unlink()

    ignore = shutil.ignore_patterns("*.so", "*.pyd", "__pycache__", "*.pyc", "tests", "test", ".*")
    copied_targets: list[Path] = []
    for entry in shipped_entries:
        target = resolved_app / entry.root.name
        if target.is_dir():
            shutil.rmtree(target)
        elif target.exists():
            target.unlink()
        if entry.root.is_dir():
            shutil.copytree(entry.root, target, ignore=ignore)
            _stage_hatch_wheel_force_includes(entry.root, target)
        else:
            shutil.copy2(entry.root, target)
        _stage_package_dist_info(entry.root, resolved_app)
        copied_targets.append(target)

    if copied_targets:
        target_flags = tuple(
            token for path in copied_targets for token in ("--target", str(path))
        )
        compile_proc = subprocess.run(
            (
                str(resolved_python),
                str(probe_script_path()),
                "compile",
                "--optimize",
                str(python_optimize_level()),
                *target_flags,
            ),
            capture_output=True,
            text=True,
            check=False,
        )
        if compile_proc.returncode != 0:
            raise AndroidPackagingError(
                f"Bytecode compilation failed:\n{compile_proc.stderr.strip()}"
            )

    (resolved_app / "main.py").write_text(_synthesize_main_py(spec), encoding="utf-8")

    for raw_profile in profile_paths:
        resolved_profile = raw_profile.resolve()
        held_profile = resolved_app / "profile.json"
        if resolved_profile != held_profile:
            shutil.copyfile(resolved_profile, held_profile)
        held_profile.chmod(0o600)

    if facts.ca_bundle and Path(facts.ca_bundle).is_file():
        shutil.copyfile(facts.ca_bundle, resolved_app / "cacert.pem")
    else:
        (resolved_app / "cacert.pem").write_text("", encoding="utf-8")

    for wal_source in _discover_wal_files():
        wal_dir = resolved_app / "wal"
        wal_dir.mkdir(exist_ok=True)
        shutil.copyfile(wal_source, wal_dir / "colors.json")

    _render_keepalive_sources_and_aar(spec, resolved_app)
    recipes_out = _render_p4a_recipes(spec, facts, resolved_app)

    for tc_dir in toolchain_dirs:
        _populate_toolchain_buildozer_spec(
            spec,
            facts,
            requirements_csv,
            resolved_app,
            tc_dir,
            recipes_out,
        )

    remaining_stale = stale_entries(resolved_app, closure_names, spec)
    if remaining_stale:
        names = [path.name for path in remaining_stale]
        raise AndroidPackagingError(
            f"Assembled app folder {resolved_app} contains undeclared entries: {names}"
        )

    return tuple(entry.name for entry in shipped_entries)
