# release-ops

Single-owner typed release tooling, structural guardrails, installed-wheel integration harness, four-quadrant Diataxis documentation validator, static website builder, and zero-flag reusable GitHub Actions workflows for `OpenHCSDev` repositories.

## Capabilities

- **Python CLI (`release-ops`)**:
  - **Release & Dependency Authority**: `version show|bump|stage-candidate`, `readiness`, `verify-tag`, `cut`, `wait-pypi`, `check-floors`, `list-local-projects`, `pin-deps resolve|apply`, `sync-submodules plan|sync|release`, `publish-oidc`, `validate-wheel`, `sign-windows-wheel`, `resolve-baseline`
  - **Structural & AST Guardrails**: `check-no-typing-any`, `check-no-typing-any-ratchet`, `check-action-pins`, `check-first-party-deps`, `sync-first-party-deps`, `check-r1`, `check-test-slop`
  - **Installed-Wheel Integration & Smoke Harness**: `install-candidate`, `run-installed-tests`, `smoke-installed`
  - **Diataxis Documentation & Introspection**: `validate-docs` (`--require-audit`, `--require-quadrants`, `--authority-digest`), plus Sphinx extension `release_ops.sphinx_ext` (`openhcsdev-dataclass-fields`, `openhcsdev-family-members`)
  - **Unified Project Websites & Galleries**: `validate-gallery`, `build-website` (zero-copy template projection)
- **Composite Actions (`actions/*`)**:
  - `OpenHCSDev/release-ops/actions/verify-release-commit`
  - `OpenHCSDev/release-ops/actions/publish-pure-pypi`
  - `OpenHCSDev/release-ops/actions/publish-mcp-registry`
- **Composable Reusable Workflows (`.github/workflows/*`)**:
  - `guardrails.yml` & `ratchet.yml`: pinned `actionlint`, `typing.Any`/`cast` AST ban, action-pin check, unpinned latest-main `OpenHCSDev` dependency floor check, optional `check-test-slop`, `agent-comms-ratchet`, and NRA R1 scan
  - `pr-checks.yml`: fast two-lane PR gate (`invariants-and-parity` + `smoke-installed` with evidence artifacts)
  - `integration-harness.yml`: cross-OS (`ubuntu-latest`, `windows-latest`, `macos-15-intel`) and multi-Python (`3.11` to `3.14`) wheel-installed integration and coverage matrix
  - `published-release-canary.yml`: scheduled cross-OS live-PyPI installation and `smoke-installed` canary
  - `docs-sphinx.yml`: wheelhouse install, `validate-docs` Diataxis audit & AST snippet proof, optional quickstart smoke, and Sphinx `-E -W --keep-going`
  - `website-pages.yml`: `build-website` token/link/gallery validation and GitHub Pages deployment
  - `coverage-pages.yml`, `pytest-coverage-pages.yml`, `pytest-matrix.yml`, `publish-msix-store.yml`

## Quick Verification

```python
from pathlib import Path
from release_ops.versioning import discover_project_identity

identity = discover_project_identity(Path("."))
assert identity.package_name == "release-ops"
```
