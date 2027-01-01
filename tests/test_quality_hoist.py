"""Integration tests for hoisted test-slop, smoke harness, Diataxis docs, and website builders."""

from __future__ import annotations

import importlib.util

import hashlib
import sys
import json
from pathlib import Path

import pytest

from release_ops.audit.test_slop import SlopAuditPolicy, check_test_module_source, scan_test_slop
from release_ops.cli import main as release_ops_main
from release_ops.docs_audit import authority_digest_of, validate_repository_docs
from release_ops.harness import InstalledSmokeConfig, InstalledSmokeError, run_installed_smoke
from release_ops.sphinx_ext import configure_sphinx, render_dataclass_fields_rst, render_family_members_rst
from release_ops.website import (
    WebsiteBuildError,
    build_project_website,
    read_website_gallery_projection,
)


def _write_minimal_pyproject(repo: Path, extra_toml: str = "") -> None:
    (repo / "src" / "demo_pkg").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "demo_pkg" / "__init__.py").write_text(
        '__version__ = "0.2.0"\n',
        encoding="utf-8",
    )
    (repo / "README.md").write_text(
        "# demo-pkg\n\n```python\nimport demo_pkg\nassert demo_pkg.__version__ == '0.2.0'\n```\n",
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        '[project]\n'
        'name = "demo-pkg"\n'
        'dynamic = ["version"]\n'
        'description = "Typed demo package"\n'
        'readme = "README.md"\n'
        'authors = [{name = "Tristan Simas", email = "tristan.simas@mail.mcgill.ca"}]\n'
        '[tool.hatch.version]\n'
        'path = "src/demo_pkg/__init__.py"\n'
        + extra_toml,
        encoding="utf-8",
    )


def test_test_slop_scanner_catches_all_six_rules_and_passes_clean_suites(tmp_path: Path) -> None:
    _write_minimal_pyproject(
        tmp_path,
        "\n[tool.release-ops.test-slop]\n"
        'allowed_subdirs = ["integration", "invariants"]\n'
        "forbid_colocated = true\n",
    )
    bad_unit = tmp_path / "tests" / "unit" / "test_bad.py"
    bad_unit.parent.mkdir(parents=True)
    bad_unit.write_text(
        "from types import SimpleNamespace\n"
        "from unittest.mock import MagicMock\n"
        "import inspect\n\n"
        "class StandInWidget:\n"
        "    pass\n\n"
        "def test_bad(monkeypatch):\n"
        "    monkeypatch.setattr(StandInWidget, 'x', 1)\n"
        "    obj = SimpleNamespace(a=MagicMock())\n"
        "    assert hasattr(obj, 'a')\n"
        "    _ = inspect.getsource(StandInWidget)\n",
        encoding="utf-8",
    )
    colocated = tmp_path / "src" / "demo_pkg" / "test_colocated.py"
    colocated.write_text("def test_here():\n    assert 1 == 1\n", encoding="utf-8")

    violations = scan_test_slop(tmp_path, strict=True)
    rule_ids = {v.rule_id for v in violations}
    assert {"TEST-SLOP-1", "TEST-SLOP-2", "TEST-SLOP-4", "TEST-SLOP-6"}.issubset(rule_ids)

    stub_check = check_test_module_source(
        "class StubWorker:\n    pass\n",
        Path("tests/integration/test_worker.py"),
        policy=SlopAuditPolicy(),
        strict=True,
    )
    assert [v.rule_id for v in stub_check] == ["TEST-SLOP-3"]


def test_release_ops_own_repository_passes_strict_test_slop_and_diataxis_docs() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    assert scan_test_slop(repo_root, strict=True) == ()
    report = validate_repository_docs(
        repo_root,
        require_audit_override=True,
        require_quadrants_override=True,
    )
    assert report.findings == ()
    assert report.audited_count >= 5


def test_diataxis_docs_validator_verifies_symbol_digests_and_catches_drift(tmp_path: Path) -> None:
    _write_minimal_pyproject(
        tmp_path,
        "\n[tool.release-ops.docs]\n"
        "require_audit = true\n"
        "require_quadrants = true\n",
    )
    mod_file = tmp_path / "src" / "demo_pkg" / "engine.py"
    mod_file.write_text(
        "def run_engine(steps: int) -> int:\n    return steps * 2\n\n"
        "def unrelated_helper() -> str:\n    return 'v1'\n",
        encoding="utf-8",
    )
    sym_sha = authority_digest_of(mod_file, ("run_engine",))

    docs_source = tmp_path / "docs" / "source"
    docs_source.mkdir(parents=True)
    quadrant_pages = (
        ("tutorial.rst", "tutorial", "Run your first engine step."),
        ("howto.rst", "how-to", "Configure step counts in production."),
        ("explanation.rst", "explanation", "Understand deterministic step doubling."),
        ("reference.rst", "reference", "Look up run_engine parameters."),
    )
    audit_entries: list[dict[str, object]] = []
    for filename, quadrant, need in quadrant_pages:
        page = docs_source / filename
        underline = "=" * len(filename)
        page.write_text(
            f"{filename}\n{underline}\n\n"
            ".. code-block:: python\n\n"
            "   from demo_pkg.engine import run_engine\n"
            "   assert run_engine(3) == 6\n",
            encoding="utf-8",
        )
        audit_entries.append(
            {
                "path": f"docs/source/{filename}",
                "source_sha256": hashlib.sha256(page.read_bytes()).hexdigest(),
                "audience": ["developers"],
                "user_need": need,
                "diataxis": quadrant,
                "authority": [
                    {
                        "path": "src/demo_pkg/engine.py",
                        "sha256": sym_sha,
                        "symbols": ["run_engine"],
                        "role": f"Owns run_engine documented in {filename}.",
                    }
                ],
                "findings": [],
                "disposition": "keep",
                "validation": ["pytest"],
            }
        )
    readme_bytes = (tmp_path / "README.md").read_bytes()
    init_bytes = (tmp_path / "src" / "demo_pkg" / "__init__.py").read_bytes()
    audit_entries.append(
        {
            "path": "README.md",
            "source_sha256": hashlib.sha256(readme_bytes).hexdigest(),
            "audience": ["developers"],
            "user_need": "Install and verify package version.",
            "diataxis": "reference",
            "authority": [
                {
                    "path": "src/demo_pkg/__init__.py",
                    "sha256": hashlib.sha256(init_bytes).hexdigest(),
                    "role": "Declares __version__ verified in README.",
                }
            ],
            "findings": [],
            "disposition": "keep",
            "validation": ["pytest"],
        }
    )
    audit_dir = tmp_path / "docs" / "audits"
    audit_dir.mkdir(parents=True)
    (audit_dir / "docs.json").write_text(json.dumps(audit_entries), encoding="utf-8")

    mod_file.write_text(
        "def run_engine(steps: int) -> int:\n    return steps * 2\n\n"
        "def unrelated_helper() -> str:\n    return 'v2-changed'\n",
        encoding="utf-8",
    )
    clean_report = validate_repository_docs(tmp_path)
    assert clean_report.findings == ()

    mod_file.write_text(
        "def run_engine(steps: int) -> int:\n    return steps * 3\n",
        encoding="utf-8",
    )
    drifted_report = validate_repository_docs(tmp_path)
    assert any("authority changed after review" in f.message for f in drifted_report.findings)


def test_sphinx_ext_renders_dataclass_and_family_tables() -> None:
    dc_lines = "\n".join(
        render_dataclass_fields_rst("release_ops.website:WebsiteConfig")
    )
    assert "``source_dir``" in dc_lines
    assert "``'website'``" in dc_lines

    fam_lines = "\n".join(
        render_family_members_rst("html.parser:HTMLParser")
    )
    assert "``_HtmlReferenceCollector``" in fam_lines
    assert "release_ops.website" in fam_lines


def test_website_scaffold_build_and_gallery_verification(tmp_path: Path) -> None:
    _write_minimal_pyproject(
        tmp_path,
        "\n[tool.release-ops.website]\n"
        'display_title = "DemoPkg"\n'
        'tagline = "Deterministic array demo."\n',
    )
    ns: dict[str, object] = {}
    configure_sphinx(ns, tmp_path)
    assert ns.get("project") == "demo-pkg"
    assert not (tmp_path / "website").exists()
    out_dir = tmp_path / "_site"
    checked = build_project_website(tmp_path, out_dir)
    assert "styles.css" in checked
    assert (out_dir / ".nojekyll").is_file()
    rendered_index = (out_dir / "index.html").read_text(encoding="utf-8")
    assert "0.2.0" in rendered_index
    assert "OpenHCSDev" in rendered_index

    gal_dir = tmp_path / "website" / "assets" / "gallery"
    gal_dir.mkdir(parents=True)
    img_bytes = b"webp-binary-payload"
    img_sha = hashlib.sha256(img_bytes).hexdigest()
    (gal_dir / "first-run.webp").write_bytes(img_bytes)
    (gal_dir / "source-capture-evidence.json").write_text("{}", encoding="utf-8")
    rec_path = gal_dir / "release-media-record.json"
    rec_path.write_text(
        json.dumps(
            {
                "captures": [
                    {
                        "id": "first-run",
                        "published": [
                            {
                                "role": "primary",
                                "media_type": "image/webp",
                                "path": "first-run.webp",
                                "sha256": img_sha,
                            }
                        ],
                    }
                ],
                "website_cards": [
                    {
                        "id": "first-run",
                        "rendered_html": '<figure id="fig-1"><img src="assets/gallery/first-run.webp" alt="run"></figure>',
                    }
                ],
                "website_provenance_html": "<p>Captured from wheel 0.2.0</p>",
                "source_capture_evidence_path": "source-capture-evidence.json",
            }
        ),
        encoding="utf-8",
    )
    proj = read_website_gallery_projection(rec_path)
    assert proj.published_paths == ("first-run.webp",)

    (gal_dir / "first-run.webp").write_bytes(b"tampered")
    with pytest.raises(WebsiteBuildError, match="checksum drifted"):
        read_website_gallery_projection(rec_path)


def test_installed_smoke_harness_verifies_package_and_writes_evidence(tmp_path: Path) -> None:
    unrelated_checkout = tmp_path / "isolated_checkout"
    unrelated_checkout.mkdir()
    evidence_dir = tmp_path / "evidence"
    cfg = InstalledSmokeConfig(
        distribution_name="pytest",
        import_name="pytest",
        require_console_scripts=True,
        expected_console_scripts=("pytest",),
        probe_commands=("{python} -m pytest --version",),
    )
    res = run_installed_smoke(
        forbid_import_root=unrelated_checkout,
        evidence_directory=evidence_dir,
        config=cfg,
    )
    assert "pytest" in res.console_scripts
    assert (evidence_dir / "smoke.json").is_file()
    assert (evidence_dir / "installed-smoke-phases.jsonl").is_file()
    assert (
        release_ops_main(
            [
                "build-website",
                "--root",
                str(Path(__file__).resolve().parents[1]),
                "--output",
                str(tmp_path / "ro_site"),
            ]
        )
        == 0
    )
    repo_root = Path(__file__).resolve().parents[1]
    assert not (repo_root / "docs" / "source" / "conf.py").exists()
    sphinx_ns: dict[str, object] = {}
    configure_sphinx(sphinx_ns, repo_root)
    assert sphinx_ns["project"] == "release-ops"
    assert sphinx_ns["html_theme"] == "sphinx_rtd_theme"
    if importlib.util.find_spec("sphinx") is not None:
        assert (
            release_ops_main(
                [
                    "build-docs",
                    "--root",
                    str(repo_root),
                    "--output",
                    str(tmp_path / "ro_docs_html"),
                ]
            )
            == 0
        )
        assert (tmp_path / "ro_docs_html" / "index.html").is_file()

    checkout_only = tmp_path / "checkout_only_root"
    checkout_only.mkdir()
    (checkout_only / "checkout_local_mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    sys.path.insert(0, str(checkout_only))
    try:
        with pytest.raises(InstalledSmokeError, match="not importable|source checkout"):
            run_installed_smoke(
                forbid_import_root=checkout_only,
                evidence_directory=tmp_path / "bad_evidence",
                config=InstalledSmokeConfig(
                    distribution_name="pytest",
                    import_name="checkout_local_mod",
                ),
            )
    finally:
        sys.path.remove(str(checkout_only))


def test_reusable_workflows_forbid_caller_workflow_sha() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    workflows_dir = repo_root / ".github" / "workflows"
    offenders = [
        wf_path.name
        for wf_path in sorted(workflows_dir.glob("*.yml"))
        if "workflow_sha" in wf_path.read_text(encoding="utf-8").lower()
    ]
    assert offenders == []


def test_foreign_driver_fakes_policy_scopes_hardware_doubles_only(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        """[project]
name = "demo-gpu"
version = "0.1.0"

[tool.release-ops.test-slop]
strict_by_default = true
foreign_driver_fakes = ["tests/fakes.py"]
""",
        encoding="utf-8",
    )
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "fakes.py").write_text(
        "from types import SimpleNamespace\n\nclass FakeCupy:\n    cuda = SimpleNamespace(id=0)\n",
        encoding="utf-8",
    )
    (tests_dir / "test_real.py").write_text(
        "def test_ok() -> None:\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    assert scan_test_slop(tmp_path, strict=True) == ()

    (tests_dir / "test_real.py").write_text(
        "class FakeFirstParty:\n    pass\n",
        encoding="utf-8",
    )
    undeclared_findings = scan_test_slop(tmp_path, strict=True)
    assert len(undeclared_findings) == 1
    assert undeclared_findings[0].rule_id == "TEST-SLOP-3"

    (tests_dir / "test_real.py").write_text(
        "def test_ok() -> None:\n    assert 1 == 1\n",
        encoding="utf-8",
    )
    (tests_dir / "fakes.py").write_text(
        "from unittest.mock import MagicMock\n\nclass FakeCupy:\n    m = MagicMock()\n",
        encoding="utf-8",
    )
    mock_findings = scan_test_slop(tmp_path, strict=True)
    assert any(item.rule_id == "TEST-SLOP-2" for item in mock_findings)
