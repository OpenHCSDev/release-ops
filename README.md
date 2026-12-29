# release-ops

Single-owner typed release tooling, structural guardrails, composite actions, and zero-flag reusable GitHub Actions workflows for `OpenHCSDev` repositories.

## Capabilities

- **Python CLI (`release-ops`)**:
  - `release-ops version show` / `release-ops version bump [VERSION] [--commit]`
  - `release-ops readiness` / `release-ops verify-tag` / `release-ops cut`
  - `release-ops wait-pypi` / `release-ops check-floors` / `release-ops pin-deps`
  - `release-ops validate-wheel` / `release-ops sign-windows-wheel`
  - `release-ops check-no-typing-any` / `release-ops check-action-pins` / `release-ops check-first-party-deps` / `release-ops sync-first-party-deps` / `release-ops check-r1`
  - `release-ops resolve-baseline`
- **Composite Actions (`actions/*`)**:
  - `OpenHCSDev/release-ops/actions/verify-release-commit`
  - `OpenHCSDev/release-ops/actions/publish-pure-pypi` (preserves caller OIDC `job_workflow_ref` for PyPI Trusted Publishing)
  - `OpenHCSDev/release-ops/actions/publish-mcp-registry` (preserves caller OIDC `job_workflow_ref` for MCP Registry)
- **Composable Reusable Workflows (`.github/workflows/*`)**:
  - `guardrails.yml` & `ratchet.yml`: pinned `actionlint`, `typing.Any`/`cast` AST ban, action-pin check, unpinned latest-main `OpenHCSDev` dependency floor check, `agent-comms-ratchet`, and NRA R1 scan
  - `docs-sphinx.yml`: wheelhouse install, doc validation, and Sphinx `-E -W --keep-going`
  - `coverage-pages.yml`: matrix coverage artifact combination and upload
  - `pytest-coverage-pages.yml`: single-repo `pytest --cov`, badge generation, and GitHub Pages deploy
  - `publish-msix-store.yml`: self-contained Windows MSIX build, Smart App Control CodeIntegrity + signed-Java audit, and fail-closed Microsoft Partner Center submission
