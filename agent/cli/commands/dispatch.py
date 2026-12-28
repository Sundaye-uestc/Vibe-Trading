"""Dispatch commands shared by the fork and the v0.1.21 research UI."""

from __future__ import annotations

import argparse


def dispatch(args: argparse.Namespace) -> int | None:
    if args.command in ("reports", "setup-status"):
        from cli.commands.reports import execute
        return execute(args)
    if args.command == "desk":
        from cli.commands.desk import dispatch as handle
    elif args.command == "project":
        from cli.commands.project import dispatch as handle
    elif args.command == "research-lab":
        from src.research_lab.cli import dispatch as handle
    elif args.command == "paper-ledger":
        from cli.commands.paper_ledger import dispatch as handle
    elif args.command == "automation":
        from src.scheduling.automation import cli

        return cli(args.operation, args.key)
    elif args.command == "inbox":
        from cli.commands.inbox import run

        return run(args.operation, args.payload)
    else:
        return None
    return int(handle(args) or 0)


def main(argv: list[str] | None = None) -> int:
    from cli._legacy import main as cli_main

    return cli_main(argv)
