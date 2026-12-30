How-To: Wire Unified Quality CI, Diataxis Docs, and Zero-Copy Websites
======================================================================

Call ``OpenHCSDev/release-ops/.github/workflows/quality-pipeline.yml@main`` in ``.github/workflows/ci.yml``. The pipeline resolves ``github.workflow_sha`` automatically at workflow start, so consumer repositories never duplicate per-job workflow calls or manual ``release_ops_ref`` pins.

Configure ``pyproject.toml`` and ``conf.py``
--------------------------------------------

Add ``[tool.release-ops.test-slop]``, ``[tool.release-ops.harness]``, ``[tool.release-ops.docs]``, and optional ``[tool.release-ops.website]`` overrides in ``pyproject.toml``. Standard CSS, partials, and legal pages project directly from ``release_ops.templates.website`` without checking copies into ``website/``. In ``docs/source/conf.py``, delegate metadata discovery to ``configure_sphinx``:

.. code-block:: python

   from pathlib import Path
   from release_ops.harness import InstalledSmokeConfig
   from release_ops.sphinx_ext import configure_sphinx

   cfg = InstalledSmokeConfig.resolve(Path('.'))
   assert cfg.distribution_name != ''
   assert callable(configure_sphinx)
