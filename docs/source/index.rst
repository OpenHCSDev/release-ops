release-ops Documentation
=========================

``release-ops`` unifies release automation, structural guardrails, installed-wheel integration harnessing, Diataxis documentation audits, and static project websites across ``OpenHCSDev``.

Choose by what you need now
---------------------------

- **Learn by doing (Tutorial)**: :doc:`tutorials/first_project` walks through wiring a repository onto ``release-ops`` locally from scratch.
- **Complete a task (How-to)**: :doc:`how_to/wire_workflows` configures reusable GitHub Actions workflows for PR gates, integration matrices, docs, and GitHub Pages.
- **Understand the model (Explanation)**: :doc:`explanation/architecture` explains why every quality check executes from one typed Python package against built wheels.
- **Look up exact facts (Reference)**: :doc:`reference/cli_and_config` documents ``[tool.release-ops]`` tables and code-derived configuration records.

.. toctree::
   :maxdepth: 2
   :caption: Diataxis Quadrants

   tutorials/first_project
   how_to/wire_workflows
   explanation/architecture
   reference/cli_and_config
