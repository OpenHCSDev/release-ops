# release-ops

Single-owner typed release tooling, structural guardrails, installed-wheel integration harness, four-quadrant Diataxis documentation validator, zero-copy static website builder, Android Qt6 packaging, and zero-flag reusable GitHub Actions workflows for `OpenHCSDev` repositories.

## Capabilities

- **Python CLI (`release-ops`)**:
  - **Release & Dependency Authority**: `version show|bump|stage-candidate`, `readiness`, `verify-tag`, `cut`, `wait-pypi`, `check-floors`, `list-local-projects`, `pin-deps resolve|apply`, `sync-submodules plan|sync|release`, `publish-oidc`, `validate-wheel`, `sign-windows-wheel`, `resolve-baseline`
  - **Structural & AST Guardrails**: `check-no-typing-any`, `check-no-typing-any-ratchet`, `check-action-pins`, `check-first-party-deps`, `sync-first-party-deps`, `check-r1`, `check-test-slop`
  - **Installed-Wheel Integration & Smoke Harness**: `install-candidate`, `run-installed-tests`, `smoke-installed`
  - **Zero-Copy Diataxis Documentation & Introspection**: `validate-docs` (`--require-audit`, `--require-quadrants`, `--authority-digest`), `build-docs` (projects Sphinx configuration directly from `pyproject.toml` with zero checked-in `conf.py`), and Sphinx extension `release_ops.sphinx_ext` (`configure_sphinx`, `openhcsdev-dataclass-fields`, `openhcsdev-family-members`)
  - **Zero-Copy Project Websites & Galleries**: `validate-gallery`, `build-website` (projects shared templates from `release_ops.templates.website` + `pyproject.toml` with optional file-level overrides under `website/`)
  - **Android Qt6 Packaging**: `android spec|toolchain|closure|assemble|bundle-check|verify-apk|build`
- **Composite Actions (`actions/*`)**:
  - `OpenHCSDev/release-ops/actions/verify-release-commit`
  - `OpenHCSDev/release-ops/actions/publish-pure-pypi`
  - `OpenHCSDev/release-ops/actions/publish-mcp-registry`
- **Composable Reusable Workflows (`.github/workflows/*`)**:
  - `quality-pipeline.yml`: unified `@main` CI pipeline combining `structural-ratchet`, `nra-r1`, multi-OS/multi-Python wheel-installed integration tests, `smoke-installed`, four-quadrant Diataxis `validate-docs` + Sphinx `-E -W --keep-going`, and zero-copy `build-website` + GitHub Pages deploy
  - `guardrails.yml` & `ratchet.yml`: pinned `actionlint`, `typing.Any`/`cast` AST ban, action-pin check, unpinned latest-main `OpenHCSDev` dependency floor check, optional `check-test-slop`, `NominalRefactorAdvisor@main` diff ratchet, and NRA R1 scan
  - `pr-checks.yml`, `integration-harness.yml`, `published-release-canary.yml`, `docs-sphinx.yml`, `website-pages.yml`, `android-apk.yml`, `coverage-pages.yml`, `pytest-coverage-pages.yml`, `pytest-matrix.yml`, `publish-msix-store.yml`

## Quick Verification

```python
from pathlib import Path
from release_ops.versioning import discover_project_identity

identity = discover_project_identity(Path("."))
assert identity.package_name == "release-ops"
```
