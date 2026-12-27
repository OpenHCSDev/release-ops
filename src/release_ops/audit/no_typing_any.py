"""Zero-tolerance AST gate banning typing.Any and typing.cast across Python trees."""

from __future__ import annotations

import ast
from collections.abc import Sequence
from functools import singledispatch
from pathlib import Path

DEFAULT_CANDIDATE_TREES = ("src", "scripts", "benchmark", "tests", ".github")
BANNED_SYMBOL = "A" + "ny"
BANNED_CAST_SYMBOL = "ca" + "st"
TYPING_MODULES = frozenset({"typing", "typing_extensions"})
QUOTE_PREFIXES = (chr(39), chr(34))


@singledispatch
def _ast_name_id(node: object) -> str | None:
    return None


@_ast_name_id.register(ast.Name)
def _(node: ast.Name) -> str | None:
    return node.id


class _TypingAnyAstScanner(ast.NodeVisitor):
    """Single-pass AST visitor recording prohibited typing.Any and typing.cast usages."""

    def __init__(self, relative_path: Path) -> None:
        self._path = relative_path.as_posix()
        self._annotation_depth = 0
        self._string_probe = False
        self.matched_in_probe = False
        self._typing_module_aliases: set[str] = set()
        self.violations: set[tuple[int, int, str]] = set()

    def _record(self, line: int, col: int, tag: str, detail: str) -> None:
        if self._string_probe:
            self.matched_in_probe = True
            return
        self.violations.add((line, col, f"{self._path}:{line}:{col + 1}: [{tag}] {detail}"))

    def _visit_annotation(self, expr: ast.expr) -> None:
        self._annotation_depth += 1
        self.visit(expr)
        self._annotation_depth -= 1

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            mod_name = alias.name
            if mod_name in TYPING_MODULES:
                asname = alias.asname
                self._typing_module_aliases.add(mod_name if asname is None else asname)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        mod_name = node.module
        if mod_name in TYPING_MODULES:
            for alias in node.names:
                sym = alias.name
                if sym == BANNED_SYMBOL:
                    self._record(
                        node.lineno,
                        node.col_offset,
                        "BAN-TYPING-ANY",
                        f"Importing {BANNED_SYMBOL} from {mod_name} is banned; use nominal or generic types.",
                    )
                elif sym in (BANNED_CAST_SYMBOL, "*"):
                    self._record(
                        node.lineno,
                        node.col_offset,
                        "BAN-TYPING-CAST",
                        f"Importing {sym} from {mod_name} is banned; use nominal types or boundary decoders.",
                    )

    def visit_Name(self, node: ast.Name) -> None:
        if node.id == BANNED_SYMBOL:
            self._record(
                node.lineno,
                node.col_offset,
                "BAN-TYPING-ANY",
                f"Using {BANNED_SYMBOL} is banned; use nominal or generic types.",
            )

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr == BANNED_SYMBOL:
            self._record(
                node.lineno,
                node.col_offset,
                "BAN-TYPING-ANY",
                f"Using .{BANNED_SYMBOL} is banned; use nominal or generic types.",
            )
        elif (
            node.attr == BANNED_CAST_SYMBOL
            and _ast_name_id(node.value) in self._typing_module_aliases
        ):
            self._record(
                node.lineno,
                node.col_offset,
                "BAN-TYPING-CAST",
                f"Using .{BANNED_CAST_SYMBOL} is banned; use nominal types or boundary decoders.",
            )
        self.generic_visit(node)

    def visit_arg(self, node: ast.arg) -> None:
        ann = node.annotation
        if ann is not None:
            self._visit_annotation(ann)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        ret = node.returns
        if ret is not None:
            self._visit_annotation(ret)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        ret = node.returns
        if ret is not None:
            self._visit_annotation(ret)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._visit_annotation(node.annotation)
        val = node.value
        if val is not None:
            self.visit(val)

    def visit_Constant(self, node: ast.Constant) -> None:
        if self._annotation_depth <= 0 or self._string_probe:
            return
        val = node.value
        if val is None or not repr(val).startswith(QUOTE_PREFIXES):
            return
        try:
            parsed = ast.parse(str(val), mode="eval")
        except SyntaxError:
            return
        probe = _TypingAnyAstScanner(Path(self._path))
        probe._string_probe = True
        probe.visit(parsed)
        if probe.matched_in_probe:
            self._record(
                node.lineno,
                node.col_offset,
                "BAN-TYPING-ANY",
                f"Stringized {BANNED_SYMBOL} annotation is banned; use nominal or generic types.",
            )


def scan_source(source: str, relative_path: Path) -> tuple[str, ...]:
    tree = ast.parse(source, filename=relative_path.as_posix())
    scanner = _TypingAnyAstScanner(relative_path)
    scanner.visit(tree)
    return tuple(msg for _line, _col, msg in sorted(scanner.violations))


def discover_scan_trees(root: Path) -> tuple[Path, ...]:
    found: list[Path] = []
    seen: set[Path] = set()
    for name in DEFAULT_CANDIDATE_TREES:
        candidate = root / name
        if candidate.exists():
            seen.add(candidate.resolve())
            found.append(candidate)
    # Also include flat top-level Python packages (e.g. openhcs/).
    for child in sorted(root.iterdir()):
        if (
            child.is_dir()
            and not child.name.startswith(".")
            and child.name not in {"external", "vendor", "build", "dist", "docs", "website", "paper", "packaging"}
            and child.resolve() not in seen
            and ((child / "__init__.py").is_file() or any(child.glob("*.py")))
        ):
            seen.add(child.resolve())
            found.append(child)
    return tuple(found)


def iter_python_files(root: Path, targets: Sequence[Path] = ()) -> tuple[Path, ...]:
    search_roots = tuple(targets) if targets else discover_scan_trees(root)
    collected: list[Path] = []
    for item in search_roots:
        resolved = item if item.is_absolute() else (root / item)
        if not resolved.exists():
            continue
        if resolved.is_file() and resolved.suffix == ".py":
            collected.append(resolved)
        elif resolved.is_dir():
            collected.extend(sorted(resolved.rglob("*.py")))
    return tuple(collected)


def scan_repository(root: Path, targets: Sequence[Path] = ()) -> tuple[str, ...]:
    violations: list[str] = []
    root_resolved = root.resolve()
    for file_path in iter_python_files(root, targets):
        file_resolved = file_path.resolve()
        rel = (
            file_resolved.relative_to(root_resolved)
            if file_resolved.is_relative_to(root_resolved)
            else file_path
        )
        violations.extend(scan_source(file_path.read_text(encoding="utf-8"), rel))
    return tuple(violations)


def _read_git_blob_text(repo: Path, revision: str, rel_posix: str) -> str | None:
    import subprocess

    probe = subprocess.run(
        ("git", "-C", str(repo), "cat-file", "-e", f"{revision}:{rel_posix}"),
        capture_output=True,
        check=False,
    )
    if probe.returncode != 0:
        return None
    raw = subprocess.run(
        ("git", "-C", str(repo), "show", f"{revision}:{rel_posix}"),
        capture_output=True,
        check=True,
    ).stdout
    return raw.decode("utf-8")


def ratchet_repository(repo: Path, *, base: str, head: str) -> tuple[str, ...]:
    """Ensure changed Python files between ``base`` and ``head`` add zero new Any/cast usages."""
    import subprocess

    resolved_repo = repo.resolve()
    resolved_base = (
        subprocess.run(
            ("git", "-C", str(resolved_repo), "rev-parse", "--verify", f"{base}^{{commit}}"),
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    )
    resolved_head = (
        subprocess.run(
            ("git", "-C", str(resolved_repo), "rev-parse", "--verify", f"{head}^{{commit}}"),
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    )
    tree_names = tuple(
        path.resolve().relative_to(resolved_repo).as_posix()
        for path in discover_scan_trees(resolved_repo)
    )
    if not tree_names:
        return ()
    diff_out = subprocess.run(
        (
            "git",
            "-C",
            str(resolved_repo),
            "diff",
            "--no-renames",
            "--name-only",
            "-z",
            resolved_base,
            resolved_head,
            "--",
            *tree_names,
        ),
        capture_output=True,
        check=True,
    ).stdout
    changed_paths = tuple(
        entry.decode("utf-8")
        for entry in diff_out.split(b"\0")
        if entry.endswith(b".py")
    )
    regressions: list[str] = []
    for rel_posix in sorted(changed_paths):
        after_src = _read_git_blob_text(resolved_repo, resolved_head, rel_posix)
        if after_src is None:
            continue
        before_src = _read_git_blob_text(resolved_repo, resolved_base, rel_posix)
        before_violations = (
            scan_source(before_src, Path(rel_posix)) if before_src is not None else ()
        )
        after_violations = scan_source(after_src, Path(rel_posix))
        if len(after_violations) > len(before_violations):
            delta = len(after_violations) - len(before_violations)
            regressions.append(
                f"{rel_posix}: typing.Any/cast count increased by +{delta} "
                f"({len(before_violations)} -> {len(after_violations)})"
            )
            regressions.extend(f"  {item}" for item in after_violations)
    return tuple(regressions)
