"""CLI: view positions, recent decisions, P&L, current mode."""
import argparse
import os

from dotenv import load_dotenv

from db.connection import get_connection
from db.queries import get_positions, get_realized_pnl, get_recent_decisions

load_dotenv()


def cmd_mode(args):
    print(f"mode: {args.env}")


def cmd_positions(args):
    with get_connection() as conn, conn.cursor() as cur:
        rows = get_positions(cur, args.env)
    if not rows:
        print(f"no open positions ({args.env})")
        return
    print(f"{'TICKER':<8}{'QTY':>12}{'AVG COST':>12}{'REALIZED PNL':>16}")
    for row in rows:
        print(f"{row['ticker']:<8}{row['quantity']:>12}{row['avg_cost']:>12}{row['realized_pnl']:>16}")


def cmd_decisions(args):
    with get_connection() as conn, conn.cursor() as cur:
        rows = get_recent_decisions(cur, args.env, args.limit)
    if not rows:
        print(f"no decisions ({args.env})")
        return
    for row in rows:
        line = f"{row['created_at']}  {row['ticker']:<6}{row['action']:<5}{row['status']:<10}size={row['proposed_size']}"
        if row["status"] in ("vetoed", "resized") and row["risk_veto_reason"]:
            line += f"  reason={row['risk_veto_reason']}"
        print(line)


def cmd_pnl(args):
    with get_connection() as conn, conn.cursor() as cur:
        total = get_realized_pnl(cur, args.env)
    print(f"realized P&L ({args.env}): {total}")


def build_parser():
    parser = argparse.ArgumentParser(prog="cli.py", description="Rext TradingBot CLI")
    parser.add_argument("--env", default=os.environ.get("WEBULL_ENV", "test"), choices=["test", "my"])
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("mode").set_defaults(func=cmd_mode)
    sub.add_parser("positions").set_defaults(func=cmd_positions)

    decisions_parser = sub.add_parser("decisions")
    decisions_parser.add_argument("--limit", type=int, default=20)
    decisions_parser.set_defaults(func=cmd_decisions)

    sub.add_parser("pnl").set_defaults(func=cmd_pnl)

    return parser


def main():
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
