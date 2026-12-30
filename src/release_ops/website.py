"""Zero-copy static website builder and gallery checksum verifier for OpenHCSDev."""

from __future__ import annotations

import hashlib
import html
import importlib.resources
import re
import shutil
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

from release_ops.audit import VerifiedArtifactRole
from release_ops.boundary import (
    BoundaryDecodeError,
    BoundaryMap,
    extract_declared_class_string_records,
    load_release_ops_section,
)
from release_ops.templates import website as website_templates
from release_ops.versioning import ProjectIdentity, discover_project_identity

ALLOWED_REMOTE_SCHEMES = frozenset({"data", "https", "mailto"})
SCENARIO_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
UNPROJECTED_TOKEN_RE = re.compile(r"\{\{\s*[A-Z0-9_]+\s*\}\}")
ECOSYSTEM_BAR_TOKEN = "{{ OPENHCSDEV_ECOSYSTEM_BAR }}"
MCP_CLIENT_MARKS_TOKEN = "{{ MCP_CLIENT_MARKS }}"

DEFAULT_HTML_FILES = ("index.html", "support.html", "privacy.html", "terms.html")
DEFAULT_CSS_FILES = ("styles.css", "globals.css")

OPENHCSDEV_ECOSYSTEM_PROJECTS: tuple[tuple[str, str, str], ...] = (
    ("OpenHCS", "https://openhcsdev.github.io/openhcs/", "Bioimage HCS"),
    ("ArrayPipe", "https://openhcsdev.github.io/arraypipe/", "Array Compiler"),
    ("Personal Model", "https://openhcsdev.github.io/personal-model/", "Calibrated ML"),
    ("DQDock", "https://openhcsdev.github.io/DQDock/", "Molecular Docking"),
    ("ObjectState", "https://openhcsdev.github.io/ObjectState/", "State & Provenance"),
    ("FormBridge", "https://openhcsdev.github.io/formbridge/", "Reactive UI Bridge"),
    ("PyQT-Reactive", "https://openhcsdev.github.io/PyQT-reactive/", "Qt Studio"),
    ("ZMQRuntime", "https://openhcsdev.github.io/ZMQRuntime/", "Process & Stream"),
    ("PolyStore", "https://openhcsdev.github.io/PolyStore/", "Unified I/O"),
    ("ArrayBridge", "https://openhcsdev.github.io/ArrayBridge/", "Zero-Copy Arrays"),
    ("PyCodify", "https://openhcsdev.github.io/pycodify/", "Python Codegen"),
)


class WebsiteBuildError(ValueError):
    """Raised when website assets, gallery projections, tokens, or links fail validation."""


@dataclass(frozen=True, slots=True)
class ProjectedGalleryDerivative(VerifiedArtifactRole):
    """One declared gallery media derivative and its verified SHA-256 digest."""

    media_type: str = ""


@dataclass(frozen=True, slots=True)
class ProjectedGalleryCard:
    """Website card markup and bound media derivatives for one scenario."""

    scenario_id: str
    rendered_html: str
    derivatives: tuple[ProjectedGalleryDerivative, ...]


@dataclass(frozen=True, slots=True)
class ProjectedGalleryCapture:
    """Published media derivatives captured for one scenario."""

    scenario_id: str
    derivatives: tuple[ProjectedGalleryDerivative, ...]


@dataclass(frozen=True, slots=True)
class WebsiteGalleryProjection:
    """Verified gallery catalog projection read without importing heavy runtime dependencies."""

    cards: tuple[ProjectedGalleryCard, ...]
    captures: tuple[ProjectedGalleryCapture, ...]
    provenance_html: str
    source_capture_evidence_path: str

    @property
    def published_paths(self) -> tuple[str, ...]:
        return tuple(
            deriv.path for capture in self.captures for deriv in capture.derivatives
        )

    @property
    def rendered_cards(self) -> str:
        return "\n\n".join(card.rendered_html for card in self.cards)


@dataclass(frozen=True, slots=True)
class WebsiteMcpClient:
    """Static projection of one declared MCP client target."""

    target_id: str
    display_name: str

    def __post_init__(self) -> None:
        if not SCENARIO_ID_RE.fullmatch(self.target_id):
            raise WebsiteBuildError(f"Invalid MCP client target_id: {self.target_id!r}")
        cleaned = self.display_name.strip()
        if not cleaned:
            raise WebsiteBuildError("Empty MCP client display_name.")
        object.__setattr__(self, "display_name", cleaned)

    @property
    def logo_path(self) -> str:
        return f"assets/logos/client-{self.target_id}.svg"


@dataclass(frozen=True, slots=True)
class SharedPageFragment:
    """HTML partial injected across all public pages with ``aria-current`` marking."""

    token: str
    relative_path: str

    def render(
        self,
        source_dir: Path,
        page_name: str,
        virtual_fallbacks: Mapping[str, str],
    ) -> str:
        disk_path = source_dir / self.relative_path
        if disk_path.is_file():
            fragment = disk_path.read_text(encoding="utf-8")
        elif self.relative_path in virtual_fallbacks:
            fragment = virtual_fallbacks[self.relative_path]
        else:
            raise WebsiteBuildError(f"Missing website partial: {disk_path}")
        own_link = f'href="{page_name}"'
        return fragment.replace(own_link, f'{own_link} aria-current="page"').rstrip("\n")


@dataclass(frozen=True, slots=True)
class WebsiteConfig:
    """Declarative website build contract decoded from ``website/site.toml`` or ``pyproject.toml``."""

    source_dir: str = "website"
    token_prefix: str = "PROJECT"
    display_title: str = ""
    tagline: str = ""
    docs_url: str = ""
    github_repo: str = ""
    html_files: tuple[str, ...] = DEFAULT_HTML_FILES
    css_files: tuple[str, ...] = DEFAULT_CSS_FILES
    asset_sources: dict[str, str] = field(default_factory=dict)
    required_copy: tuple[str, ...] = ()
    mark_source: str = ""
    mcp_client_registration_source: str = ""
    gallery_record_path: str = ""

    @property
    def version_token(self) -> str:
        return f"{{{{ {self.token_prefix}_VERSION }}}}"

    @property
    def contact_email_token(self) -> str:
        return f"{{{{ {self.token_prefix}_CONTACT_EMAIL }}}}"

    @property
    def masthead_token(self) -> str:
        return f"{{{{ {self.token_prefix}_MASTHEAD }}}}"

    @property
    def colophon_token(self) -> str:
        return f"{{{{ {self.token_prefix}_COLOPHON }}}}"

    @property
    def mark_token(self) -> str:
        return f"{{{{ {self.token_prefix}_MARK }}}}"

    @property
    def gallery_cards_token(self) -> str:
        return f"{{{{ {self.token_prefix}_GALLERY_CARDS }}}}"

    @property
    def gallery_provenance_token(self) -> str:
        return f"{{{{ {self.token_prefix}_GALLERY_PROVENANCE }}}}"

    @property
    def shared_fragments(self) -> tuple[SharedPageFragment, ...]:
        return (
            SharedPageFragment(self.masthead_token, "partials/masthead.html"),
            SharedPageFragment(self.colophon_token, "partials/colophon.html"),
        )

    @classmethod
    def resolve(cls, repo_root: Path) -> WebsiteConfig:
        resolved_root = repo_root.resolve()
        site_toml = resolved_root / "website" / "site.toml"
        cfg = (
            BoundaryMap.from_toml(site_toml)
            if site_toml.is_file()
            else load_release_ops_section(resolved_root, "website")
        )
        if cfg.is_empty():
            source_dir = resolved_root / "website"
            discovered_html = (
                tuple(sorted(p.name for p in source_dir.glob("*.html")))
                if source_dir.is_dir()
                else ()
            )
            return cls(html_files=discovered_html or DEFAULT_HTML_FILES)

        source_rel = cfg.optional_str("source_dir", default="website") or "website"
        source_dir = resolved_root / source_rel
        configured_html = cfg.optional_str_tuple("html_files", non_empty_items=True)
        if not configured_html and source_dir.is_dir():
            configured_html = tuple(sorted(p.name for p in source_dir.glob("*.html")))
        configured_css = cfg.optional_str_tuple("css_files", non_empty_items=True)
        return cls(
            source_dir=source_rel,
            token_prefix=(
                cfg.optional_str("token_prefix", default="PROJECT").strip().upper()
                or "PROJECT"
            ),
            display_title=cfg.optional_str("display_title").strip(),
            tagline=cfg.optional_str("tagline").strip(),
            docs_url=cfg.optional_str("docs_url").strip(),
            github_repo=cfg.optional_str("github_repo").strip(),
            html_files=configured_html or DEFAULT_HTML_FILES,
            css_files=configured_css or DEFAULT_CSS_FILES,
            asset_sources=cfg.optional_str_dict("asset_sources"),
            required_copy=cfg.optional_str_tuple("required_copy", non_empty_items=True),
            mark_source=cfg.optional_str("mark_source").strip(),
            mcp_client_registration_source=cfg.optional_str(
                "mcp_client_registration_source"
            ).strip(),
            gallery_record_path=cfg.optional_str("gallery_record_path").strip(),
        )


def _read_website_template(filename: str) -> str:
    resource = importlib.resources.files(website_templates).joinpath(filename)
    return resource.read_text(encoding="utf-8")


def _render_website_template(filename: str, replacements: Mapping[str, str]) -> str:
    rendered = _read_website_template(filename)
    for key, value in replacements.items():
        rendered = rendered.replace(key, value)
    return rendered


def _virtual_template_bundle(
    repo_root: Path,
    identity: ProjectIdentity,
    config: WebsiteConfig,
) -> dict[str, str]:
    """Synthesize zero-copy standard CSS, partials, and HTML pages from packaged templates."""
    pyproject_map = BoundaryMap.from_toml(repo_root / "pyproject.toml")
    project_map = pyproject_map.submap_or_empty("project")
    urls_map = project_map.submap_or_empty("urls")
    description = (
        config.tagline
        or project_map.optional_str("description").strip()
        or f"{identity.package_name} in the OpenHCSDev software stack."
    )
    title = config.display_title or identity.package_name
    gh_url = (
        f"https://github.com/{config.github_repo}"
        if config.github_repo
        else (
            urls_map.optional_str("Repository").strip()
            or urls_map.optional_str("Homepage").strip()
            or f"https://github.com/OpenHCSDev/{identity.package_name}"
        )
    )
    pypi_url = f"https://pypi.org/project/{identity.package_name}/"
    effective_docs_url = (
        config.docs_url
        or urls_map.optional_str("Documentation").strip()
        or f"https://{identity.package_name.lower().replace('_', '-')}.readthedocs.io/en/latest/"
    )
    base_tokens = {
        "__TITLE__": html.escape(title),
        "__DESCRIPTION__": html.escape(description),
        "__PKG_NAME__": html.escape(identity.package_name),
        "__IMPORT_NAME__": html.escape(identity.import_package_name),
        "__GH_URL__": html.escape(gh_url, quote=True),
        "__PYPI_URL__": html.escape(pypi_url, quote=True),
        "__DOCS_URL__": html.escape(effective_docs_url, quote=True),
        "{{ PROJECT_VERSION }}": config.version_token,
        "{{ PROJECT_CONTACT_EMAIL }}": config.contact_email_token,
        "{{ PROJECT_MASTHEAD }}": config.masthead_token,
        "{{ PROJECT_COLOPHON }}": config.colophon_token,
    }
    bundle: dict[str, str] = {
        "globals.css": _read_website_template("globals.css"),
        "styles.css": _read_website_template("styles.css"),
        "partials/masthead.html": _render_website_template("masthead.html.tmpl", base_tokens),
        "partials/colophon.html": _render_website_template("colophon.html.tmpl", base_tokens),
    }
    page_specs = (
        ("index.html", f"{title} | OpenHCSDev", "index_body.html.tmpl"),
        ("support.html", f"Support | {title}", "support_body.html.tmpl"),
        ("privacy.html", f"Privacy | {title}", "privacy_body.html.tmpl"),
        ("terms.html", f"Terms | {title}", "terms_body.html.tmpl"),
    )
    for out_name, page_title, body_tmpl in page_specs:
        body_html = _render_website_template(body_tmpl, base_tokens).rstrip("\n")
        shell_tokens = {
            **base_tokens,
            "__PAGE_TITLE__": html.escape(page_title),
            "__BODY_HTML__": body_html,
        }
        bundle.update({out_name: _render_website_template("page_shell.html.tmpl", shell_tokens)})
    return bundle


def _require_unique(values: Iterable[str], label: str) -> None:
    items = tuple(values)
    if len(set(items)) != len(items):
        raise WebsiteBuildError(f"Gallery projection contains duplicate {label}.")


def _decode_derivative(item: BoundaryMap, *, scenario_id: str) -> ProjectedGalleryDerivative:
    try:
        role = item.require_str("role", non_empty=True)
        media_type = item.require_str("media_type", non_empty=True)
        path = item.require_str("path", non_empty=True)
        sha256 = item.require_str("sha256", non_empty=True)
    except BoundaryDecodeError as exc:
        raise WebsiteBuildError(f"Gallery scenario {scenario_id!r}: {exc}") from exc
    pure_path = PurePosixPath(path)
    if pure_path.name != path or path.startswith("."):
        raise WebsiteBuildError(
            f"Gallery scenario {scenario_id!r} has unsafe derivative path {path!r}."
        )
    if not path.startswith((f"{scenario_id}.", f"{scenario_id}-")):
        raise WebsiteBuildError(
            f"Gallery derivative {path!r} does not start with scenario id {scenario_id!r}."
        )
    if not SHA256_RE.fullmatch(sha256):
        raise WebsiteBuildError(f"Gallery derivative {path!r} has invalid sha256.")
    return ProjectedGalleryDerivative(
        path=path,
        sha256=sha256,
        role=role,
        media_type=media_type,
    )


def read_website_gallery_projection(record_path: Path) -> WebsiteGalleryProjection:
    """Load and SHA-256-verify a checked-in ``release-media-record.json`` projection."""
    try:
        doc = BoundaryMap.from_json(
            record_path.read_text(encoding="utf-8"),
            context=str(record_path),
        )
        capture_maps = doc.require_map_tuple("captures", non_empty=True)
        card_maps = doc.require_map_tuple("website_cards", non_empty=True)
        provenance_html = doc.require_str("website_provenance_html").rstrip("\n")
        if not provenance_html.strip():
            raise BoundaryDecodeError("website_provenance_html must be non-empty.")
        evidence_path = doc.require_str("source_capture_evidence_path", non_empty=True)
    except (OSError, BoundaryDecodeError) as exc:
        raise WebsiteBuildError(f"Invalid gallery projection {record_path}: {exc}") from exc

    captures: list[ProjectedGalleryCapture] = []
    for cap_map in capture_maps:
        try:
            scenario_id = cap_map.require_str("id", non_empty=True)
            pub_maps = cap_map.require_map_tuple("published", non_empty=True)
        except BoundaryDecodeError as exc:
            raise WebsiteBuildError(f"Invalid gallery capture: {exc}") from exc
        if not SCENARIO_ID_RE.fullmatch(scenario_id):
            raise WebsiteBuildError(f"Invalid gallery scenario id {scenario_id!r}.")
        derivs = tuple(_decode_derivative(m, scenario_id=scenario_id) for m in pub_maps)
        captures.append(ProjectedGalleryCapture(scenario_id=scenario_id, derivatives=derivs))

    _require_unique((c.scenario_id for c in captures), "capture scenario ids")
    by_id = {c.scenario_id: c for c in captures}

    cards: list[ProjectedGalleryCard] = []
    for card_map in card_maps:
        try:
            scenario_id = card_map.require_str("id", non_empty=True)
            rendered_html = card_map.require_str("rendered_html").rstrip("\n")
            if not rendered_html.strip():
                raise BoundaryDecodeError("rendered_html must be non-empty.")
        except BoundaryDecodeError as exc:
            raise WebsiteBuildError(f"Invalid gallery card: {exc}") from exc
        if scenario_id not in by_id:
            raise WebsiteBuildError(
                f"Website card {scenario_id!r} has no matching gallery capture."
            )
        cards.append(
            ProjectedGalleryCard(
                scenario_id=scenario_id,
                rendered_html=rendered_html,
                derivatives=by_id[scenario_id].derivatives,
            )
        )

    _require_unique((c.scenario_id for c in cards), "card scenario ids")
    _require_unique(
        (d.path for c in captures for d in c.derivatives),
        "published derivative paths",
    )
    projection = WebsiteGalleryProjection(
        cards=tuple(cards),
        captures=tuple(captures),
        provenance_html=provenance_html,
        source_capture_evidence_path=evidence_path,
    )
    _verify_gallery_files(record_path, projection)
    return projection


def _verify_gallery_files(record_path: Path, projection: WebsiteGalleryProjection) -> None:
    asset_root = record_path.parent
    expected = frozenset(
        (
            *projection.published_paths,
            record_path.name,
            projection.source_capture_evidence_path,
        )
    )
    try:
        actual = frozenset(p.name for p in asset_root.iterdir() if p.is_file())
    except OSError as exc:
        raise WebsiteBuildError(f"Cannot inspect gallery assets at {asset_root}: {exc}") from exc
    if actual != expected:
        raise WebsiteBuildError(
            "Gallery assets drifted from checked-in projection: "
            f"missing={sorted(expected - actual)}, unexpected={sorted(actual - expected)}."
        )
    for capture in projection.captures:
        for deriv in capture.derivatives:
            artifact_path = asset_root / deriv.path
            with artifact_path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if digest != deriv.sha256:
                raise WebsiteBuildError(
                    f"Gallery derivative checksum drifted: {artifact_path}."
                )


def render_ecosystem_bar(active_project_name: str = "") -> str:
    """Render the shared OpenHCSDev cross-project navigation strip."""
    active_norm = active_project_name.strip().lower().replace("_", "-")
    links: list[str] = []
    for label, url, _role in OPENHCSDEV_ECOSYSTEM_PROJECTS:
        is_current = label.lower().replace(" ", "-") == active_norm
        current_attr = ' aria-current="true"' if is_current else ""
        links.append(
            f'<a href="{html.escape(url, quote=True)}"{current_attr}>{html.escape(label)}</a>'
        )
    joined = "\n      ".join(links)
    return (
        '<nav class="ecosystem-bar" aria-label="OpenHCSDev ecosystem">\n'
        '  <div class="ecosystem-inner">\n'
        '    <span class="ecosystem-label">OpenHCSDev</span>\n'
        f"    {joined}\n"
        "  </div>\n"
        "</nav>"
    )


def read_package_contact_email(repo_root: Path) -> str:
    pyproject_path = repo_root / "pyproject.toml"
    root_map = BoundaryMap.from_toml(pyproject_path)
    if root_map.has("project"):
        for author in root_map.submap_or_empty("project").optional_map_tuple("authors"):
            email = author.optional_str("email").strip()
            if email:
                return email
    raise WebsiteBuildError(f"No project author email declared in {pyproject_path}.")


def read_mcp_client_targets(source_path: Path) -> tuple[WebsiteMcpClient, ...]:
    records = extract_declared_class_string_records(
        source_path.read_text(encoding="utf-8"),
        source_path,
        identity_field="target_id",
        required_fields=("target_id", "display_name"),
    )
    clients: list[WebsiteMcpClient] = []
    seen: set[str] = set()
    for rec in records:
        client = WebsiteMcpClient(
            target_id=rec.require_str("target_id"),
            display_name=rec.require_str("display_name"),
        )
        if client.target_id in seen:
            raise WebsiteBuildError(f"Duplicate MCP client target_id: {client.target_id!r}")
        seen.add(client.target_id)
        clients.append(client)
    if not clients:
        raise WebsiteBuildError(f"No MCP client targets declared in {source_path}.")
    return tuple(clients)


class _HtmlReferenceCollector(HTMLParser):
    """Collect element IDs and ``href``/``src``/``poster`` attributes from HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids: set[str] = set()
        self.duplicate_ids: set[str] = set()
        self.references: list[tuple[str, str]] = []
        self._attr_handlers = {
            "id": self._record_id,
            "href": self._record_reference,
            "src": self._record_reference,
            "poster": self._record_reference,
        }

    def _record_id(self, _attr_name: str, val: str) -> None:
        if val in self.ids:
            self.duplicate_ids.add(val)
        self.ids.add(val)

    def _record_reference(self, attr_name: str, val: str) -> None:
        self.references.append((attr_name, val))

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        del tag
        for attr_name, raw_val in attrs:
            val = raw_val or ""
            if val and attr_name in self._attr_handlers:
                self._attr_handlers[attr_name](attr_name, val)


def _is_relative_asset_reference(ref: str) -> bool:
    if ref.startswith("//"):
        return False
    parsed = urlsplit(ref)
    if parsed.scheme != "" or parsed.path == "":
        return False
    return not parsed.path.startswith("/")


def _referenced_local_files(source_dir: Path, config: WebsiteConfig) -> tuple[str, ...]:
    if not source_dir.is_dir():
        return ()
    resolved_source = source_dir.resolve()
    referenced: set[str] = set()
    scan_files = (
        *config.html_files,
        *(frag.relative_path for frag in config.shared_fragments),
    )
    for rel_name in scan_files:
        doc_path = resolved_source / rel_name
        if not doc_path.is_file():
            continue
        collector = _HtmlReferenceCollector()
        collector.feed(doc_path.read_text(encoding="utf-8"))
        for _attr, ref in collector.references:
            if not _is_relative_asset_reference(ref):
                continue
            parsed = urlsplit(ref)
            candidate = (resolved_source / unquote(parsed.path)).resolve()
            if candidate.is_relative_to(resolved_source) and candidate.is_file():
                referenced.add(candidate.relative_to(resolved_source).as_posix())
    return tuple(sorted(referenced))


def _safe_output_dir(repo_root: Path, source_dir: Path, output_dir: Path) -> Path:
    resolved_root = repo_root.resolve()
    resolved_out = output_dir.resolve()
    protected = {
        resolved_root,
        source_dir.resolve(),
        (resolved_root / "docs").resolve(),
        Path("/").resolve(),
    }
    if resolved_out in protected:
        raise WebsiteBuildError(f"Refusing to overwrite protected directory: {resolved_out}")
    return resolved_out


def _replace_exact_once(document: str, token: str, replacement: str, *, context: str) -> str:
    count = document.count(token)
    if count != 1:
        raise WebsiteBuildError(f"{context} must contain exactly one {token!r}; found {count}.")
    return document.replace(token, replacement)


def validate_staged_website(site_dir: Path, config: WebsiteConfig) -> tuple[str, ...]:
    """Validate public pages, tokens, IDs, relative links, and anchors in ``site_dir``."""
    resolved_site = site_dir.resolve()
    index_path = resolved_site / "index.html"
    if not index_path.is_file():
        raise WebsiteBuildError(f"Staged website is missing index.html at {resolved_site}")
    index_html = index_path.read_text(encoding="utf-8")
    missing_copy = [phrase for phrase in config.required_copy if phrase not in index_html]
    if missing_copy:
        raise WebsiteBuildError(f"Landing page is missing required copy: {missing_copy}")

    errors: list[str] = []
    checked: list[str] = []
    collectors: dict[Path, _HtmlReferenceCollector] = {}
    for rel_name in config.html_files:
        doc_path = resolved_site / rel_name
        if not doc_path.is_file():
            errors.append(f"missing public page: {rel_name}")
            continue
        text = doc_path.read_text(encoding="utf-8")
        for leftover in UNPROJECTED_TOKEN_RE.findall(text):
            errors.append(f"unprojected website token in {rel_name}: {leftover}")
        collector = _HtmlReferenceCollector()
        collector.feed(text)
        collectors[doc_path.resolve()] = collector
        for dup_id in sorted(collector.duplicate_ids):
            errors.append(f"duplicate id in {rel_name}: {dup_id!r}")

    for doc_path, collector in collectors.items():
        rel_doc = doc_path.relative_to(resolved_site).as_posix()
        for attr_name, ref in collector.references:
            parsed = urlsplit(ref)
            if parsed.scheme:
                if parsed.scheme not in ALLOWED_REMOTE_SCHEMES:
                    errors.append(
                        f"unsupported URL scheme in {rel_doc} {attr_name}={ref!r}"
                    )
                continue
            if ref.startswith("//") or parsed.path.startswith("/"):
                errors.append(
                    f"root-relative URL is not GitHub-Pages-safe in {rel_doc}: {ref!r}"
                )
                continue
            resolved_target = (
                (doc_path.parent / Path(unquote(parsed.path))).resolve()
                if parsed.path
                else doc_path
            )
            if not resolved_target.is_relative_to(resolved_site):
                errors.append(f"local URL escapes staged site in {rel_doc}: {ref!r}")
                continue
            if not resolved_target.exists():
                errors.append(
                    f"missing local target in {rel_doc} for {attr_name}={ref!r}"
                )
                continue
            if parsed.path:
                checked.append(resolved_target.relative_to(resolved_site).as_posix())
            if parsed.fragment:
                if (
                    resolved_target not in collectors
                    or parsed.fragment not in collectors[resolved_target].ids
                ):
                    errors.append(f"missing local anchor in {rel_doc}: {ref!r}")

    if errors:
        raise WebsiteBuildError("Invalid website:\n- " + "\n- ".join(errors))
    return tuple(sorted(set(checked)))


def build_project_website(repo_root: Path, output_dir: Path) -> tuple[str, ...]:
    """Build, project, and validate a project's static website with zero-copy template fallback."""
    resolved_root = repo_root.resolve()
    config = WebsiteConfig.resolve(resolved_root)
    source_dir = resolved_root / config.source_dir
    identity = discover_project_identity(resolved_root)
    version_str = str(identity.version)
    contact_email = read_package_contact_email(resolved_root)
    virtual_bundle = _virtual_template_bundle(resolved_root, identity, config)

    projections: tuple[WebsiteGalleryProjection, ...] = ()
    gallery_files: tuple[str, ...] = ()
    if config.gallery_record_path != "":
        rec_path = source_dir / config.gallery_record_path
        loaded_projection = read_website_gallery_projection(rec_path)
        projections = (loaded_projection,)
        gallery_dir_rel = Path(config.gallery_record_path).parent.as_posix()
        gallery_files = tuple(
            f"{gallery_dir_rel}/{fname}"
            for fname in (
                *loaded_projection.published_paths,
                rec_path.name,
                loaded_projection.source_capture_evidence_path,
            )
        )

    mcp_clients: tuple[WebsiteMcpClient, ...] = ()
    if config.mcp_client_registration_source != "":
        mcp_clients = read_mcp_client_targets(
            resolved_root / config.mcp_client_registration_source
        )

    safe_out = _safe_output_dir(resolved_root, source_dir, output_dir)
    if safe_out.exists():
        if not safe_out.is_dir():
            raise WebsiteBuildError(f"Website output exists and is not a directory: {safe_out}")
        shutil.rmtree(safe_out)
    safe_out.mkdir(parents=True)

    copy_manifest = tuple(
        dict.fromkeys(
            (
                *config.html_files,
                *config.css_files,
                *_referenced_local_files(source_dir, config),
                *gallery_files,
                *(client.logo_path for client in mcp_clients),
            )
        )
    )
    for rel_name in copy_manifest:
        src = source_dir / rel_name
        dst = safe_out / rel_name
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_file():
            shutil.copy2(src, dst)
        elif rel_name in virtual_bundle:
            dst.write_text(virtual_bundle[rel_name], encoding="utf-8")
        else:
            raise WebsiteBuildError(f"Missing website source file: {src}")

    for out_rel, auth_rel in config.asset_sources.items():
        src = resolved_root / auth_rel
        dst = safe_out / out_rel
        if not src.is_file():
            raise WebsiteBuildError(f"Missing website asset authority: {src}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    ecosystem_markup = render_ecosystem_bar(identity.package_name)
    for rel_name in config.html_files:
        page_path = safe_out / rel_name
        doc = page_path.read_text(encoding="utf-8")
        for frag in config.shared_fragments:
            has_partial = (source_dir / frag.relative_path).is_file() or (
                frag.relative_path in virtual_bundle and frag.token in doc
            )
            if has_partial or frag.token in doc:
                doc = _replace_exact_once(
                    doc,
                    frag.token,
                    frag.render(source_dir, page_path.name, virtual_bundle),
                    context=f"Public page {page_path.name}",
                )
        if ECOSYSTEM_BAR_TOKEN in doc:
            doc = doc.replace(ECOSYSTEM_BAR_TOKEN, ecosystem_markup)
        if config.version_token not in doc:
            raise WebsiteBuildError(
                f"Public page {page_path.name} contains no {config.version_token!r} token."
            )
        doc = doc.replace(config.version_token, version_str)
        if config.contact_email_token not in doc:
            raise WebsiteBuildError(
                f"Public page {page_path.name} contains no {config.contact_email_token!r} token."
            )
        doc = doc.replace(
            config.contact_email_token,
            html.escape(contact_email, quote=True),
        )
        page_path.write_text(doc, encoding="utf-8")

    index_out = safe_out / "index.html"
    index_doc = index_out.read_text(encoding="utf-8")
    for proj in projections:
        index_doc = _replace_exact_once(
            index_doc,
            config.gallery_cards_token,
            proj.rendered_cards,
            context="Landing page",
        )
        index_doc = _replace_exact_once(
            index_doc,
            config.gallery_provenance_token,
            proj.provenance_html,
            context="Landing page",
        )
    if config.mark_source != "":
        raw_mark = (resolved_root / config.mark_source).read_text(encoding="utf-8").strip()
        decorated_mark, count = re.subn(
            r'<svg ([^>]*?) role="img" aria-label="[^"]*">',
            r'<svg class="title-mark" \1 aria-hidden="true" focusable="false">',
            raw_mark,
            count=1,
        )
        if count != 1:
            raise WebsiteBuildError(f"Unexpected root <svg> element in {config.mark_source}.")
        index_doc = _replace_exact_once(
            index_doc,
            config.mark_token,
            decorated_mark,
            context="Landing page",
        )
    if mcp_clients:
        marks_html = "\n".join(
            (
                '<li class="client-mark">'
                f'<img src="{html.escape(c.logo_path, quote=True)}" width="24" height="24" alt="">'
                f"<span>{html.escape(c.display_name)}</span>"
                "</li>"
            )
            for c in mcp_clients
        )
        index_doc = _replace_exact_once(
            index_doc,
            MCP_CLIENT_MARKS_TOKEN,
            marks_html,
            context="Landing page",
        )
    index_out.write_text(index_doc, encoding="utf-8")
    (safe_out / ".nojekyll").write_text("", encoding="utf-8")
    return validate_staged_website(safe_out, config)
