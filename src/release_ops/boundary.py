"""Single foreign-payload boundary adapter for JSON, TOML, YAML, and Python AST inputs."""

from __future__ import annotations

import ast
import json
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

QUOTE_PREFIXES = (chr(39), chr(34))


class BoundaryDecodeError(ValueError):
    """Raised when an untyped external document violates the expected boundary shape."""


def _as_raw_dict(raw: object) -> Mapping[str, object] | None:
    if isinstance(raw, dict):
        return {str(key): value for key, value in raw.items()}
    return None


def _require_raw_dict(raw: object, *, context: str) -> Mapping[str, object]:
    mapping = _as_raw_dict(raw)
    if mapping is None:
        raise BoundaryDecodeError(f"{context} must be a mapping.")
    return mapping


def _as_raw_list(raw: object) -> list[object] | None:
    if isinstance(raw, list):
        return raw
    return None


def _require_raw_list(raw: object, *, context: str) -> list[object]:
    items = _as_raw_list(raw)
    if items is None:
        raise BoundaryDecodeError(f"{context} must be a list.")
    return items


def _require_raw_str(raw: object, *, context: str, non_empty: bool = False) -> str:
    if not isinstance(raw, str):
        raise BoundaryDecodeError(f"{context} must be a string.")
    if non_empty and not raw.strip():
        raise BoundaryDecodeError(f"{context} must be a non-empty string.")
    return raw


def _require_raw_int(raw: object, *, context: str) -> int:
    if type(raw) is not int:
        raise BoundaryDecodeError(f"{context} must be an integer.")
    return raw


def _require_raw_bool(raw: object, *, context: str) -> bool:
    if raw is True:
        return True
    if raw is False:
        return False
    raise BoundaryDecodeError(f"{context} must be a boolean.")


@dataclass(frozen=True, slots=True)
class BoundaryMap:
    """Typed decoder over an untyped JSON, TOML, or YAML mapping."""

    _data: Mapping[str, object]
    context: str = "mapping"

    @classmethod
    def empty(cls, context: str = "mapping") -> BoundaryMap:
        return cls({}, context=context)

    @classmethod
    def from_raw(cls, raw: object, *, context: str = "mapping") -> BoundaryMap:
        return cls(_require_raw_dict(raw, context=context), context=context)

    @classmethod
    def from_json(cls, text: str, *, context: str = "JSON payload") -> BoundaryMap:
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise BoundaryDecodeError(f"{context} is not valid JSON: {exc}") from exc
        return cls.from_raw(parsed, context=context)

    @classmethod
    def from_toml(cls, path: Path) -> BoundaryMap:
        try:
            parsed = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise BoundaryDecodeError(f"Invalid TOML in {path}: {exc}") from exc
        return cls.from_raw(parsed, context=str(path))

    @classmethod
    def from_yaml_optional(cls, text: str, *, context: str = "YAML document") -> BoundaryMap | None:
        mapping = _as_raw_dict(yaml.safe_load(text))
        if mapping is None:
            return None
        return cls(mapping, context=context)

    def has(self, key: str) -> bool:
        return key in self._data

    def is_empty(self) -> bool:
        return not self._data

    def keys(self) -> tuple[str, ...]:
        return tuple(self._data.keys())

    def optional_string_elements(self, key: str) -> tuple[str, ...]:
        if key not in self._data:
            return ()
        items = _require_raw_list(self._data[key], context=f"{self.context}.{key}")
        return tuple(
            _require_raw_str(item, context=f"{self.context}.{key}[]")
            for item in items
            if not _as_raw_dict(item)
        )

    def raw_value(self, key: str) -> object:
        if key not in self._data:
            raise BoundaryDecodeError(f"{self.context} missing required key {key!r}.")
        return self._data[key]

    def require_str(self, key: str, *, non_empty: bool = False) -> str:
        val = _require_raw_str(
            self.raw_value(key),
            context=f"{self.context}.{key}",
            non_empty=non_empty,
        )
        return val.strip() if non_empty else val

    def optional_str(self, key: str, *, default: str = "") -> str:
        if key not in self._data:
            return default
        value = self._data[key]
        if value is None:
            return default
        return _require_raw_str(value, context=f"{self.context}.{key}")

    def nullable_str(self, key: str) -> str | None:
        if key not in self._data:
            raise BoundaryDecodeError(f"{self.context} missing required key {key!r}.")
        value = self._data[key]
        if value is None:
            return None
        return _require_raw_str(value, context=f"{self.context}.{key}")

    def require_int(self, key: str) -> int:
        return _require_raw_int(self.raw_value(key), context=f"{self.context}.{key}")

    def optional_int(self, key: str, *, default: int = 0) -> int:
        if key not in self._data:
            return default
        return _require_raw_int(self._data[key], context=f"{self.context}.{key}")

    def optional_bool(self, key: str, *, default: bool = False) -> bool:
        if key not in self._data:
            return default
        return _require_raw_bool(self._data[key], context=f"{self.context}.{key}")

    def require_map(self, key: str) -> BoundaryMap:
        return BoundaryMap.from_raw(
            self.raw_value(key),
            context=f"{self.context}.{key}",
        )

    def submap_or_empty(self, key: str) -> BoundaryMap:
        mapping = _as_raw_dict(self._data.get(key)) or {}
        return BoundaryMap(mapping, context=f"{self.context}.{key}")

    def optional_map(self, key: str) -> BoundaryMap | None:
        if key not in self._data:
            return None
        mapping = _as_raw_dict(self._data[key])
        if mapping is None:
            return None
        return BoundaryMap(mapping, context=f"{self.context}.{key}")

    def submap_or_empty(self, key: str) -> BoundaryMap:
        if key not in self._data:
            return BoundaryMap.empty(f"{self.context}.{key}")
        return BoundaryMap.from_raw(self._data[key], context=f"{self.context}.{key}")

    def optional_str_tuple(self, key: str, *, non_empty_items: bool = False) -> tuple[str, ...]:
        if key not in self._data:
            return ()
        items = _require_raw_list(self._data[key], context=f"{self.context}.{key}")
        values = tuple(
            _require_raw_str(
                item,
                context=f"{self.context}.{key}[]",
                non_empty=non_empty_items,
            )
            for item in items
        )
        return tuple(val.strip() if non_empty_items else val for val in values)

    def require_str_tuple(self, key: str, *, non_empty: bool = True) -> tuple[str, ...]:
        items = _require_raw_list(self.raw_value(key), context=f"{self.context}.{key}")
        if non_empty and not items:
            raise BoundaryDecodeError(f"{self.context}.{key} must be a non-empty list.")
        return tuple(
            _require_raw_str(item, context=f"{self.context}.{key}[]", non_empty=True).strip()
            for item in items
        )

    def optional_str_dict(self, key: str) -> dict[str, str]:
        return self.submap_or_empty(key).to_str_dict()

    def optional_str_tuple_dict(self, key: str) -> dict[str, tuple[str, ...]]:
        sub = self.submap_or_empty(key)
        return {name: sub.optional_str_tuple(name, non_empty_items=True) for name in sub.keys()}

    def require_list_items(self, key: str) -> tuple[object, ...]:
        return tuple(_require_raw_list(self.raw_value(key), context=f"{self.context}.{key}"))

    def optional_map_tuple(self, key: str) -> tuple[BoundaryMap, ...]:
        if key not in self._data:
            return ()
        items = _as_raw_list(self._data[key])
        if items is None:
            return ()
        result: list[BoundaryMap] = []
        for item in items:
            mapping = _as_raw_dict(item)
            if mapping is not None:
                result.append(BoundaryMap(mapping, context=f"{self.context}.{key}[]"))
        return tuple(result)

    def require_map_tuple(self, key: str, *, non_empty: bool = True) -> tuple[BoundaryMap, ...]:
        items = _require_raw_list(self.raw_value(key), context=f"{self.context}.{key}")
        if non_empty and not items:
            raise BoundaryDecodeError(f"{self.context}.{key} must be a non-empty list.")
        return tuple(
            BoundaryMap.from_raw(item, context=f"{self.context}.{key}[{idx}]")
            for idx, item in enumerate(items)
        )

    def entries_as_maps(self) -> tuple[tuple[str, BoundaryMap], ...]:
        result: list[tuple[str, BoundaryMap]] = []
        for key, value in self._data.items():
            mapping = _as_raw_dict(value)
            if mapping is not None:
                result.append((key, BoundaryMap(mapping, context=f"{self.context}.{key}")))
        return tuple(result)

    def to_str_dict(self) -> dict[str, str]:
        return {
            key: _require_raw_str(value, context=f"{self.context}.{key}")
            for key, value in self._data.items()
        }


def decode_json_str_tuple(
    text: str,
    *,
    non_empty_items: bool = True,
    context: str = "JSON array",
) -> tuple[str, ...]:
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BoundaryDecodeError(f"{context} is not valid JSON: {exc}") from exc
    items = _require_raw_list(parsed, context=context)
    decoded = tuple(
        _require_raw_str(item, context=f"{context}[]", non_empty=non_empty_items)
        for item in items
    )
    return tuple(item.strip() if non_empty_items else item for item in decoded)


def decode_json_map_tuple(text: str, *, context: str = "JSON object array") -> tuple[BoundaryMap, ...]:
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BoundaryDecodeError(f"{context} is not valid JSON: {exc}") from exc
    items = _require_raw_list(parsed, context=context)
    return tuple(
        BoundaryMap.from_raw(item, context=f"{context}[{index}]")
        for index, item in enumerate(items)
    )


def load_release_ops_section(repo_root: Path, section: str) -> BoundaryMap:
    """Read ``[tool.release-ops.<section>]`` from ``pyproject.toml`` (or return empty map)."""
    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        return BoundaryMap.empty(f"tool.release-ops.{section}")
    return (
        BoundaryMap.from_toml(pyproject_path)
        .submap_or_empty("tool")
        .submap_or_empty("release-ops")
        .submap_or_empty(section)
    )


class _ModuleDunderVersionVisitor(ast.NodeVisitor):
    """Module-scope AST visitor collecting top-level ``__version__`` value expressions."""

    def __init__(self) -> None:
        self.values: list[ast.expr] = []

    def visit_Assign(self, node: ast.Assign) -> None:
        if any(ast.unparse(target) == "__version__" for target in node.targets):
            self.values.append(node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        value = node.value
        if value is not None and ast.unparse(node.target) == "__version__":
            self.values.append(value)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        del node

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        del node

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        del node


def extract_module_dunder_version(source: str, module_path: Path) -> str:
    """Extract a module-level literal ``__version__`` string from Python source."""
    tree = ast.parse(source, filename=str(module_path))
    visitor = _ModuleDunderVersionVisitor()
    for stmt in tree.body:
        visitor.visit(stmt)
    for expr in visitor.values:
        literal = ast.literal_eval(expr)
        return _require_raw_str(
            literal,
            context=f"{module_path}:__version__",
            non_empty=True,
        )
    raise BoundaryDecodeError(f"Expected literal __version__ assignment in {module_path}.")


class _ClassStringAssignmentExtractor(ast.NodeVisitor):
    def __init__(self, target_map: dict[str, str], null_names: set[str]) -> None:
        self._target_map = target_map
        self._null_names = null_names

    def _record_value(self, name: str, expr: ast.expr) -> None:
        if not name.isidentifier():
            return
        try:
            val = ast.literal_eval(expr)
        except (ValueError, SyntaxError):
            return
        if repr(val) == "None":
            self._null_names.add(name)
        elif repr(val).startswith(QUOTE_PREFIXES):
            self._target_map[name] = str(val)

    def visit_Assign(self, node: ast.Assign) -> None:
        if len(node.targets) == 1:
            self._record_value(ast.unparse(node.targets[0]), node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value:
            self._record_value(ast.unparse(node.target), node.value)


class _ClassLiteralFieldsVisitor(ast.NodeVisitor):
    """Collect literal string class attributes from top-level class declarations."""

    def __init__(self, identity_field: str, required_fields: tuple[str, ...]) -> None:
        self._identity_field = identity_field
        self._required_fields = required_fields
        self.records: list[BoundaryMap] = []

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        string_fields: dict[str, str] = {}
        null_names: set[str] = set()
        extractor = _ClassStringAssignmentExtractor(string_fields, null_names)
        for stmt in node.body:
            extractor.visit(stmt)
        if self._identity_field in null_names or self._identity_field not in string_fields:
            return
        missing = [f for f in self._required_fields if f not in string_fields]
        if missing:
            raise BoundaryDecodeError(
                f"Class {node.name} must declare literal string for {missing!r}."
            )
        self.records.append(
            BoundaryMap({f: string_fields[f] for f in self._required_fields}, context=node.name)
        )


def extract_declared_class_string_records(
    source: str,
    module_path: Path,
    *,
    identity_field: str,
    required_fields: tuple[str, ...],
) -> tuple[BoundaryMap, ...]:
    """Read top-level class literal string declarations without importing runtime modules."""
    tree = ast.parse(source, filename=str(module_path))
    visitor = _ClassLiteralFieldsVisitor(identity_field, required_fields)
    for stmt in tree.body:
        visitor.visit(stmt)
    return tuple(visitor.records)
