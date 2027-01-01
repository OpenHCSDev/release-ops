"""Single-authority pyproject.toml Android Qt6 APK specification for OpenHCSDev applications."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from release_ops.boundary import BoundaryDecodeError, BoundaryMap
from release_ops.versioning import ProjectIdentity, discover_project_identity

PACKAGE_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]*$")
PACKAGE_DOMAIN_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+$")
DEFAULT_QT_MODULES: tuple[str, ...] = ("Widgets", "Gui", "Core")
DEFAULT_ENTER_CALLABLE = "pyqt_reactive.android:enter_apk_environment"
DEFAULT_FORBIDDEN_UI_PREFIXES: tuple[str, ...] = (
    "textual.app",
    "textual.widgets",
    "textual.screen",
    "textual.containers",
)
DEFAULT_SHARED_KNOWN_LAZY: tuple[tuple[str, str], ...] = (
    (
        "python_introspect.nominal.field_codec -> pydantic",
        "pydantic. Optional Pydantic JsonValue check; nominal FieldCodec uses stdlib types",
    ),
    (
        "arraybridge.array_geometry -> numpy",
        "numpy. Server/compute array geometry; thin clients decode QImage frames directly",
    ),
    (
        "arraybridge.decorators -> numpy",
        "numpy. DtypeConversion.numpy_dtype; config forms use enum symbols only",
    ),
    (
        "arraybridge.libraries -> numpy",
        "numpy. Server ArrayLibrary execution backend",
    ),
    (
        "arraypipe.payload.runtime_array_values -> numpy",
        "numpy. Server array value arithmetic; thin clients inspect config types only",
    ),
    (
        "arraypipe.payload.runtime_plane_projection -> numpy",
        "numpy. Server plane array stacking; thin clients inspect config types only",
    ),
    (
        "formbridge.runtime_platform -> psutil",
        "psutil. Desktop local process inspection; mobile clients connect remotely",
    ),
    (
        "polystore.base -> numpy",
        "numpy. Server storage array read/write backend",
    ),
    (
        "polystore.config -> numcodecs",
        "numcodecs. Server Zarr v2 codec instantiation",
    ),
    (
        "polystore.config -> numcodecs.zarr3",
        "numcodecs.zarr3. Server Zarr v3 LZ4 codec instantiation",
    ),
    (
        "polystore.config -> ome_zarr.format",
        "ome_zarr. Server OME-Zarr format writer",
    ),
    (
        "polystore.config -> zarr.codecs",
        "zarr. Server Zarr v3 codec instantiation",
    ),
    (
        "portalocker.portalocker -> pywintypes",
        "pywin32. Windows-only file locking branch inside portalocker",
    ),
    (
        "portalocker.portalocker -> win32con",
        "pywin32. Windows-only file locking branch inside portalocker",
    ),
    (
        "portalocker.portalocker -> win32file",
        "pywin32. Windows-only file locking branch inside portalocker",
    ),
    (
        "portalocker.portalocker -> winerror",
        "pywin32. Windows-only file locking branch inside portalocker",
    ),
    (
        "zmqruntime.messages -> psutil",
        "psutil. Local ZMQ worker process liveness",
    ),
    (
        "zmqruntime.messages -> zmq",
        "pyzmq. Local ZMQ IPC/TCP transport; thin clients use stdlib RelayConnection",
    ),
    (
        "zmqruntime.timeouts -> zmq",
        "pyzmq. Local ZMQ socket option setter",
    ),
    (
        "zmqruntime.transport -> zmq",
        "pyzmq. Local ZMQ transport; thin clients use stdlib RelayConnection",
    ),
    (
        "zmqruntime.transport_modes -> psutil",
        "psutil. Local ZMQ IPC peer inspection",
    ),
    (
        "zmqruntime.transport_modes -> zmq",
        "pyzmq. Local ZMQ transport mode probe",
    ),
    (
        "zmqruntime.viewer_protocol -> zmq",
        "pyzmq. Local ZMQ viewer server; thin clients stream over ObservationService",
    ),
    (
        "objectstate.object_state_registry -> dill",
        "dill. Qt: optional ObjectState history serialization",
    ),
    (
        "psygnal._async -> anyio",
        "anyio. Qt: optional AnyioBackend; Qt uses qasync/asyncio",
    ),
    (
        "psygnal._async -> trio",
        "trio. Qt: optional TrioBackend; Qt uses qasync/asyncio",
    ),
    (
        "pyqt_reactive.protocols.widget_adapters -> pyqt_reactive.forms.widget_strategies",
        "magicgui. Qt: optional magicgui widget adapter; DeclaredForms use PySide6 directly",
    ),
    (
        "zmqruntime.remote_access.dispatch -> aiohttp",
        "aiohttp. Server-only HTTP handler registration; thin clients use stdlib RelayConnection",
    ),
    (
        "zmqruntime.remote_access.observation_wire -> aiohttp",
        "aiohttp. Server-only WebSocket handler; thin clients use stdlib RelayConnection",
    ),
    (
        "zmqruntime.remote_access.profiles -> aiohttp",
        "aiohttp. Server-only connector resolver; thin clients use stdlib socket/ssl",
    ),
    (
        "zmqruntime.remote_access.profiles -> aiohttp.abc",
        "aiohttp.abc. Server-only connector resolver; thin clients use stdlib socket/ssl",
    ),
    (
        "zmqruntime.transfer -> arraybridge.wire_frame",
        "arraybridge.wire_frame. Frame encoder/decoder loaded on frame arrival",
    ),
    (
        "zmqruntime.transfer -> numpy",
        "numpy. LocalSharedMemoryPayload numpy view; remote thin clients decode QImage directly",
    ),
)
ANDROID_ABSENT_C_EXTENSIONS: tuple[str, ...] = (
    "_bz2",
    "_curses",
    "_curses_panel",
    "_dbm",
    "_lzma",
    "_multiprocessing",
    "_posixshmem",
    "_tkinter",
    "_uuid",
    "_zstd",
    "readline",
)
COMPILED_RECIPE_DISTRIBUTIONS: tuple[tuple[str, str], ...] = (
    ("pydantic_core", "pydantic-core"),
    ("tree_sitter", "tree-sitter"),
    ("tree_sitter_python", "tree-sitter-python"),
)


class AndroidPackagingError(RuntimeError):
    """Raised when Android project metadata, closure assembly, or bundle verification fails."""


def _split_callable_spec(raw: str, *, context: str) -> tuple[str, str]:
    module_part, sep, attr_part = raw.strip().partition(":")
    has_both = bool(module_part) and bool(attr_part)
    if not (sep and has_both):
        raise AndroidPackagingError(
            f"{context}: expected 'module.path:callable_name', got {raw!r}."
        )
    return module_part, attr_part


@dataclass(frozen=True, slots=True)
class CallableTarget:
    """Nominal ``module:attribute`` callable target."""

    module: str
    attribute: str

    @classmethod
    def parse(cls, raw: str, *, context: str) -> CallableTarget:
        module_part, attr_part = _split_callable_spec(raw, context=context)
        if not all(part.isidentifier() for part in module_part.split(".")):
            raise AndroidPackagingError(
                f"{context}: invalid Python module path {module_part!r} in {raw!r}."
            )
        if not attr_part.isidentifier():
            raise AndroidPackagingError(
                f"{context}: invalid callable identifier {attr_part!r} in {raw!r}."
            )
        return cls(module=module_part, attribute=attr_part)

    def render(self) -> str:
        return f"{self.module}:{self.attribute}"



DEFAULT_FORMGEN_ENTRYPOINT = CallableTarget("pyqt_reactive.remote_studio", "run_remote_formgen_apk")
DEFAULT_REMOTE_STUDIO_ENTRYPOINT = CallableTarget("pyqt_reactive.remote_studio", "run_remote_studio_apk")


class AndroidLaunchMode(ABC):
    """Nominal APK launch contract avoiding per-app wrapper modules for FormGen studios."""

    @abstractmethod
    def synthesize_main_py(self, enter_environment: CallableTarget, title: str) -> str:
        """Render the APK's ``main.py`` bootstrap script."""

    @abstractmethod
    def extra_load_targets(self) -> tuple[CallableTarget, ...]:
        """Additional cold-start targets to validate during closure and bundle checks."""


@dataclass(frozen=True, slots=True)
class CustomEntrypointLaunch(AndroidLaunchMode):
    """Custom zero-argument ``module:callable`` APK entrypoint (e.g. Toad)."""

    entrypoint: CallableTarget

    def synthesize_main_py(self, enter_environment: CallableTarget, title: str) -> str:
        del title
        return (
            '"""Synthesized Android APK entry point generated by release-ops from pyproject.toml."""\n\n'
            f"from {enter_environment.module} import {enter_environment.attribute} as _enter_apk_environment\n\n"
            "_enter_apk_environment()\n\n"
            f"from {self.entrypoint.module} import {self.entrypoint.attribute} as _run_apk_main\n\n"
            "_run_apk_main()\n"
        )

    def extra_load_targets(self) -> tuple[CallableTarget, ...]:
        return ()




@dataclass(frozen=True, slots=True)
class RemoteStudioLaunch(AndroidLaunchMode):
    """Schema-projected FormGen thin-client APK launch requiring zero domain compute imports."""

    service_namespace: str

    def synthesize_main_py(self, enter_environment: CallableTarget, title: str) -> str:
        return (
            '"""Synthesized schema-projected FormGen Android APK entry point generated by release-ops."""\n\n'
            f"from {enter_environment.module} import {enter_environment.attribute} as _enter_apk_environment\n\n"
            "_enter_apk_environment()\n\n"
            "from pyqt_reactive.remote_studio import run_remote_studio_apk\n"
            "from zmqruntime.remote_access import ServiceNamespace\n\n"
            "run_remote_studio_apk(\n"
            f"    app_title={title!r},\n"
            f"    service_namespace=ServiceNamespace({self.service_namespace!r}),\n"
            ")\n"
        )

    def extra_load_targets(self) -> tuple[CallableTarget, ...]:
        return ()


@dataclass(frozen=True, slots=True)
class DeclaredFormGenLaunch(AndroidLaunchMode):
    """Zero-boilerplate FormGen thin-client APK launch driven directly from ``pyproject.toml``."""

    config_target: CallableTarget
    service_namespace: str

    def synthesize_main_py(self, enter_environment: CallableTarget, title: str) -> str:
        return (
            '"""Synthesized FormGen Android APK entry point generated by release-ops from pyproject.toml."""\n\n'
            f"from {enter_environment.module} import {enter_environment.attribute} as _enter_apk_environment\n\n"
            "_enter_apk_environment()\n\n"
            f"from {self.config_target.module} import {self.config_target.attribute} as _ConfigType\n"
            "from pyqt_reactive.remote_studio import run_remote_formgen_apk\n"
            "from zmqruntime.remote_access import ServiceNamespace\n\n"
            "run_remote_formgen_apk(\n"
            "    _ConfigType,\n"
            "    _ConfigType,\n"
            f"    app_title={title!r},\n"
            f"    service_namespace=ServiceNamespace({self.service_namespace!r}),\n"
            ")\n"
        )

    def extra_load_targets(self) -> tuple[CallableTarget, ...]:
        return (self.config_target,)


@dataclass(frozen=True, slots=True)
class AndroidProjectSpec:
    """Resolved Android packaging specification derived directly from ``pyproject.toml``."""

    identity: ProjectIdentity
    title: str
    package_slug: str
    package_domain: str
    entrypoint: CallableTarget
    enter_environment: CallableTarget
    load_targets: tuple[CallableTarget, ...]
    qt_modules: tuple[str, ...]
    extra_recipes: tuple[str, ...]
    acquire_families: tuple[CallableTarget, ...]
    forbidden_ui_prefixes: tuple[str, ...]
    known_lazy_imports: tuple[tuple[str, str], ...]
    strict_known_lazy: bool
    notification_title: str
    launch_mode: AndroidLaunchMode = CustomEntrypointLaunch(DEFAULT_FORMGEN_ENTRYPOINT)

    @property
    def java_package(self) -> str:
        return f"{self.package_domain}.{self.package_slug}"

    @property
    def title_slug(self) -> str:
        cleaned = "".join(ch for ch in self.title if ch.isalnum())
        return cleaned if cleaned else self.package_slug

    @property
    def activity_fqcn(self) -> str:
        return f"{self.java_package}.FormGenQtActivity"

    @property
    def apk_glob(self) -> str:
        return f"{self.package_slug}-*.apk"

    @property
    def debug_apk_glob(self) -> str:
        return f"{self.package_slug}-*-debug.apk"

    def buildozer_requirements(
        self,
        closure_import_names: frozenset[str],
        installed_dist_versions: dict[str, str],
    ) -> str:
        reqs: list[str] = ["python3", "shiboken6", "PySide6"]
        seen_dists: set[str] = set()
        for import_name, dist_name in COMPILED_RECIPE_DISTRIBUTIONS:
            if import_name in closure_import_names and dist_name in installed_dist_versions:
                reqs.append(f"{dist_name}=={installed_dist_versions.get(dist_name, '')}")
                seen_dists.add(dist_name)
        for extra in self.extra_recipes:
            raw_dist = re.split(r"[=<>!~]", extra, maxsplit=1)[0].strip()
            if raw_dist in seen_dists:
                continue
            if "==" not in extra and raw_dist in installed_dist_versions:
                reqs.append(f"{raw_dist}=={installed_dist_versions.get(raw_dist, '')}")
            else:
                reqs.append(extra)
        return ",".join(reqs)

    def source_search_paths(self) -> tuple[Path, ...]:
        repo_root = self.identity.repository_root
        src_dir = repo_root / "src"
        paths: list[Path] = [src_dir if src_dir.is_dir() else repo_root]
        external_dir = repo_root / "external"
        if external_dir.is_dir():
            for child in sorted(external_dir.iterdir()):
                if child.is_dir():
                    child_src = child / "src"
                    paths.append(child_src if child_src.is_dir() else child)
        return tuple(paths)


def _derive_default_slug(canonical_name: str) -> str:
    slug = re.sub(r"[^a-z0-9]", "", canonical_name.lower())
    if not slug or not slug[0].isalpha():
        return f"app{slug}"
    return slug


def _discover_script_entrypoint(project_map: BoundaryMap, pyproject_path: Path) -> CallableTarget:
    for table_key in ("gui-scripts", "scripts"):
        scripts_map = project_map.submap_or_empty(table_key)
        for script_name in scripts_map.keys():
            raw_target = scripts_map.require_str(script_name, non_empty=True)
            return CallableTarget.parse(
                raw_target,
                context=f"{pyproject_path}:project.{table_key}.{script_name}",
            )
    raise AndroidPackagingError(
        f"{pyproject_path} declares neither [tool.release-ops.android].entrypoint "
        f"nor [project.gui-scripts] / [project.scripts]."
    )


def discover_android_project_spec(repo_root: Path) -> AndroidProjectSpec:
    """Resolve ``AndroidProjectSpec`` strictly from ``pyproject.toml`` with zero sidecar files."""
    identity = discover_project_identity(repo_root)
    pyproject_path = identity.repository_root / "pyproject.toml"
    try:
        doc = BoundaryMap.from_toml(pyproject_path)
        project_map = doc.require_map("project")
    except BoundaryDecodeError as exc:
        raise AndroidPackagingError(str(exc)) from exc

    android_map = doc.submap_or_empty("tool").submap_or_empty("release-ops").submap_or_empty("android")
    title = android_map.optional_str("title", default=identity.package_name).strip() or identity.package_name

    default_slug = _derive_default_slug(str(identity.canonical_name))
    package_slug = android_map.optional_str("package_name", default=default_slug).strip() or default_slug
    if not PACKAGE_SLUG_RE.fullmatch(package_slug):
        raise AndroidPackagingError(
            f"{pyproject_path}: invalid Android package_name {package_slug!r}; "
            f"must match {PACKAGE_SLUG_RE.pattern}."
        )

    package_domain = android_map.optional_str("package_domain", default="org.openhcsdev").strip() or "org.openhcsdev"
    if not PACKAGE_DOMAIN_RE.fullmatch(package_domain):
        raise AndroidPackagingError(
            f"{pyproject_path}: invalid Android package_domain {package_domain!r}; "
            f"must match {PACKAGE_DOMAIN_RE.pattern}."
        )

    raw_remote_studio = android_map.optional_bool("remote_studio", default=False)
    raw_formgen = android_map.optional_str("formgen_config").strip()
    raw_entry = android_map.optional_str("entrypoint").strip()
    if raw_remote_studio:
        svc_ns = (
            android_map.optional_str("service_namespace", default=package_slug).strip()
            or package_slug
        )
        entrypoint = (
            CallableTarget.parse(raw_entry, context=f"{pyproject_path}:tool.release-ops.android.entrypoint")
            if raw_entry
            else DEFAULT_REMOTE_STUDIO_ENTRYPOINT
        )
        launch_mode: AndroidLaunchMode = RemoteStudioLaunch(service_namespace=svc_ns)
    elif raw_formgen:
        cfg_target = CallableTarget.parse(
            raw_formgen,
            context=f"{pyproject_path}:tool.release-ops.android.formgen_config",
        )
        svc_ns = (
            android_map.optional_str("service_namespace", default=package_slug).strip()
            or package_slug
        )
        entrypoint = (
            CallableTarget.parse(raw_entry, context=f"{pyproject_path}:tool.release-ops.android.entrypoint")
            if raw_entry
            else DEFAULT_FORMGEN_ENTRYPOINT
        )
        launch_mode = DeclaredFormGenLaunch(
            config_target=cfg_target,
            service_namespace=svc_ns,
        )
    else:
        entrypoint = (
            CallableTarget.parse(raw_entry, context=f"{pyproject_path}:tool.release-ops.android.entrypoint")
            if raw_entry
            else _discover_script_entrypoint(project_map, pyproject_path)
        )
        launch_mode = CustomEntrypointLaunch(entrypoint=entrypoint)

    raw_enter = android_map.optional_str("enter_callable", default=DEFAULT_ENTER_CALLABLE).strip() or DEFAULT_ENTER_CALLABLE
    enter_environment = CallableTarget.parse(
        raw_enter,
        context=f"{pyproject_path}:tool.release-ops.android.enter_callable",
    )

    raw_load = android_map.optional_str("load_callable").strip()
    raw_loads = (*((raw_load,) if raw_load else ()), *android_map.optional_str_tuple("load_callables"))
    load_targets = tuple(
        CallableTarget.parse(
            item,
            context=f"{pyproject_path}:tool.release-ops.android.load_callable",
        )
        for item in raw_loads
    )

    configured_qt = android_map.optional_str_tuple("qt_modules")
    qt_modules = configured_qt if configured_qt else DEFAULT_QT_MODULES
    extra_recipes = android_map.optional_str_tuple("extra_recipes")
    acquire_families = tuple(
        CallableTarget.parse(
            item,
            context=f"{pyproject_path}:tool.release-ops.android.acquire_families",
        )
        for item in android_map.optional_str_tuple("acquire_families")
    )

    forbidden_ui_prefixes = tuple(
        dict.fromkeys(
            (*DEFAULT_FORBIDDEN_UI_PREFIXES, *android_map.optional_str_tuple("forbidden_ui_prefixes"))
        )
    )

    app_lazy = android_map.submap_or_empty("known_lazy").to_str_dict()
    if raw_formgen or raw_remote_studio:
        strict_known_lazy = False
        known_pairs = tuple(sorted({**dict(DEFAULT_SHARED_KNOWN_LAZY), **app_lazy}.items()))
    else:
        strict_known_lazy = android_map.has("known_lazy")
        known_pairs = (
            tuple(sorted(app_lazy.items()))
            if strict_known_lazy
            else DEFAULT_SHARED_KNOWN_LAZY
        )

    default_notif = f"{title} connected"
    notification_title = android_map.optional_str("notification_title", default=default_notif).strip() or default_notif

    return AndroidProjectSpec(
        identity=identity,
        title=title,
        package_slug=package_slug,
        package_domain=package_domain,
        entrypoint=entrypoint,
        enter_environment=enter_environment,
        load_targets=(*launch_mode.extra_load_targets(), *load_targets),
        qt_modules=qt_modules,
        extra_recipes=extra_recipes,
        acquire_families=acquire_families,
        forbidden_ui_prefixes=forbidden_ui_prefixes,
        known_lazy_imports=known_pairs,
        strict_known_lazy=strict_known_lazy,
        notification_title=notification_title,
        launch_mode=launch_mode,
    )
