"""cli — the ledger on the command line.

    python3 -m ledger.cli --journal FILE balance ACCOUNT [--until YYYY-MM-DD]
    python3 -m ledger.cli --journal FILE trial-balance [--until YYYY-MM-DD]
    python3 -m ledger.cli --journal FILE income PERIOD
    python3 -m ledger.cli --journal FILE export
"""
from __future__ import annotations

import argparse
import sys
from datetime import date

from . import csvexport, periods, report, store
from .money import format_eur


def _day(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a date: {text!r}") from None


def main(argv=None, out=None) -> int:
    out = out or sys.stdout
    parser = argparse.ArgumentParser(prog="ledger")
    parser.add_argument("--journal", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    balance = commands.add_parser("balance")
    balance.add_argument("account")
    balance.add_argument("--until", type=_day)
    trial = commands.add_parser("trial-balance")
    trial.add_argument("--until", type=_day)
    income = commands.add_parser("income")
    income.add_argument("period")
    commands.add_parser("export")
    args = parser.parse_args(argv)

    journal = store.load(args.journal)
    if args.command == "balance":
        if args.account not in journal.chart:
            print(f"ledger: no account {args.account}", file=sys.stderr)
            return 2
        print(f"{args.account} {format_eur(journal.balance(args.account, until=args.until))}",
              file=out)
    elif args.command == "trial-balance":
        out.write(report.render_trial_balance(report.trial_balance(journal, args.until)))
    elif args.command == "income":
        period = periods.parse(args.period)
        out.write(report.render_income_statement(
            report.income_statement(journal, period.start, period.end)))
    elif args.command == "export":
        csvexport.export_journal(journal, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
