"""Zero-copy Sphinx configuration and code-derived Diataxis reference directives.

Repositories configure Sphinx declaratively in ``pyproject.toml`` under
``[tool.release-ops.docs]`` and build with ``release-ops build-docs`` without
checking in a ``docs/source/conf.py`` file.

Directives provided by ``release_ops.sphinx_ext``:
- ``.. openhcsdev-dataclass-fields:: package.module:ClassName``
- ``.. openhcsdev-family-members:: package.module:RootClass``
"""

from __future__ import annotations

import dataclasses
import importlib
import inspect
import operator
import os
import subprocess
import sys
import tempfile
from collections.abc import MutableMapping, Sequence
from pathlib import Path

from release_ops.boundary import BoundaryMap, load_release_ops_section
from release_ops.harness import ensure_headless_qt_environment
from release_ops.versioning import discover_project_identity

DEFAULT_SPHINX_EXTENSIONS = (
    "sphinx.ext.autodoc",
    "sphinx.ext.napoleon",
    "sphinx.ext.viewcode",
    "sphinx_rtd_theme",
    "release_ops.sphinx_ext",
)

DEFAULT_EXCLUDE_PATTERNS = (
    "_build",
    "Thumbs.db",
    ".DS_Store",
    "archive/**",
    "**/archive/**",
    "plans/**",
    "**/plans/**",
)


def _read_primary_author(repo_root: Path) -> str:
    pyproject_path = repo_root / "pyproject.toml"
    if pyproject_path.is_file():
        root_map = BoundaryMap.from_toml(pyproject_path)
        if root_map.has("project"):
            for author in root_map.submap_or_empty("project").optional_map_tuple("authors"):
                name = author.optional_str("name").strip()
                if name:
                    return name
    return "OpenHCSDev contributors"


def _prepare_sphinx_sys_path(repo_root: Path, doc_dir: Path) -> None:
    resolved_root = repo_root.resolve()
    sys.path[:] = [
        entry
        for entry in sys.path
        if Path(entry or ".").resolve() != resolved_root
    ]
    sys.path.append(str(resolved_root))
    ext_dir = (doc_dir / "_ext").resolve()
    if ext_dir.is_dir() and str(ext_dir) not in sys.path:
        sys.path.insert(0, str(ext_dir))


def _resolve_intersphinx_mapping(
    raw_targets: dict[str, str],
) -> dict[str, tuple[str, str | None]]:
    local_root = (
        os.environ.get("OPENHCSDEV_LOCAL_INTERSPHINX_ROOT", "").strip()
        or os.environ.get("OPENHCS_LOCAL_INTERSPHINX_ROOT", "").strip()
    )
    mapping: dict[str, tuple[str, str | None]] = {}
    for owner, url in raw_targets.items():
        local_inv: str | None = None
        if local_root:
            candidate = Path(local_root) / f"owner-docs-{owner}" / "objects.inv"
            if candidate.is_file():
                local_inv = str(candidate)
        mapping.update({owner: (url, local_inv)})
    return mapping


def configure_sphinx(
    namespace: MutableMapping[str, object],
    repo_root: Path,
    *,
    doc_dir_override: str = "",
    project_title: str = "",
    extra_extensions: Sequence[str] = (),
) -> None:
    """Populate standard OpenHCSDev Sphinx settings directly from pyproject.toml."""
    ensure_headless_qt_environment(os.environ)
    resolved_root = repo_root.resolve()
    docs_cfg = load_release_ops_section(resolved_root, "docs")
    configured_rel = docs_cfg.optional_str("doc_root", default="docs/source") or "docs/source"
    resolved_doc_dir = (
        Path(doc_dir_override).resolve()
        if doc_dir_override
        else (resolved_root / configured_rel).resolve()
    )
    _prepare_sphinx_sys_path(resolved_root, resolved_doc_dir)

    for mod_name in docs_cfg.optional_str_tuple("activate_modules", non_empty_items=True):
        importlib.import_module(mod_name)
    activate_mod = docs_cfg.optional_str("activate_module").strip()
    if activate_mod:
        importlib.import_module(activate_mod)

    cfg_title = docs_cfg.optional_str("project_title").strip()
    cfg_exts = docs_cfg.optional_str_tuple("sphinx_extensions", non_empty_items=True)
    intersphinx_targets = docs_cfg.optional_str_dict("intersphinx")
    extra_excludes = docs_cfg.optional_str_tuple("exclude_patterns", non_empty_items=True)
    logo_rel = docs_cfg.optional_str("html_logo").strip()
    favicon_rel = docs_cfg.optional_str("html_favicon").strip()

    identity = discover_project_identity(resolved_root)
    author_name = _read_primary_author(resolved_root)
    release_str = str(identity.version)
    short_version = ".".join(release_str.split(".")[:2])
    auto_exts = ("sphinx.ext.intersphinx",) if intersphinx_targets else ()
    extensions = list(
        dict.fromkeys((*DEFAULT_SPHINX_EXTENSIONS, *auto_exts, *cfg_exts, *extra_extensions))
    )
    effective_title = project_title.strip() or cfg_title or identity.package_name

    settings: dict[str, object] = {
        "project": effective_title,
        "author": author_name,
        "copyright": f"2026, {author_name}",
        "release": release_str,
        "version": short_version,
        "extensions": extensions,
        "exclude_patterns": list(dict.fromkeys((*DEFAULT_EXCLUDE_PATTERNS, *extra_excludes))),
        "pygments_style": "sphinx",
        "html_theme": "sphinx_rtd_theme",
        "html_theme_options": {
            "navigation_depth": 4,
            "titles_only": False,
            "logo_only": bool(logo_rel),
        },
        "napoleon_google_docstring": True,
        "napoleon_numpy_docstring": True,
        "napoleon_include_init_with_doc": True,
        "napoleon_include_private_with_doc": False,
        "napoleon_include_special_with_doc": True,
        "napoleon_attr_annotations": True,
        "autodoc_default_options": {
            "members": True,
            "member-order": "bysource",
            "special-members": "__init__",
            "undoc-members": True,
            "exclude-members": "__weakref__",
        },
    }
    templates_dir = resolved_doc_dir / "_templates"
    if templates_dir.is_dir():
        settings.update({"templates_path": [str(templates_dir)]})
    if logo_rel:
        settings.update({"html_logo": str((resolved_root / logo_rel).resolve())})
    if favicon_rel:
        settings.update({"html_favicon": str((resolved_root / favicon_rel).resolve())})
    if intersphinx_targets:
        settings.update({"intersphinx_mapping": _resolve_intersphinx_mapping(intersphinx_targets)})

    namespace.update(settings)


def build_project_docs(
    repo_root: Path,
    output_dir: Path,
    *,
    doc_root_override: str = "",
) -> int:
    """Build HTML documentation via Sphinx, projecting a zero-copy conf.py when absent."""
    resolved_root = repo_root.resolve()
    docs_cfg = load_release_ops_section(resolved_root, "docs")
    configured_rel = docs_cfg.optional_str("doc_root", default="docs/source") or "docs/source"
    doc_dir = (
        Path(doc_root_override).resolve()
        if doc_root_override
        else (resolved_root / configured_rel).resolve()
    )
    if not doc_dir.is_dir():
        raise FileNotFoundError(f"Sphinx source directory does not exist: {doc_dir}")
    resolved_out = output_dir.resolve()
    env = dict(os.environ)
    ensure_headless_qt_environment(env)

    if (doc_dir / "conf.py").is_file():
        completed = subprocess.run(
            (
                sys.executable,
                "-m",
                "sphinx",
                "-E",
                "-W",
                "--keep-going",
                "-b",
                "html",
                str(doc_dir),
                str(resolved_out),
            ),
            cwd=str(resolved_root),
            env=env,
            check=False,
        )
        return int(completed.returncode)

    with tempfile.TemporaryDirectory(prefix="release-ops-sphinx-conf-") as tmp_conf:
        conf_file = Path(tmp_conf) / "conf.py"
        conf_lines = (
            "from pathlib import Path",
            "from release_ops.sphinx_ext import configure_sphinx",
            f"configure_sphinx(globals(), Path({str(resolved_root)!r}), doc_dir_override={str(doc_dir)!r})",
            "",
        )
        conf_file.write_text("\n".join(conf_lines), encoding="utf-8")
        completed = subprocess.run(
            (
                sys.executable,
                "-m",
                "sphinx",
                "-E",
                "-W",
                "--keep-going",
                "-b",
                "html",
                "-c",
                tmp_conf,
                str(doc_dir),
                str(resolved_out),
            ),
            cwd=str(resolved_root),
            env=env,
            check=False,
        )
        return int(completed.returncode)


def _resolve_target(spec: str) -> object:
    if ":" not in spec:
        raise ValueError(
            f"Target {spec!r} must use 'package.module:SymbolName' syntax."
        )
    module_name, attr_path = spec.split(":", 1)
    mod = importlib.import_module(module_name.strip())
    return operator.attrgetter(attr_path.strip())(mod)


def _format_default(field: dataclasses.Field[object]) -> str:
    if field.default is not dataclasses.MISSING:
        return f"``{field.default!r}``"
    if field.default_factory is not dataclasses.MISSING:
        return "*(factory)*"
    return "*(required)*"


def render_dataclass_fields_rst(spec: str) -> tuple[str, ...]:
    """Render an RST list-table of declared dataclass fields for ``spec``."""
    target = _resolve_target(spec)
    if not dataclasses.is_dataclass(target):
        raise TypeError(f"Target {spec!r} is not a dataclass.")
    doc_first_line = (inspect.getdoc(target) or "").splitlines()[:1]
    lines: list[str] = []
    if doc_first_line:
        lines.extend((doc_first_line[0], ""))
    lines.extend(
        (
            f".. list-table:: Declared fields of ``{spec.split(':', 1)[1]}``",
            "   :header-rows: 1",
            "   :widths: 28 42 30",
            "",
            "   * - Field",
            "     - Type",
            "     - Default",
        )
    )
    for field in dataclasses.fields(target):
        type_text = str(field.type).replace("`", "")
        lines.extend(
            (
                f"   * - ``{field.name}``",
                f"     - ``{type_text}``",
                f"     - {_format_default(field)}",
            )
        )
    lines.append("")
    return tuple(lines)


def _iter_subclasses_dfs(root_cls: type) -> tuple[type, ...]:
    seen: set[type] = set()
    ordered: list[type] = []
    stack: list[type] = list(reversed(root_cls.__subclasses__()))
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        ordered.append(current)
        stack.extend(reversed(current.__subclasses__()))
    return tuple(sorted(ordered, key=lambda cls: (cls.__module__, cls.__qualname__)))


def render_family_members_rst(spec: str) -> tuple[str, ...]:
    """Render an RST list-table of nominal subclasses under ``spec``."""
    target = _resolve_target(spec)
    if not inspect.isclass(target):
        raise TypeError(f"Target {spec!r} is not a class.")
    members = _iter_subclasses_dfs(target)
    lines: list[str] = [
        f".. list-table:: Registered subclasses of ``{target.__qualname__}``",
        "   :header-rows: 1",
        "   :widths: 30 35 35",
        "",
        "   * - Class",
        "     - Module",
        "     - Summary",
    ]
    for member in members:
        summary_lines = (inspect.getdoc(member) or "").splitlines()
        summary = summary_lines[0].strip() if summary_lines else "Declared member."
        lines.extend(
            (
                f"   * - ``{member.__qualname__}``",
                f"     - ``{member.__module__}``",
                f"     - {summary}",
            )
        )
    lines.append("")
    return tuple(lines)


def setup(app: object) -> dict[str, object]:
    """Register OpenHCSDev Diataxis introspection directives with Sphinx."""
    from docutils.parsers.rst import Directive

    class _DataclassFieldsDirective(Directive):
        required_arguments = 1
        optional_arguments = 0
        final_argument_whitespace = False
        has_content = False

        def run(self) -> list[object]:
            source = self.state.document.current_source or "<openhcsdev-dataclass-fields>"
            rst_lines = list(render_dataclass_fields_rst(self.arguments[0].strip()))
            self.state_machine.insert_input(rst_lines, source)
            return []

    class _FamilyMembersDirective(Directive):
        required_arguments = 1
        optional_arguments = 0
        final_argument_whitespace = False
        has_content = False

        def run(self) -> list[object]:
            source = self.state.document.current_source or "<openhcsdev-family-members>"
            rst_lines = list(render_family_members_rst(self.arguments[0].strip()))
            self.state_machine.insert_input(rst_lines, source)
            return []

    add_directive = operator.attrgetter("add_directive")(app)
    add_directive("openhcsdev-dataclass-fields", _DataclassFieldsDirective)
    add_directive("openhcsdev-family-members", _FamilyMembersDirective)
    return {
        "version": "0.5.1",
        "parallel_read_safe": True,
        "parallel_write_safe": True,
    }
