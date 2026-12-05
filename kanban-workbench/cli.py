"""Command-line access to the standalone Kanban Workbench plugin."""
import argparse
from pathlib import Path

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc

from loader import module


snapshot=module("replica").snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--board", default="default")
    commands = parser.add_subparsers(dest="command", required=True)
    timer = commands.add_parser("schedule")
    timer.add_argument("card")
    timer.add_argument("--at", required=True)
    timer.add_argument("--reason", default="")
    retire = commands.add_parser("supersede", help="Archive a blocked attempt and record its replacement")
    retire.add_argument("card")
    retire.add_argument("replacement")
    export = commands.add_parser("snapshot")
    export.add_argument("output", type=Path)
    commands.add_parser("maintain", help="Release due cards and collect completed jobs once")
    commands.add_parser("upgrade-reviews", help="Enforce review on a board with existing Workbench handoffs")
    commands.add_parser("require-reviews", help="Require repository review on every open and future card on this board")
    commands.add_parser("enable-retry-floor", help="Raise explicit retry limits below two on open and future cards")
    args = parser.parse_args()
    path = Path(kb.kanban_db_path(board=args.board))
    if not path.is_file():
        parser.error("Board database does not exist.")
    if args.command == "schedule":
        with kbc.connect_closing(path) as conn:
            print(module("operations").schedule(conn, args.card, args.at, args.reason)["reason"])
    elif args.command == "supersede":
        with kbc.connect_closing(path) as conn:
            print(module("supersession").retire(conn,args.card,args.replacement,module("runtime"),module("plans")))
    elif args.command == "snapshot":
        snapshot(path, args.output)
    elif args.command == "maintain":
        module("runtime").upgrade_board(path)
        module("operations").release_due(path)
        module("budget").collect(path)
        module("replica").refresh(path)
    elif args.command == "upgrade-reviews":
        module("runtime").upgrade_board(path)
    elif args.command == "require-reviews":
        with kbc.connect_closing(path) as conn:
            module("runtime").require_board_reviews(conn)
    elif args.command == "enable-retry-floor":
        with kbc.connect_closing(path) as conn:
            print(module("runtime").enable_retry_floor(conn),"open card limits raised")


if __name__ == "__main__":
    main()
