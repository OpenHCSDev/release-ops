"""Diataxis four-quadrant documentation and source-backed editorial proof validator."""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import re
import textwrap
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from release_ops.audit import SourceFinding, VerifiedArtifactRole
from release_ops.boundary import (
    BoundaryDecodeError,
    BoundaryMap,
    decode_json_map_tuple,
    load_release_ops_section,
)
from release_ops.pypi import discover_local_projects
from release_ops.versioning import VersionAuthorityError, discover_project_identity

DIATAXIS_QUADRANTS = frozenset({"tutorial", "how-to", "reference", "explanation"})
AUDIT_DISPOSITIONS = frozenset({"keep", "revise", "split", "merge", "remove", "redirect"})
AUDIT_REQUIRED_FIELDS = frozenset(
    {
        "path",
        "source_sha256",
        "audience",
        "user_need",
        "diataxis",
        "authority",
        "findings",
        "disposition",
        "validation",
    }
)
DOC_SOURCE_SUFFIXES = frozenset({".rst", ".md", ".json"})
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
PYTHON_DIRECTIVE_RE = re.compile(
    r"^(?P<indent>\s*)\.\.\s+(?:code-block|code)::\s+python3?\s*$"
)
MARKDOWN_FENCE_RE = re.compile(r"^\s*```(?:python|py)\s*$", re.IGNORECASE)
LITERAL_INCLUDE_RE = re.compile(r"^\s*\.\.\s+literalinclude::\s+(?P<target>\S+)\s*$")
EXTERNAL_URL_RE = re.compile(r"https?://\S+")

DEFAULT_FORBIDDEN_IMPORTS: dict[str, str] = {
    "BackendRegistry": "PolyStore uses an explicit backend mapping",
    "analyze_function": "use SignatureAnalyzer().analyze",
}
DEFAULT_FORBIDDEN_CALLS: dict[str, str] = {
    "Pipeline": "pipelines are list[FunctionStep] plus PipelineConfig",
    "run_pipeline": "compile explicitly and execute a CompiledExecutionBundle",
    "send_request": "ZMQRuntime has no generic send_request API",
}
ARRAYBRIDGE_DECORATOR_NAMES = ("cupy", "jax", "numpy", "pyclesperanto", "tensorflow", "torch")
FORBIDDEN_ARRAY_DECORATOR_KEYWORDS = ("clear_cuda_cache", "gpu_id")
DEFAULT_FORBIDDEN_CALL_KEYWORDS: dict[str, tuple[str, ...]] = {
    "FunctionStep": ("variable_components", "group_by", "input_source"),
    **dict.fromkeys(ARRAYBRIDGE_DECORATOR_NAMES, FORBIDDEN_ARRAY_DECORATOR_KEYWORDS),
}


class AuthoritySymbolError(ValueError):
    """Raised when a pinned symbol cannot be located inside its authority Python file."""


@dataclass(frozen=True, slots=True)
class AuthorityRecord(VerifiedArtifactRole):
    """Declared authority entry inside a Diataxis editorial audit JSON record."""

    symbols: tuple[str, ...] = ()

    @classmethod
    def allowed_field_names(cls) -> frozenset[str]:
        return frozenset(f.name for f in dataclasses.fields(cls))

    @classmethod
    def required_field_names(cls) -> frozenset[str]:
        return frozenset(
            f.name for f in dataclasses.fields(cls) if f.default is dataclasses.MISSING
        )


@dataclass(frozen=True, slots=True)
class DocsCodeBlock:
    """One Python snippet extracted from RST or Markdown prose."""

    path: Path
    line: int
    source: str


@dataclass(frozen=True, slots=True)
class DocsAuditConfig:
    """Repository documentation policy decoded from ``[tool.release-ops.docs]``."""

    doc_root: str = "docs/source"
    audit_root: str = "docs/audits"
    require_audit: bool = False
    require_quadrants: bool = False
    audit_markdown: bool = False
    source_path_prefixes: tuple[str, ...] = (
        "src",
        "docs",
        "external",
        "scripts",
        "tools",
        "tests",
        "benchmark",
        "packaging",
        "website",
    )
    module_roots: dict[str, Path] = field(default_factory=dict)
    forbidden_imports: dict[str, str] = field(default_factory=dict)
    forbidden_calls: dict[str, str] = field(default_factory=dict)
    forbidden_call_keywords: dict[str, tuple[str, ...]] = field(default_factory=dict)
    banned_prose_tokens: tuple[str, ...] = ()

    @classmethod
    def resolve(cls, repo_root: Path) -> DocsAuditConfig:
        resolved_root = repo_root.resolve()
        discovered_modules = _discover_module_roots(resolved_root)
        prefixes = [
            "src",
            "docs",
            "external",
            "scripts",
            "tools",
            "tests",
            "benchmark",
            "packaging",
            "website",
            *sorted(discovered_modules.keys()),
        ]
        cfg = load_release_ops_section(resolved_root, "docs")
        if cfg.is_empty():
            default_audit_exists = (resolved_root / "docs" / "audits").is_dir()
            return cls(
                require_audit=default_audit_exists,
                source_path_prefixes=tuple(dict.fromkeys(prefixes)),
                module_roots=discovered_modules,
                forbidden_imports=dict(DEFAULT_FORBIDDEN_IMPORTS),
                forbidden_calls=dict(DEFAULT_FORBIDDEN_CALLS),
                forbidden_call_keywords=dict(DEFAULT_FORBIDDEN_CALL_KEYWORDS),
            )

        for mod_name, rel_dir in cfg.optional_str_dict("module_roots").items():
            discovered_modules[mod_name] = resolved_root / rel_dir
            first_part = Path(rel_dir).parts[0] if Path(rel_dir).parts else ""
            if first_part:
                prefixes.append(first_part)

        prefixes.extend(cfg.optional_str_tuple("source_path_prefixes", non_empty_items=True))
        forbidden_imports = {
            **DEFAULT_FORBIDDEN_IMPORTS,
            **cfg.optional_str_dict("forbidden_imported_symbols"),
        }
        forbidden_calls = {
            **DEFAULT_FORBIDDEN_CALLS,
            **cfg.optional_str_dict("forbidden_call_names"),
        }
        forbidden_kw = {
            **DEFAULT_FORBIDDEN_CALL_KEYWORDS,
            **cfg.optional_str_tuple_dict("forbidden_call_keywords"),
        }
        audit_rel = cfg.optional_str("audit_root", default="docs/audits") or "docs/audits"
        default_req = (resolved_root / audit_rel).is_dir()
        return cls(
            doc_root=cfg.optional_str("doc_root", default="docs/source") or "docs/source",
            audit_root=audit_rel,
            require_audit=cfg.optional_bool("require_audit", default=default_req),
            require_quadrants=cfg.optional_bool("require_quadrants", default=False),
            audit_markdown=cfg.optional_bool("audit_markdown", default=False),
            source_path_prefixes=tuple(dict.fromkeys(prefixes)),
            module_roots=discovered_modules,
            forbidden_imports=forbidden_imports,
            forbidden_calls=forbidden_calls,
            forbidden_call_keywords=forbidden_kw,
            banned_prose_tokens=cfg.optional_str_tuple("banned_prose_tokens", non_empty_items=True),
        )


@dataclass(frozen=True, slots=True)
class DocsValidationReport:
    """Summary returned by ``validate_repository_docs``."""

    findings: tuple[SourceFinding, ...]
    file_count: int
    block_count: int
    audited_count: int


def _register_project_module_root(project_root: Path, roots: dict[str, Path]) -> None:
    try:
        identity = discover_project_identity(project_root)
    except VersionAuthorityError:
        return
    for candidate in (
        project_root / "src" / identity.import_package_name,
        project_root / identity.import_package_name,
    ):
        if candidate.is_dir():
            roots[identity.import_package_name] = candidate
            return


def _discover_module_roots(repo_root: Path) -> dict[str, Path]:
    roots: dict[str, Path] = {}
    _register_project_module_root(repo_root, roots)
    for sub_proj in discover_local_projects(repo_root):
        _register_project_module_root(sub_proj.path.parent, roots)
    return roots


class _DefinitionsNamed(ast.NodeVisitor):
    """Collect statement line spans and nested class bodies defining ``name``."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.spans: list[tuple[int, int]] = []
        self.class_bodies: list[list[ast.stmt]] = []

    def generic_visit(self, node: ast.AST) -> None:
        del node

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if node.name == self.name:
            first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            self.spans.append((first, node.end_lineno or node.lineno))
            self.class_bodies.append(node.body)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if node.name == self.name:
            first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            self.spans.append((first, node.end_lineno or node.lineno))

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        if node.name == self.name:
            first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            self.spans.append((first, node.end_lineno or node.lineno))

    def visit_Assign(self, node: ast.Assign) -> None:
        if any(ast.unparse(target) == self.name for target in node.targets):
            self.spans.append((node.lineno, node.end_lineno or node.lineno))

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if ast.unparse(node.target) == self.name:
            self.spans.append((node.lineno, node.end_lineno or node.lineno))


def authority_digest_of(authority_path: Path, symbols: Sequence[str] = ()) -> str:
    """Compute SHA-256 digest of a whole authority file or specific dotted Python symbols."""
    content = authority_path.read_bytes()
    if not symbols:
        return hashlib.sha256(content).hexdigest()
    text = content.decode("utf-8")
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        raise AuthoritySymbolError(f"cannot parse authority: {exc.msg}") from exc
    lines = text.splitlines(keepends=True)
    digest = hashlib.sha256()
    for symbol in sorted(symbols):
        bodies = [tree.body]
        spans: list[tuple[int, int]] = []
        for part in symbol.split("."):
            finder = _DefinitionsNamed(part)
            for body in bodies:
                for stmt in body:
                    finder.visit(stmt)
            spans, bodies = finder.spans, finder.class_bodies
        if not spans:
            raise AuthoritySymbolError(f"symbol is not defined: {symbol}")
        digest.update(symbol.encode("utf-8") + b"\x00")
        for first_line, end_line in spans:
            segment = "".join(lines[first_line - 1 : end_line])
            digest.update(textwrap.dedent(segment).encode("utf-8") + b"\x00")
    return digest.hexdigest()


def documentation_files(doc_root: Path) -> tuple[Path, ...]:
    if doc_root.is_file():
        return (doc_root,) if doc_root.suffix.lower() in DOC_SOURCE_SUFFIXES else ()
    return tuple(
        sorted(
            path
            for path in doc_root.rglob("*")
            if path.is_file()
            and path.suffix.lower() in DOC_SOURCE_SUFFIXES
            and not {"archive", "plans"}.intersection(path.relative_to(doc_root).parts)
        )
    )


def active_audited_doc_files(doc_root: Path, *, include_markdown: bool) -> tuple[Path, ...]:
    allowed_suffixes = {".rst", ".md"} if include_markdown else {".rst"}
    return tuple(
        path for path in documentation_files(doc_root) if path.suffix.lower() in allowed_suffixes
    )


def append_project_readme(
    repo_root: Path,
    targets: list[Path],
    findings: list[SourceFinding],
) -> None:
    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        findings.append(SourceFinding(pyproject_path, 1, "project metadata does not exist"))
        return
    try:
        root_map = BoundaryMap.from_toml(pyproject_path)
    except BoundaryDecodeError as exc:
        findings.append(SourceFinding(pyproject_path, 1, f"project metadata does not parse: {exc}"))
        return
    if not root_map.has("project"):
        findings.append(
            SourceFinding(pyproject_path, 1, "project metadata must declare a project table")
        )
        return
    project_map = root_map.submap_or_empty("project")
    readme = project_map.optional_str("readme").strip()
    if not readme:
        findings.append(
            SourceFinding(
                pyproject_path,
                1,
                "project.readme must declare a non-empty repository-relative path",
            )
        )
        return
    readme_path = Path(readme)
    if readme_path.is_absolute() or ".." in readme_path.parts:
        findings.append(
            SourceFinding(
                pyproject_path,
                1,
                f"project.readme must remain inside the repository: {readme}",
            )
        )
        return
    targets.append(repo_root / readme_path)


def _rst_python_blocks(path: Path, text: str) -> list[DocsCodeBlock]:
    lines = text.splitlines()
    blocks: list[DocsCodeBlock] = []
    index = 0
    while index < len(lines):
        matches = tuple(PYTHON_DIRECTIVE_RE.finditer(lines[index]))
        if not matches:
            index += 1
            continue
        directive_indent = len(matches[0].group("indent"))
        cursor = index + 1
        while cursor < len(lines) and (
            not lines[cursor].strip() or lines[cursor].lstrip().startswith(":")
        ):
            cursor += 1
        code_start = cursor
        code_lines: list[str] = []
        while cursor < len(lines):
            line = lines[cursor]
            if not line.strip():
                code_lines.append(line)
                cursor += 1
                continue
            indentation = len(line) - len(line.lstrip())
            if indentation <= directive_indent:
                break
            code_lines.append(line)
            cursor += 1
        source = textwrap.dedent("\n".join(code_lines)).strip("\n")
        if source:
            blocks.append(DocsCodeBlock(path=path, line=code_start + 1, source=source))
        index = max(cursor, index + 1)
    return blocks


def _markdown_python_blocks(path: Path, text: str) -> list[DocsCodeBlock]:
    lines = text.splitlines()
    blocks: list[DocsCodeBlock] = []
    index = 0
    while index < len(lines):
        if not MARKDOWN_FENCE_RE.match(lines[index]):
            index += 1
            continue
        start = index + 1
        index += 1
        code_lines: list[str] = []
        while index < len(lines) and not lines[index].lstrip().startswith("```"):
            code_lines.append(lines[index])
            index += 1
        source = textwrap.dedent("\n".join(code_lines)).strip("\n")
        if source:
            blocks.append(DocsCodeBlock(path=path, line=start + 1, source=source))
        index += 1
    return blocks


def extract_python_blocks(path: Path, text: str) -> list[DocsCodeBlock]:
    suffix = path.suffix.lower()
    if suffix == ".rst":
        return _rst_python_blocks(path, text)
    if suffix == ".md":
        return _markdown_python_blocks(path, text)
    return []


def _module_exists(module_name: str, module_roots: dict[str, Path]) -> bool:
    parts = module_name.split(".")
    if parts[0] not in module_roots:
        return True
    root = module_roots[parts[0]]
    if len(parts) == 1:
        return root.is_dir()
    candidate = root.joinpath(*parts[1:])
    return candidate.with_suffix(".py").is_file() or (
        candidate.is_dir() and (candidate / "__init__.py").is_file()
    )


def _leaf_call_name(expr: ast.expr) -> str:
    raw = ast.unparse(expr)
    if "(" in raw or "[" in raw:
        return ""
    return raw.rsplit(".", 1)[-1]


def _is_step_plan_expr(expr: ast.expr) -> bool:
    return _leaf_call_name(expr) == "step_plan"


class _DocCodeAstVisitor(ast.NodeVisitor):
    """AST validator for Python code blocks embedded in documentation."""

    def __init__(self, block: DocsCodeBlock, config: DocsAuditConfig) -> None:
        self._block = block
        self._config = config
        self.imported_modules: set[str] = set()
        self.findings: list[SourceFinding] = []

    def _line(self, lineno: int) -> int:
        return self._block.line + lineno - 1

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.imported_modules.add(alias.name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level == 0 and node.module:
            self.imported_modules.add(node.module)
        for alias in node.names:
            reason = self._config.forbidden_imports.get(alias.name, "")
            if reason:
                self.findings.append(
                    SourceFinding(
                        self._block.path,
                        self._line(node.lineno),
                        f"obsolete import {alias.name}: {reason}",
                    )
                )

    def visit_Call(self, node: ast.Call) -> None:
        line = self._line(node.lineno)
        full_func = ast.unparse(node.func)
        name = _leaf_call_name(node.func)
        reason = self._config.forbidden_calls.get(name, "")
        if reason:
            self.findings.append(
                SourceFinding(self._block.path, line, f"obsolete call {name}: {reason}")
            )
        if full_func in ("ObjectStateRegistry.undo", "ObjectStateRegistry.redo"):
            action = full_func.rsplit(".", 1)[-1]
            replacement = "time_travel_back" if action == "undo" else "time_travel_forward"
            self.findings.append(
                SourceFinding(
                    self._block.path,
                    line,
                    f"obsolete ObjectStateRegistry.{action}: use {replacement}",
                )
            )
        banned_kws = self._config.forbidden_call_keywords.get(name, ())
        if banned_kws:
            invalid = sorted(
                kw.arg for kw in node.keywords if kw.arg and kw.arg in banned_kws
            )
            if invalid:
                self.findings.append(
                    SourceFinding(
                        self._block.path,
                        line,
                        f"{name} does not accept obsolete keyword(s): {', '.join(invalid)}",
                    )
                )
        if full_func.endswith(".get") and name == "get":
            owner_text = full_func[:-4]
            if owner_text == "step_plan" or owner_text.endswith(".step_plan"):
                self.findings.append(
                    SourceFinding(
                        self._block.path,
                        line,
                        "string-keyed step_plan.get is obsolete",
                    )
                )
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if _is_step_plan_expr(node.value):
            self.findings.append(
                SourceFinding(
                    self._block.path,
                    self._line(node.lineno),
                    "string-keyed step_plan access is obsolete",
                )
            )
        self.generic_visit(node)


def _validate_code_block(block: DocsCodeBlock, config: DocsAuditConfig) -> list[SourceFinding]:
    try:
        tree = ast.parse(block.source)
    except SyntaxError as exc:
        line = block.line + (exc.lineno or 1) - 1
        return [SourceFinding(block.path, line, f"Python example does not parse: {exc.msg}")]
    visitor = _DocCodeAstVisitor(block, config)
    visitor.visit(tree)
    missing_mods = [
        SourceFinding(
            block.path,
            block.line,
            f"first-party import module does not exist: {mod_name}",
        )
        for mod_name in sorted(visitor.imported_modules)
        if not _module_exists(mod_name, config.module_roots)
    ]
    return [*missing_mods, *visitor.findings]


def _validate_literal_includes(path: Path, text: str) -> list[SourceFinding]:
    findings: list[SourceFinding] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for match in LITERAL_INCLUDE_RE.finditer(line):
            target = (path.parent / match.group("target")).resolve()
            if not target.is_file():
                findings.append(
                    SourceFinding(path, line_no, f"literalinclude target does not exist: {target}")
                )
    return findings


def _build_source_path_regex(prefixes: tuple[str, ...]) -> re.Pattern[str]:
    escaped = "|".join(re.escape(p) for p in prefixes if p)
    return re.compile(
        rf"(?<![A-Za-z0-9_.\-/])(?P<target>(?:{escaped})/[A-Za-z0-9_.\-/]+"
        r"\.(?:jsonl|json|md|py|rst|toml|yaml|yml))(?![A-Za-z0-9_])"
    )


def _validate_repository_source_paths(
    path: Path,
    text: str,
    *,
    repo_root: Path,
    path_regex: re.Pattern[str],
) -> list[SourceFinding]:
    findings: list[SourceFinding] = []
    resolved_root = repo_root.resolve()
    resolved_path = path.resolve()
    rel_parts = (
        resolved_path.relative_to(resolved_root).parts
        if resolved_path.is_relative_to(resolved_root)
        else ()
    )
    candidate_roots = [resolved_root]
    if len(rel_parts) >= 2 and rel_parts[0] == "external":
        candidate_roots.append(resolved_root.joinpath(*rel_parts[:2]))
    for line_no, line in enumerate(text.splitlines(), start=1):
        url_spans = tuple((m.start(), m.end()) for m in EXTERNAL_URL_RE.finditer(line))
        for match in path_regex.finditer(line):
            if any(u_start <= match.start() < u_end for u_start, u_end in url_spans):
                continue
            rel_target = Path(match.group("target"))
            if not any((base / rel_target).is_file() for base in candidate_roots):
                findings.append(
                    SourceFinding(
                        path,
                        line_no,
                        f"repository source path does not exist: {match.group('target')}",
                    )
                )
    return findings


def _validate_banned_prose_tokens(
    path: Path,
    text: str,
    banned_tokens: tuple[str, ...],
) -> list[SourceFinding]:
    if not banned_tokens or path.suffix.lower() == ".json":
        return []
    findings: list[SourceFinding] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        lowered = line.lower()
        for token in banned_tokens:
            if token.lower() in lowered:
                findings.append(
                    SourceFinding(path, line_no, f"prose contains banned token {token!r}")
                )
    return findings


def _is_canonical_relative_path(raw_rel: str) -> bool:
    rel_path = Path(raw_rel)
    if rel_path.is_absolute():
        return False
    if ".." in rel_path.parts:
        return False
    return rel_path.as_posix() == raw_rel


def _validate_single_authority(
    auth_map: BoundaryMap,
    *,
    audit_file: Path,
    source_path: str,
    user_need: str,
    doc_root_prefix: str,
    repo_root: Path,
) -> tuple[list[SourceFinding], bool]:
    findings: list[SourceFinding] = []
    present_keys = set(auth_map.keys())
    extra = sorted(present_keys - AuthorityRecord.allowed_field_names())
    missing = sorted(AuthorityRecord.required_field_names() - present_keys)
    if missing or extra:
        findings.append(
            SourceFinding(
                audit_file,
                1,
                f"{source_path}: authority requires path, sha256, and role (optional symbols)",
            )
        )
        return findings, False
    try:
        record = AuthorityRecord(
            path=auth_map.require_str("path"),
            sha256=auth_map.require_str("sha256"),
            role=auth_map.require_str("role"),
            symbols=(
                auth_map.require_str_tuple("symbols", non_empty=True)
                if auth_map.has("symbols")
                else ()
            ),
        )
    except BoundaryDecodeError as exc:
        return [SourceFinding(audit_file, 1, f"{source_path}: {exc}")], False

    if not record.path.strip():
        return [SourceFinding(audit_file, 1, f"{source_path}: authority path is empty")], False
    if not _is_canonical_relative_path(record.path):
        return [
            SourceFinding(
                audit_file,
                1,
                f"{source_path}: authority path must be normalized and repository-relative: {record.path}",
            )
        ], False

    if not record.role.strip():
        findings.append(SourceFinding(audit_file, 1, f"{source_path}: authority role is empty"))
    elif user_need and user_need in record.role:
        findings.append(
            SourceFinding(
                audit_file,
                1,
                f"{source_path}: authority role repeats user_need instead of file-specific evidence",
            )
        )

    resolved_root = repo_root.resolve()
    auth_full = (resolved_root / record.path).resolve()
    if not auth_full.is_relative_to(resolved_root):
        findings.append(
            SourceFinding(audit_file, 1, f"{source_path}: authority escapes repository: {record.path}")
        )
        return findings, False
    if not auth_full.is_file():
        findings.append(
            SourceFinding(audit_file, 1, f"{source_path}: authority file does not exist: {record.path}")
        )
        return findings, False
    if not SHA256_HEX_RE.fullmatch(record.sha256):
        findings.append(
            SourceFinding(audit_file, 1, f"{source_path}: authority sha256 is invalid: {record.path}")
        )
        return findings, False
    if record.symbols and auth_full.suffix != ".py":
        findings.append(
            SourceFinding(
                audit_file,
                1,
                f"{source_path}: authority symbols require a Python file: {record.path}",
            )
        )
        return findings, False

    try:
        actual_sha = authority_digest_of(auth_full, record.symbols)
        if actual_sha != record.sha256:
            findings.append(
                SourceFinding(
                    audit_file,
                    1,
                    f"{source_path}: authority changed after review: {record.path}",
                )
            )
    except AuthoritySymbolError as exc:
        findings.append(
            SourceFinding(
                audit_file,
                1,
                f"{source_path}: authority changed after review: {record.path}: {exc}",
            )
        )

    is_non_doc = not record.path.startswith(doc_root_prefix)
    return findings, is_non_doc


def validate_documentation_audit(
    doc_root: Path,
    audit_root: Path,
    repo_root: Path,
    *,
    include_markdown: bool = False,
    require_quadrants: bool = False,
) -> tuple[list[SourceFinding], int]:
    """Validate Diataxis editorial audit JSON records against active documentation."""
    resolved_root = repo_root.resolve()
    if not audit_root.is_dir():
        return [SourceFinding(audit_root, 1, "documentation audit directory does not exist")], 0
    audit_files = tuple(sorted(audit_root.glob("*.json")))
    if not audit_files:
        return [SourceFinding(audit_root, 1, "documentation audit has no JSON records")], 0

    findings: list[SourceFinding] = []
    entries: list[tuple[Path, BoundaryMap]] = []
    for audit_file in audit_files:
        try:
            records = decode_json_map_tuple(
                audit_file.read_text(encoding="utf-8"),
                context=audit_file.name,
            )
        except BoundaryDecodeError as exc:
            findings.append(SourceFinding(audit_file, 1, f"invalid audit JSON: {exc}"))
            continue
        entries.extend((audit_file, rec) for rec in records)

    audited_sources = list(active_audited_doc_files(doc_root, include_markdown=include_markdown))
    append_project_readme(resolved_root, audited_sources, findings)
    expected_paths = {
        path.resolve().relative_to(resolved_root).as_posix()
        for path in audited_sources
        if path.resolve().is_relative_to(resolved_root)
    }
    doc_root_prefix = (
        doc_root.resolve().relative_to(resolved_root).as_posix().rstrip("/") + "/"
        if doc_root.resolve().is_relative_to(resolved_root)
        else "docs/source/"
    )

    seen: dict[str, Path] = {}
    observed_quadrants: set[str] = set()
    for audit_file, entry in entries:
        keys = set(entry.keys())
        missing_fields = sorted(AUDIT_REQUIRED_FIELDS - keys)
        extra_fields = sorted(keys - AUDIT_REQUIRED_FIELDS)
        if missing_fields:
            findings.append(
                SourceFinding(
                    audit_file,
                    1,
                    "audit entry is missing fields: " + ", ".join(missing_fields),
                )
            )
        if extra_fields:
            findings.append(
                SourceFinding(
                    audit_file,
                    1,
                    "audit entry has unsupported fields: " + ", ".join(extra_fields),
                )
            )

        source_path = entry.optional_str("path").strip()
        if not source_path:
            findings.append(SourceFinding(audit_file, 1, "audit path must be a non-empty string"))
            continue
        if source_path in seen:
            findings.append(
                SourceFinding(
                    audit_file,
                    1,
                    f"duplicate audit path {source_path}; first declared in {seen[source_path]}",
                )
            )
        else:
            seen[source_path] = audit_file

        source_digest = entry.optional_str("source_sha256")
        source_file = resolved_root / source_path
        if not SHA256_HEX_RE.fullmatch(source_digest):
            findings.append(
                SourceFinding(
                    audit_file,
                    1,
                    f"{source_path}: source_sha256 must be a 64-char lowercase hex digest",
                )
            )
        elif source_path in expected_paths:
            if not source_file.is_file():
                findings.append(
                    SourceFinding(
                        audit_file,
                        1,
                        f"{source_path}: audited documentation source does not exist",
                    )
                )
            else:
                actual_digest = hashlib.sha256(source_file.read_bytes()).hexdigest()
                if source_digest != actual_digest:
                    findings.append(
                        SourceFinding(
                            audit_file,
                            1,
                            f"{source_path}: source changed after its editorial audit",
                        )
                    )

        try:
            _ = entry.require_str_tuple("audience", non_empty=True)
        except BoundaryDecodeError:
            findings.append(
                SourceFinding(
                    audit_file,
                    1,
                    f"{source_path}: audience must be a non-empty string list",
                )
            )

        user_need = entry.optional_str("user_need").strip()
        if not user_need:
            findings.append(
                SourceFinding(
                    audit_file,
                    1,
                    f"{source_path}: user_need must be a non-empty string",
                )
            )

        diataxis = entry.optional_str("diataxis")
        if diataxis not in DIATAXIS_QUADRANTS:
            findings.append(
                SourceFinding(audit_file, 1, f"{source_path}: invalid Diataxis type {diataxis!r}")
            )
        else:
            observed_quadrants.add(diataxis)

        try:
            authorities = entry.require_map_tuple("authority", non_empty=True)
        except BoundaryDecodeError:
            authorities = ()
            findings.append(
                SourceFinding(
                    audit_file,
                    1,
                    f"{source_path}: authority must be a non-empty list of objects",
                )
            )
        if authorities:
            has_non_doc = False
            for auth_map in authorities:
                auth_findings, is_non_doc = _validate_single_authority(
                    auth_map,
                    audit_file=audit_file,
                    source_path=source_path,
                    user_need=user_need,
                    doc_root_prefix=doc_root_prefix,
                    repo_root=resolved_root,
                )
                findings.extend(auth_findings)
                if is_non_doc:
                    has_non_doc = True
            if not has_non_doc:
                findings.append(
                    SourceFinding(
                        audit_file,
                        1,
                        f"{source_path}: another documentation page cannot be its only authority",
                    )
                )

        try:
            entry_findings = entry.optional_str_tuple("findings", non_empty_items=True)
        except BoundaryDecodeError:
            entry_findings = ()
            findings.append(
                SourceFinding(audit_file, 1, f"{source_path}: findings must be a string list")
            )

        disposition = entry.optional_str("disposition")
        if disposition not in AUDIT_DISPOSITIONS:
            findings.append(
                SourceFinding(audit_file, 1, f"{source_path}: invalid disposition {disposition!r}")
            )
        elif disposition != "keep" and not entry_findings:
            findings.append(
                SourceFinding(
                    audit_file,
                    1,
                    f"{source_path}: a changed disposition requires a recorded finding",
                )
            )

        try:
            _ = entry.require_str_tuple("validation", non_empty=True)
        except BoundaryDecodeError:
            findings.append(
                SourceFinding(
                    audit_file,
                    1,
                    f"{source_path}: validation must be a non-empty string list",
                )
            )

    audited_paths = set(seen)
    for missing_path in sorted(expected_paths - audited_paths):
        findings.append(
            SourceFinding(
                audit_root,
                1,
                f"active documentation source is not audited: {missing_path}",
            )
        )
    for extra_path in sorted(audited_paths - expected_paths):
        findings.append(
            SourceFinding(seen[extra_path], 1, f"audit path is not active: {extra_path}")
        )

    if require_quadrants:
        missing_quadrants = sorted(DIATAXIS_QUADRANTS - observed_quadrants)
        if missing_quadrants:
            findings.append(
                SourceFinding(
                    audit_root,
                    1,
                    "missing required Diataxis quadrant(s): " + ", ".join(missing_quadrants),
                )
            )

    return findings, len(entries)


def validate_repository_docs(
    repo_root: Path,
    target_rel_or_abs: str = "",
    *,
    require_audit_override: bool = False,
    require_quadrants_override: bool = False,
) -> DocsValidationReport:
    """Validate RST/Markdown examples, paths, and Diataxis audits for ``repo_root``."""
    resolved_root = repo_root.resolve()
    config = DocsAuditConfig.resolve(resolved_root)
    default_doc_root = (resolved_root / config.doc_root).resolve()
    doc_target = (
        (resolved_root / target_rel_or_abs).resolve()
        if target_rel_or_abs
        else default_doc_root
    )

    is_primary_doc_root = doc_target == default_doc_root
    files_list = list(documentation_files(doc_target))
    if is_primary_doc_root:
        ignored_readme_findings: list[SourceFinding] = []
        append_project_readme(resolved_root, files_list, ignored_readme_findings)

    path_regex = _build_source_path_regex(config.source_path_prefixes)
    findings: list[SourceFinding] = []
    files = tuple(files_list)
    block_count = 0
    for path in files:
        if not path.is_file():
            findings.append(SourceFinding(path, 1, "documentation source does not exist"))
            continue
        text = path.read_text(encoding="utf-8")
        if path.suffix.lower() == ".json":
            try:
                _ = decode_json_map_tuple(text, context=path.name)
            except BoundaryDecodeError:
                try:
                    _ = BoundaryMap.from_json(text, context=path.name)
                except BoundaryDecodeError as exc:
                    findings.append(SourceFinding(path, 1, f"JSON does not parse: {exc}"))
        findings.extend(_validate_literal_includes(path, text))
        findings.extend(
            _validate_repository_source_paths(
                path,
                text,
                repo_root=resolved_root,
                path_regex=path_regex,
            )
        )
        findings.extend(_validate_banned_prose_tokens(path, text, config.banned_prose_tokens))
        blocks = extract_python_blocks(path, text)
        block_count += len(blocks)
        for block in blocks:
            findings.extend(_validate_code_block(block, config))

    audited_count = 0
    if is_primary_doc_root and (config.require_audit or require_audit_override):
        audit_findings, audited_count = validate_documentation_audit(
            doc_target,
            (resolved_root / config.audit_root).resolve(),
            resolved_root,
            include_markdown=config.audit_markdown,
            require_quadrants=(config.require_quadrants or require_quadrants_override),
        )
        findings.extend(audit_findings)

    return DocsValidationReport(
        findings=tuple(findings),
        file_count=len(files),
        block_count=block_count,
        audited_count=audited_count,
    )
