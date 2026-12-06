# Kanban Workbench

Kanban Workbench is a standalone fork of the Hermes Kanban dashboard. It adds independent plan and patch review, public acceptance checks, usage and budget previews, and orchestrator notices for cards that need attention. Review targets can be local Git repositories, GitHub pull requests or Forgejo pull requests.

The installable plugin is in [kanban-workbench](kanban-workbench/). See the [plugin guide](kanban-workbench/README.md) for installation, configuration, and use. The plugin retains the [upstream MIT license](kanban-workbench/LICENSE).

## Verification

Run the following commands from this checkout in a Hermes development environment with its test dependencies and Node.js available.

```sh
python -B test_fork.py
python -B test_audit.py
python -B test_attention.py
python -B -m pytest -p no:cacheprovider -q test_dev_respawn.py test_handoff.py test_recovery.py
node --check kanban-workbench/desktop/plugin.js
node --check kanban-workbench/dashboard/dist/index.js
```
