"""Command line entry point.

    python -m ops_agent.cli seed                # build demo.db with fake data
    python -m ops_agent.cli checks              # run the SQL checks, no model
    python -m ops_agent.cli run                 # let the agent review the catalog
    python -m ops_agent.cli review              # approve or reject its proposals
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import urllib.request
from datetime import date
from pathlib import Path

from . import checks, db, tools

DEFAULT_DB = Path("demo.db")


def _notify_slack(text: str) -> None:
    """Post the report to Slack when SLACK_WEBHOOK_URL is set. Optional."""
    url = os.environ.get("SLACK_WEBHOOK_URL")
    if not url:
        return
    req = urllib.request.Request(url, data=json.dumps({"text": text}).encode(),
                                 headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=10).close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="ops_agent")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("seed")
    sub.add_parser("checks")
    run_p = sub.add_parser("run")
    run_p.add_argument("--effort", default="medium",
                       choices=["low", "medium", "high", "xhigh", "max"])
    sub.add_parser("review")
    args = parser.parse_args(argv)

    if args.cmd == "seed":
        db.seed(args.db)
        print(f"Created {args.db} with a synthetic catalog.")

    elif args.cmd == "checks":
        with db.connect(args.db, read_only=True) as conn:
            print(json.dumps(checks.run_all(conn, date.today()), indent=2))

    elif args.cmd == "run":
        import anthropic

        from . import agent

        logging.basicConfig(level=logging.INFO, format="%(message)s")
        client = anthropic.Anthropic().beta.messages
        result = agent.run(args.db, client, effort=args.effort)
        print("\n" + result.report)
        print(f"\n{len(result.tool_calls)} tool calls in {result.turns} turns. "
              f"Pending approval: {len(tools.pending_changes(args.db))}.")
        _notify_slack(result.report)

    elif args.cmd == "review":
        pending = tools.pending_changes(args.db)
        if not pending:
            print("Nothing waiting for approval.")
        who = os.environ.get("USER", "reviewer")
        for change in pending:
            print(f"\n#{change['id']} {change['kind']} {change['sku']} {change['payload']}")
            print(f"   why: {change['reason']}")
            answer = input("   approve? [y/N] ").strip().lower()
            print("  ", tools.decide_change(args.db, change["id"], answer == "y", who))


if __name__ == "__main__":
    main()
