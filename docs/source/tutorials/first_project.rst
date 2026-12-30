Tutorial: Verify Your First OpenHCSDev Package
==============================================

This tutorial runs the complete ``release-ops`` local verification loop on a Python package checkout.

Step 1: Inspect Version Authority and Structural Gates
------------------------------------------------------

Run the static AST gates from the repository root to verify version metadata, zero ``typing.Any`` or ``typing.cast`` annotations, and zero test-slop violations:

.. code-block:: python

   from pathlib import Path
   from release_ops.audit.no_typing_any import scan_repository
   from release_ops.audit.test_slop import scan_test_slop

   repo = Path(".")
   assert scan_repository(repo) == ()
   assert scan_test_slop(repo, strict=True) == ()

Step 2: Validate Diataxis Docs and Build the Project Website
------------------------------------------------------------

Run ``release-ops validate-docs --require-audit --require-quadrants`` and ``release-ops build-website --output _site`` to verify every documentation authority pin and stage the static landing site into ``_site/``.
