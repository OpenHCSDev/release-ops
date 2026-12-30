"""Single foreign-payload boundary adapter for JSON, TOML, YAML, and Python AST inputs."""

from __future__ import annotations

import ast
import json
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml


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


@dataclass(frozen=True, slots=True)
class BoundaryMap:
    """Typed decoder over an untyped JSON, TOML, or YAML mapping."""

    _data: Mapping[str, object]
    context: str = "mapping"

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

    def optional_str_tuple(self, key: str) -> tuple[str, ...]:
        if key not in self._data:
            return ()
        items = _require_raw_list(self._data[key], context=f"{self.context}.{key}")
        return tuple(
            _require_raw_str(item, context=f"{self.context}.{key}[]")
            for item in items
        )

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
