"""Run the stock Hermes kanban CLI with Workbench runtime adapters loaded."""
import sys
from loader import module


def main():
    integration=module("runtime")
    integration.install_dispatch()
    integration.install_respawn(module("kanban_active_pr"),module("forges"))
    integration.install_review(module("reviews"),module("forges"))
    from hermes_cli.main import main as hermes_main
    sys.argv.insert(1,"kanban")
    return hermes_main()


if __name__=="__main__":
    sys.exit(main())
