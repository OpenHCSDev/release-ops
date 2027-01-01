"""AST gate preventing unit-test micro-directories, mocks, fakes, and pinning slop."""

from __future__ import annotations

import ast
import subprocess
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from release_ops.audit import SourceFinding
from release_ops.boundary import QUOTE_PREFIXES, load_release_ops_section

SKIPPED_TOP_LEVEL_DIRS = frozenset(
    {
        ".git",
        ".venv",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "__pycache__",
        "build",
        "dist",
        "external",
        "scratch",
        "vendor",
    }
)
MOCK_MODULES = frozenset({"unittest.mock", "mock"})
MOCK_SYMBOLS = frozenset({"MagicMock", "Mock", "AsyncMock", "PropertyMock", "patch"})
FAKE_AFFIXES = ("Fake", "Dummy", "Stub", "Mock")
MONKEYPATCH_MUTATIONS = frozenset({"setattr", "delattr", "setitem", "delitem"})
DEFAULT_PROHIBITED_SUBDIRS = ("unit", "core", "installer", "shell", "source_contracts")
DEFAULT_INVARIANTS_SUBDIRS = ("invariants", "diagnostics")
DEFAULT_PINNING_ALLOWED_SUBDIRS = ("invariants", "fixtures")
PINNED_PREFIXES = ("docs/", ".github/workflows/", "packaging/", "website/")
PINNED_SUFFIXES = (".md", ".rst", ".yml", ".yaml", ".ps1", ".sh", ".html", ".css")


@dataclass(frozen=True, slots=True)
class SlopAuditPolicy:
    """Repository-scoped policy decoded from ``[tool.release-ops.test-slop]``."""

    prohibited_subdirs: tuple[str, ...] = DEFAULT_PROHIBITED_SUBDIRS
    allowed_subdirs: tuple[str, ...] = ()
    forbid_colocated: bool = False
    invariants_subdirs: tuple[str, ...] = DEFAULT_INVARIANTS_SUBDIRS
    pinning_allowed_subdirs: tuple[str, ...] = DEFAULT_PINNING_ALLOWED_SUBDIRS
    foreign_driver_fakes: tuple[str, ...] = ()
    strict_by_default: bool = False

    @classmethod
    def from_pyproject(cls, repo_root: Path) -> SlopAuditPolicy:
        cfg = load_release_ops_section(repo_root, "test-slop")
        if cfg.is_empty():
            return cls()
        prohibited = (
            cfg.optional_str_tuple("prohibited_subdirs", non_empty_items=True)
            if cfg.has("prohibited_subdirs")
            else DEFAULT_PROHIBITED_SUBDIRS
        )
        invariants = (
            cfg.optional_str_tuple("invariants_subdirs", non_empty_items=True)
            if cfg.has("invariants_subdirs")
            else DEFAULT_INVARIANTS_SUBDIRS
        )
        pinning = (
            cfg.optional_str_tuple("pinning_allowed_subdirs", non_empty_items=True)
            if cfg.has("pinning_allowed_subdirs")
            else DEFAULT_PINNING_ALLOWED_SUBDIRS
        )
        return cls(
            prohibited_subdirs=prohibited,
            allowed_subdirs=cfg.optional_str_tuple("allowed_subdirs", non_empty_items=True),
            forbid_colocated=cfg.optional_bool("forbid_colocated", default=False),
            invariants_subdirs=invariants,
            pinning_allowed_subdirs=pinning,
            foreign_driver_fakes=tuple(
                Path(item).as_posix()
                for item in cfg.optional_str_tuple("foreign_driver_fakes", non_empty_items=True)
            ),
            strict_by_default=cfg.optional_bool("strict_by_default", default=False),
        )


@dataclass(frozen=True, slots=True)
class SlopAuditViolation(SourceFinding):
    """One prohibited test-slop finding anchored to an exact file, line, and rule ID."""

    rule_id: str = ""

    def format(self) -> str:
        return f"{self.path.as_posix()}:{self.line}: [{self.rule_id}] {self.message}"


def _tests_subdir(relative_path: Path) -> str:
    parts = relative_path.parts
    return parts[1] if len(parts) >= 2 and parts[0] == "tests" else ""


def _is_test_module(relative_path: Path, *, forbid_colocated: bool) -> bool:
    if relative_path.parts[:1] == ("tests",):
        return True
    if not forbid_colocated:
        return False
    name = relative_path.name
    return name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"


def _is_monkeypatch_mutation(node: ast.Attribute) -> bool:
    if node.attr not in MONKEYPATCH_MUTATIONS:
        return False
    return ast.unparse(node.value) == "monkeypatch"


class _AssertPinningScanner(ast.NodeVisitor):
    """Detect ``issubclass(...)`` or ``hasattr(...)`` calls inside an ``assert`` test."""

    def __init__(self) -> None:
        self.pinned_calls: list[str] = []

    def visit_Call(self, node: ast.Call) -> None:
        fn_name = ast.unparse(node.func)
        if fn_name in ("issubclass", "hasattr"):
            self.pinned_calls.append(fn_name)
        self.generic_visit(node)


class _ReadTextDetector(ast.NodeVisitor):
    """Check whether a module invokes ``.read_text(...)``."""

    def __init__(self) -> None:
        self.has_read_text = False

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr == "read_text":
            self.has_read_text = True
        self.generic_visit(node)


class _TestSlopAstVisitor(ast.NodeVisitor):
    """Single-pass AST visitor checking rules TEST-SLOP-1 through TEST-SLOP-6."""

    def __init__(
        self,
        relative_path: Path,
        *,
        policy: SlopAuditPolicy,
        strict: bool,
        has_read_text: bool,
    ) -> None:
        self._path = relative_path
        self._subdir = _tests_subdir(relative_path)
        self._policy = policy
        self._is_foreign_driver_fake = relative_path.as_posix() in policy.foreign_driver_fakes
        self._enforces_strict_runtime = strict and not self._is_foreign_driver_fake
        self._has_read_text = has_read_text
        self._in_dict_literal = False
        self.violations: list[SlopAuditViolation] = []

    def _add(self, line: int, rule_id: str, message: str) -> None:
        self.violations.append(
            SlopAuditViolation(
                path=self._path,
                line=line,
                message=message,
                rule_id=rule_id,
            )
        )

    def check_directory_placement(self) -> None:
        parts = self._path.parts
        if self._policy.forbid_colocated and parts[:1] != ("tests",):
            self._add(
                1,
                "TEST-SLOP-1",
                "Colocated test_*.py files outside tests/ are forbidden.",
            )
            return
        if self._policy.allowed_subdirs:
            in_allowed = (
                len(parts) >= 3
                and parts[0] == "tests"
                and parts[1] in self._policy.allowed_subdirs
            )
            if not in_allowed:
                allowed = ", ".join(f"tests/{d}/" for d in self._policy.allowed_subdirs)
                self._add(1, "TEST-SLOP-1", f"Test files must live under {allowed}.")
                return
        if self._subdir and self._subdir in self._policy.prohibited_subdirs:
            self._add(
                1,
                "TEST-SLOP-1",
                f"tests/{self._subdir}/ is forbidden; write real scenarios in "
                "tests/integration/, tests/parity/, or tests/invariants/.",
            )

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name in MOCK_MODULES or alias.name.startswith("unittest.mock"):
                self._add(
                    node.lineno,
                    "TEST-SLOP-2",
                    f"Mock framework import {alias.name!r} is forbidden.",
                )

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        mod_name = node.module or ""
        if mod_name in MOCK_MODULES or mod_name.startswith("unittest.mock"):
            self._add(
                node.lineno,
                "TEST-SLOP-2",
                f"Mock framework import from {mod_name!r} is forbidden.",
            )
        else:
            for alias in node.names:
                if alias.name in MOCK_SYMBOLS:
                    self._add(
                        node.lineno,
                        "TEST-SLOP-2",
                        f"Mock symbol {alias.name!r} is forbidden.",
                    )

    def visit_Name(self, node: ast.Name) -> None:
        if node.id in MOCK_SYMBOLS:
            self._add(
                node.lineno,
                "TEST-SLOP-2",
                f"Mock symbol {node.id!r} is forbidden.",
            )
        elif self._enforces_strict_runtime and node.id == "SimpleNamespace":
            self._add(
                node.lineno,
                "TEST-SLOP-6",
                "`SimpleNamespace` stand-in object is forbidden; construct the real type.",
            )

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        bare = node.name.lstrip("_")
        if not self._is_foreign_driver_fake and (
            bare.startswith(FAKE_AFFIXES) or bare.endswith(FAKE_AFFIXES)
        ):
            self._add(
                node.lineno,
                "TEST-SLOP-3",
                f"Stand-in class {node.name!r} is forbidden; exercise the real owner.",
            )
        self.generic_visit(node)

    def visit_Assert(self, node: ast.Assert) -> None:
        if self._subdir not in self._policy.invariants_subdirs:
            probe = _AssertPinningScanner()
            probe.visit(node.test)
            for fn_name in probe.pinned_calls:
                self._add(
                    node.lineno,
                    "TEST-SLOP-4",
                    f"`assert {fn_name}(...)` pins type/attribute existence outside tests/invariants/.",
                )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if (
            self._subdir not in self._policy.invariants_subdirs
            and ast.unparse(node.func) == "inspect.getsource"
        ):
            self._add(
                node.lineno,
                "TEST-SLOP-4",
                "`inspect.getsource(...)` source-text pinning is forbidden outside tests/invariants/.",
            )
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if self._enforces_strict_runtime and _is_monkeypatch_mutation(node):
            self._add(
                node.lineno,
                "TEST-SLOP-6",
                f"`monkeypatch.{node.attr}` runtime patching is forbidden; exercise the real path.",
            )
        self.generic_visit(node)

    def visit_Dict(self, node: ast.Dict) -> None:
        previous = self._in_dict_literal
        self._in_dict_literal = True
        self.generic_visit(node)
        self._in_dict_literal = previous

    def _checks_pinned_file_constants(self) -> bool:
        if self._in_dict_literal or not self._has_read_text:
            return False
        return self._subdir not in self._policy.pinning_allowed_subdirs

    def visit_Constant(self, node: ast.Constant) -> None:
        if not self._checks_pinned_file_constants():
            return
        if not repr(node.value).startswith(QUOTE_PREFIXES):
            return
        text = str(node.value)
        if text.startswith(PINNED_PREFIXES) and text.endswith(PINNED_SUFFIXES):
            self._add(
                node.lineno,
                "TEST-SLOP-5",
                f"Pinning prose/workflow file {text!r} is forbidden outside tests/invariants/.",
            )


def check_test_module_source(
    source: str,
    relative_path: Path,
    *,
    policy: SlopAuditPolicy,
    strict: bool = False,
) -> tuple[SlopAuditViolation, ...]:
    """Scan one Python test module's source and return all test-slop violations."""
    effective_strict = strict or policy.strict_by_default
    tree = ast.parse(source, filename=relative_path.as_posix())
    read_detector = _ReadTextDetector()
    read_detector.visit(tree)
    visitor = _TestSlopAstVisitor(
        relative_path,
        policy=policy,
        strict=effective_strict,
        has_read_text=read_detector.has_read_text,
    )
    visitor.check_directory_placement()
    visitor.visit(tree)
    return tuple(visitor.violations)


def _iter_test_files(
    repo_root: Path,
    paths: Sequence[Path],
    *,
    forbid_colocated: bool,
) -> Iterable[tuple[Path, Path]]:
    resolved_root = repo_root.resolve()
    default_roots = (resolved_root,) if forbid_colocated else (resolved_root / "tests",)
    candidates = tuple(paths) if paths else default_roots
    seen: set[Path] = set()
    for candidate in candidates:
        resolved = (candidate if candidate.is_absolute() else resolved_root / candidate).resolve()
        if not resolved.exists():
            continue
        files = sorted(resolved.rglob("*.py")) if resolved.is_dir() else [resolved]
        for file_path in files:
            if file_path.suffix != ".py" or file_path in seen:
                continue
            if not file_path.is_relative_to(resolved_root):
                continue
            relative = file_path.relative_to(resolved_root)
            if relative.parts and relative.parts[0] in SKIPPED_TOP_LEVEL_DIRS:
                continue
            if not _is_test_module(relative, forbid_colocated=forbid_colocated):
                continue
            seen.add(file_path)
            yield file_path, relative


def _changed_test_relpaths(repo_root: Path, base: str, head: str) -> frozenset[Path]:
    merge_base_proc = subprocess.run(
        ("git", "-C", str(repo_root), "merge-base", base, head),
        capture_output=True,
        text=True,
        check=False,
    )
    effective_base = (
        merge_base_proc.stdout.strip() if merge_base_proc.returncode == 0 else base
    )
    diff_proc = subprocess.run(
        (
            "git",
            "-C",
            str(repo_root),
            "diff",
            "--name-only",
            "--diff-filter=ACMR",
            "-z",
            effective_base,
            head,
            "--",
            "*.py",
        ),
        capture_output=True,
        check=False,
    )
    if diff_proc.returncode != 0:
        return frozenset()
    return frozenset(
        Path(entry.decode("utf-8"))
        for entry in diff_proc.stdout.split(b"\x00")
        if entry
    )


def scan_test_slop(
    repo_root: Path,
    paths: Sequence[Path] = (),
    *,
    strict: bool = False,
    base: str = "",
    head: str = "",
) -> tuple[SlopAuditViolation, ...]:
    """Scan repository test modules and return sorted AST test-slop violations."""
    resolved_root = repo_root.resolve()
    policy = SlopAuditPolicy.from_pyproject(resolved_root)
    strict_changed = (
        _changed_test_relpaths(resolved_root, base, head) if (base and head) else frozenset()
    )
    violations: list[SlopAuditViolation] = []
    for file_path, relative_path in _iter_test_files(
        resolved_root,
        paths,
        forbid_colocated=policy.forbid_colocated,
    ):
        file_strict = strict or (relative_path in strict_changed)
        violations.extend(
            check_test_module_source(
                file_path.read_text(encoding="utf-8"),
                relative_path,
                policy=policy,
                strict=file_strict,
            )
        )
    return tuple(
        sorted(violations, key=lambda item: (item.path.as_posix(), item.line, item.rule_id))
    )
