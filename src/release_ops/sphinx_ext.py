"""Reusable Sphinx configuration and live code-derived Diataxis reference directives."""

from __future__ import annotations

import dataclasses
import importlib
import inspect
import operator
from collections.abc import MutableMapping, Sequence
from pathlib import Path

from release_ops.boundary import BoundaryMap
from release_ops.versioning import discover_project_identity

DEFAULT_SPHINX_EXTENSIONS = (
    "sphinx.ext.autodoc",
    "sphinx.ext.napoleon",
    "sphinx.ext.viewcode",
    "sphinx_rtd_theme",
    "release_ops.sphinx_ext",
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


def configure_sphinx(
    namespace: MutableMapping[str, object],
    repo_root: Path,
    *,
    project_title: str = "",
    extra_extensions: Sequence[str] = (),
) -> None:
    """Populate standard OpenHCSDev Sphinx conf.py settings directly from pyproject.toml."""
    resolved_root = repo_root.resolve()
    identity = discover_project_identity(resolved_root)
    author_name = _read_primary_author(resolved_root)
    release_str = str(identity.version)
    short_version = ".".join(release_str.split(".")[:2])
    extensions = list(dict.fromkeys((*DEFAULT_SPHINX_EXTENSIONS, *extra_extensions)))
    namespace.update(
        {
            "project": project_title.strip() or identity.package_name,
            "author": author_name,
            "copyright": f"2026, {author_name}",
            "release": release_str,
            "version": short_version,
            "extensions": extensions,
            "exclude_patterns": ["_build", "Thumbs.db", ".DS_Store"],
            "html_theme": "sphinx_rtd_theme",
        }
    )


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
        "version": "0.4.0",
        "parallel_read_safe": True,
        "parallel_write_safe": True,
    }
