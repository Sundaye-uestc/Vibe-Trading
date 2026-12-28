"""Additional command families for the local client and the standalone worker."""

from __future__ import annotations

import argparse


def register(subparsers: argparse._SubParsersAction) -> None:
    from cli.commands import desk_parser, paper_ledger, project, reports
    from src.research_lab.cli import add_subparser

    reports.register(subparsers)
    desk_parser.register(subparsers)
    project.add_subparser(subparsers)
    paper_ledger.add_parser(subparsers)
    add_subparser(subparsers)
    inbox = subparsers.add_parser("inbox", help="Manage research tasks, event subscriptions and an independent worker")
    inbox.add_argument("operation", choices=["status", "worker", "stop", "submit", "subscribe", "event", "steer",
                                             "approve", "cancel", "retry", "pause", "resume"])
    inbox.add_argument("payload", nargs="?", help="Task/rule ID or a JSON object for submit, subscribe or event")
    automation = subparsers.add_parser("automation", help="Inspect and control local tracking")
    automation.add_argument("operation", choices=["status", "worker", "check", "pause", "resume", "ai_on", "ai_off"])
    automation.add_argument("key", nargs="?")


def build_parser() -> argparse.ArgumentParser:
    from cli._legacy import _build_parser

    return _build_parser()
