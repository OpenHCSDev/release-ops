How-To: Wire Reusable CI, Docs, and Website Workflows
=====================================================

Pin every caller workflow in ``.github/workflows/`` to an immutable 40-character ``OpenHCSDev/release-ops`` commit SHA so ``release-ops check-action-pins`` verifies exact provenance.

Configure ``pyproject.toml`` Sections
-------------------------------------

Add ``[tool.release-ops.test-slop]``, ``[tool.release-ops.harness]``, ``[tool.release-ops.docs]``, and ``[tool.release-ops.website]`` (or ``website/site.toml``) in your repository's ``pyproject.toml``.

Run Wheel-Installed Smoke Checks Locally
----------------------------------------

After installing your built candidate wheel into an isolated virtual environment, prove that the package imports strictly from site-packages rather than the source tree:

.. code-block:: python

   from pathlib import Path
   from release_ops.harness import InstalledSmokeConfig

   cfg = InstalledSmokeConfig.resolve(Path("."))
   assert cfg.distribution_name != ""
