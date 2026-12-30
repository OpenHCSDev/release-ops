Explanation: Single-Authority Wheel-Proven Quality
==================================================

Splitting verification logic between shell snippets in GitHub Actions YAML and ad-hoc local scripts causes drift between developer worktrees and CI runners.

Why Every Check Lives in ``src/release_ops/``
---------------------------------------------

``release-ops`` keeps every audit, wheelhouse builder, installed-package test runner, Diataxis validator, and website projection inside one typed Python package (``src/release_ops/cli.py``). Reusable workflows in ``.github/workflows/`` install ``release-ops`` at an immutable SHA and invoke the same CLI subcommands that developers and agents run inside ``/home/ts/wt/`` worktrees.

Why Integration Suites Forbid Source-Checkout Imports
-----------------------------------------------------

Editable installs hide missing wheel assets, undeclared entry points, and packaging boundary bugs. ``release-ops run-installed-tests`` and ``release-ops smoke-installed`` strip the source checkout from ``sys.path`` and ``PYTHONPATH`` so tests fail immediately if an import escapes the built wheel.
