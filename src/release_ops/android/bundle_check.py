"""Verify an assembled Android bundle under isolated -S -B -O1 execution and AST lazy-import BFS."""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from release_ops.android.app_folder import is_declared_entry
from release_ops.android.assemble import assemble_android_app_folder
from release_ops.android.closure import compute_apk_closure
from release_ops.android.recipe_built import (
    probe_script_path,
    python_optimize_level,
    query_runtime_environment_facts,
    recipe_import_names,
)
from release_ops.android.spec import (
    ANDROID_ABSENT_C_EXTENSIONS,
    COMPILED_RECIPE_DISTRIBUTIONS,
    AndroidPackagingError,
    AndroidProjectSpec,
    discover_android_project_spec,
)
from release_ops.boundary import BoundaryDecodeError, decode_json_str_tuple

OPTIONAL_EXCEPTIONS: frozenset[str] = frozenset({"ImportError", "ModuleNotFoundError", "Exception", "BaseException"})
STATIC_GUARD_EXPRESSIONS: frozenset[str] = frozenset(
    {
        "TYPE_CHECKING",
        "typing.TYPE_CHECKING",
        '__name__ == "__main__"',
        "__name__ == '__main__'",
    }
)


@dataclass(frozen=True, slots=True)
class ImportSite:
    """One resolved import statement inside a Python module."""

    importer: str
    line: int
    imported: str
    lazy: bool

    def render(self) -> str:
        return f"{self.importer}:{self.line} imports {self.imported}"


class _ImportCollector(ast.NodeVisitor):
    """Collect module-level and function-local imports while skipping TYPE_CHECKING and optional try blocks."""

    def __init__(self, module: str, *, is_package: bool) -> None:
        self.module = module
        self.package = module if is_package else module.rpartition(".")[0]
        self.depth = 0
        self.sites: list[ImportSite] = []

    def _record(self, line: int, imported: str) -> None:
        if imported:
            self.sites.append(ImportSite(self.module, line, imported, self.depth > 0))

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._record(node.lineno, alias.name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        parts = self.package.split(".") if self.package else []
        base = parts[: len(parts) - node.level + 1] if node.level else []
        tail = [node.module] if node.module else []
        source = ".".join([*base, *tail])
        self._record(node.lineno, source)
        for alias in node.names:
            if alias.name != "*":
                qualified = f"{source}.{alias.name}" if source else alias.name
                self._record(node.lineno, qualified)

    def _visit_nested_scope(self, node: ast.AST) -> None:
        self.depth += 1
        self.generic_visit(node)
        self.depth -= 1

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_nested_scope(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_nested_scope(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._visit_nested_scope(node)

    def visit_If(self, node: ast.If) -> None:
        is_guarded = ast.unparse(node.test).strip() in STATIC_GUARD_EXPRESSIONS
        statements = node.orelse if is_guarded else (*node.body, *node.orelse)
        for stmt in statements:
            self.visit(stmt)

    def _visit_try_block(self, node: ast.Try | ast.TryStar) -> None:
        caught_names: set[str] = set()
        has_bare_except = False
        for handler in node.handlers:
            if not handler.type:
                has_bare_except = True
            else:
                for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", ast.unparse(handler.type)):
                    caught_names.add(token)
        is_optional = has_bare_except or bool(caught_names & OPTIONAL_EXCEPTIONS)
        body_stmts = () if is_optional else tuple(node.body)
        for stmt in (*body_stmts, *node.handlers, *node.orelse, *node.finalbody):
            self.visit(stmt)

    def visit_Try(self, node: ast.Try) -> None:
        self._visit_try_block(node)

    def visit_TryStar(self, node: ast.TryStar) -> None:
        self._visit_try_block(node)


import re


class ShippedTree:
    """Static view over modules shipped in the assembled APK folder plus p4a recipes."""

    def __init__(
        self,
        roots: tuple[Path, ...],
        forbidden_ui_prefixes: tuple[str, ...],
    ) -> None:
        for root in roots:
            if not root.is_dir():
                raise AndroidPackagingError(f"ShippedTree root directory does not exist: {root}")
        self.roots = roots
        self.forbidden_ui_prefixes = forbidden_ui_prefixes
        self.tops = frozenset(
            path.name.split(".")[0]
            for root in roots
            for path in root.iterdir()
        )
        self._parsed_sites: dict[str, tuple[ImportSite, ...]] = {}

    def ships(self, module_name: str) -> bool:
        top = module_name.split(".")[0]
        if top in self.tops:
            return True
        return top in sys.stdlib_module_names or top in sys.builtin_module_names

    def is_module(self, module_name: str) -> bool:
        parts = module_name.split(".")
        for root in self.roots:
            base = root.joinpath(*parts)
            if (base / "__init__.py").is_file() or base.with_suffix(".py").is_file():
                return True
        return False

    def is_forbidden_ui(self, module_name: str, loaded: frozenset[str]) -> bool:
        if module_name in loaded:
            return False
        matches_prefix = any(
            module_name == prefix or module_name.startswith(f"{prefix}.")
            for prefix in self.forbidden_ui_prefixes
        )
        return matches_prefix and self.is_module(module_name)

    def sites(self, module_name: str) -> tuple[ImportSite, ...]:
        if module_name in self._parsed_sites:
            return self._parsed_sites[module_name]
        parts = module_name.split(".")
        resolved: tuple[ImportSite, ...] = ()
        for root in self.roots:
            base = root.joinpath(*parts)
            candidates = ((base / "__init__.py", True), (base.with_suffix(".py"), False))
            found = False
            for file_path, is_pkg in candidates:
                if file_path.is_file():
                    collector = _ImportCollector(module_name, is_package=is_pkg)
                    collector.visit(ast.parse(file_path.read_bytes(), str(file_path)))
                    resolved = tuple(collector.sites)
                    found = True
                    break
            if found:
                break
        self._parsed_sites[module_name] = resolved
        return resolved

    def reaching(
        self,
        start_site: ImportSite,
        loaded: frozenset[str],
    ) -> list[tuple[ImportSite, ...]]:
        visited: set[str] = set()
        queue: deque[tuple[ImportSite, ...]] = deque([(start_site,)])
        while queue:
            chain = queue.popleft()
            last = chain[-1]
            if not self.ships(last.imported) or self.is_forbidden_ui(last.imported, loaded):
                return [chain]
            segments = last.imported.split(".")
            for depth in range(1, len(segments) + 1):
                mod = ".".join(segments[:depth])
                if mod in loaded or mod in visited:
                    continue
                if segments[0] not in self.tops:
                    continue
                visited.add(mod)
                for onward in self.sites(mod):
                    if not onward.lazy:
                        queue.append((*chain, onward))
        return []

    def lazy_findings(
        self,
        loaded: frozenset[str],
    ) -> dict[str, tuple[ImportSite, ...]]:
        findings: dict[str, tuple[ImportSite, ...]] = {}
        seen_statements: set[tuple[str, int]] = set()
        for module_name in sorted(loaded):
            for site in self.sites(module_name):
                stmt_key = (site.importer, site.line)
                if not site.lazy or stmt_key in seen_statements:
                    continue
                for chain in self.reaching(site, loaded):
                    seen_statements.add(stmt_key)
                    findings[f"{site.importer} -> {site.imported}"] = chain
        return findings


def _describe_chain(chain: tuple[ImportSite, ...]) -> str:
    return " -> ".join((chain[0].render(), *(step.imported for step in chain[1:])))


def check_assembled_android_bundle(
    spec: AndroidProjectSpec,
    *,
    app_dir: Path,
    runtime_python: Path,
) -> tuple[str, ...]:
    """Verify bytecode completeness, site-packages-free cold import, and lazy-import reachability."""
    resolved_app = app_dir.resolve()
    resolved_python = runtime_python.absolute()
    optimize = python_optimize_level()
    facts = query_runtime_environment_facts(resolved_python, spec.extra_recipes)
    pyc_tag = f"{facts.cache_tag}.opt-{optimize}" if optimize else facts.cache_tag

    package_entries = [
        entry for entry in resolved_app.iterdir() if not is_declared_entry(entry.name, spec)
    ]
    sources: list[Path] = []
    for entry in package_entries:
        if entry.is_dir():
            sources.extend(sorted(entry.rglob("*.py")))
        elif entry.suffix == ".py":
            sources.append(entry)

    uncompiled = [
        source
        for source in sources
        if not (source.parent / "__pycache__" / f"{source.stem}.{pyc_tag}.pyc").is_file()
    ]
    if uncompiled:
        raise AndroidPackagingError(
            f"{len(uncompiled)} shipped module(s) missing {pyc_tag}.pyc bytecode, e.g. {uncompiled[0]}"
        )

    installed_recipe_imports = frozenset(
        imp_name
        for imp_name, dist_name in COMPILED_RECIPE_DISTRIBUTIONS
        if dist_name in facts.dist_versions
    )
    all_recipe_candidates = (
        installed_recipe_imports
        | frozenset(facts.dist_versions.keys())
        | frozenset(entry.name for entry in package_entries)
    )
    recipe_names = recipe_import_names(
        spec.buildozer_requirements(all_recipe_candidates, facts.dist_versions)
    )

    with TemporaryDirectory(prefix="openhcs-android-check-") as temp_root:
        recipes_dir = Path(temp_root) / "recipes"
        recipes_dir.mkdir(parents=True, exist_ok=True)
        for name in sorted(recipe_names):
            for site_dir in facts.site_dirs:
                if not site_dir.is_dir():
                    continue
                for candidate in sorted(site_dir.glob(f"{name}*")):
                    link_path = recipes_dir / candidate.name
                    if not link_path.exists():
                        try:
                            link_path.symlink_to(candidate, target_is_directory=candidate.is_dir())
                        except OSError:
                            if candidate.is_dir():
                                shutil.copytree(candidate, link_path)
                            else:
                                shutil.copy2(candidate, link_path)

        kept_dir = Path(temp_root) / "kept"
        kept_dir.mkdir(parents=True, exist_ok=True)
        sb_args: list[str] = [
            str(resolved_python),
            "-S",
            "-B",
            str(probe_script_path()),
            "sandbox-import",
            "--app-dir",
            str(resolved_app),
            "--recipes-dir",
            str(recipes_dir),
            "--enter",
            spec.enter_environment.render(),
            "--entrypoint",
            spec.entrypoint.render(),
        ]
        for ext_name in ANDROID_ABSENT_C_EXTENSIONS:
            sb_args.extend(("--blocked", ext_name))
        for load_target in spec.load_targets:
            sb_args.extend(("--load-target", load_target.render()))

        child_env = dict(os.environ.items()) | {
            "PYTHONOPTIMIZE": str(optimize),
            "OPENHCS_APK_APP_DIR": str(resolved_app),
            "HOME": str(kept_dir / "home"),
            "XDG_STATE_HOME": str(kept_dir / "state"),
            "XDG_CONFIG_HOME": str(kept_dir / "config"),
            "QT_QPA_PLATFORM": "offscreen",
        }
        proc = subprocess.run(
            tuple(sb_args),
            cwd=str(recipes_dir),
            env=child_env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip()
            raise AndroidPackagingError(
                f"Isolated Android -S -B bundle import failed for {spec.identity.package_name}:\n{detail}"
            )

        last_line = proc.stdout.strip().splitlines()[-1]
        try:
            loaded_modules = frozenset(
                decode_json_str_tuple(last_line, context="loaded sys.modules")
            )
        except BoundaryDecodeError as exc:
            raise AndroidPackagingError(str(exc)) from exc

        tree = ShippedTree((resolved_app, recipes_dir), spec.forbidden_ui_prefixes)
        lazy_map = tree.lazy_findings(loaded_modules)

    allowed_keys = frozenset(key for key, _reason in spec.known_lazy_imports)
    new_keys = sorted(set(lazy_map) - allowed_keys)
    gone_keys = sorted(allowed_keys - set(lazy_map)) if spec.strict_known_lazy else []
    if new_keys or gone_keys:
        lines: list[str] = []
        for key in new_keys:
            lines.append(f"NEW LAZY   {_describe_chain(lazy_map[key])}")
        for key in gone_keys:
            lines.append(f"GONE       {key}: remove stale entry from [tool.release-ops.android.known_lazy]")
        raise AndroidPackagingError("\n".join(lines))

    return tuple(sorted(loaded_modules))


def _stage_and_check_in_dir(
    spec: AndroidProjectSpec,
    target_app_dir: Path,
    runtime_python: Path,
    profile_paths: tuple[Path, ...],
) -> tuple[AndroidProjectSpec, tuple[str, ...], tuple[str, ...]]:
    resolved_app = target_app_dir.resolve()
    resolved_app.mkdir(parents=True, exist_ok=True)
    closure_path = resolved_app / "closure.json"
    compute_apk_closure(spec, runtime_python=runtime_python, output_path=closure_path)
    shipped = assemble_android_app_folder(
        spec,
        closure_path=closure_path,
        app_dir=resolved_app,
        runtime_python=runtime_python,
        profile_paths=profile_paths,
    )
    loaded = check_assembled_android_bundle(
        spec,
        app_dir=resolved_app,
        runtime_python=runtime_python,
    )
    return spec, shipped, loaded


def run_full_bundle_check(
    repo_root: Path,
    *,
    runtime_python: Path,
    app_dirs: tuple[Path, ...] = (),
    profile_paths: tuple[Path, ...] = (),
) -> tuple[AndroidProjectSpec, tuple[str, ...], tuple[str, ...]]:
    """Run closure discovery, folder assembly, and isolated -S -B Android bundle verification."""
    spec = discover_android_project_spec(repo_root)
    for explicit_app_dir in app_dirs:
        return _stage_and_check_in_dir(spec, explicit_app_dir, runtime_python, profile_paths)

    with TemporaryDirectory(prefix="openhcs-android-bundle-") as temp_dir:
        return _stage_and_check_in_dir(
            spec,
            Path(temp_dir) / "app",
            runtime_python,
            profile_paths,
        )
