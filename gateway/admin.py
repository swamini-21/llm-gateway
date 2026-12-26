"""Command line tool for the person running the gateway.

    python -m gateway.admin create-app compliance-rag --rpm 60 --daily-budget 1.00
    python -m gateway.admin list-apps
    python -m gateway.admin delete-app compliance-rag
    python -m gateway.admin report --hours 24
"""
import argparse
import os
import sqlite3
import statistics
import sys
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

from .config import Config, load_config
from .providers import Kind
from .store import Store


def percentile(values: list[int], p: int) -> int:
    return values[0] if len(values) == 1 else round(statistics.quantiles(values, n=100, method="inclusive")[p - 1])


def report(store: Store, hours: float, config: Config):
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="milliseconds")
    rows = store.query("SELECT * FROM requests WHERE created_at >= ?", (since,))
    if not rows:
        print(f"No requests in the last {hours:g} hours.")
        return
    # A timed-out call may still be billed. No token count came back, so its cost can't be estimated.
    # A model that is no longer in gateway.yaml is counted too, because its price is not known.
    unknown = {}
    for r in store.query("SELECT app, target, COUNT(*) AS n FROM attempts JOIN requests USING (request_id) "
                         "WHERE created_at >= ? AND outcome = ? GROUP BY app, target", (since, str(Kind.TIMEOUT))):
        if r["target"] not in config.targets or config.targets[r["target"]].is_paid:
            unknown[r["app"]] = unknown.get(r["app"], 0) + r["n"]
    print(f"{'app':<20}{'requests':>9}{'ok':>7}{'fallback':>10}{'p50 ms':>8}{'p95 ms':>8}{'est. cost':>12}{'cost unknown':>14}")
    for app in sorted({r["app"] for r in rows}):
        mine = [r for r in rows if r["app"] == app]
        ok = [r for r in mine if r["status"] == 200]
        times = [r["latency_ms"] for r in ok]
        p50, p95 = (percentile(times, 50), percentile(times, 95)) if times else ("-", "-")
        print(f"{app:<20}{len(mine):>9}{len(ok) / len(mine):>7.0%}{sum(r['used_fallback'] for r in mine):>10}"
              f"{p50:>8}{p95:>8}{'$%.5f' % sum(r['cost_usd'] for r in mine):>12}{unknown.get(app, 0):>14}")
    print("\nest. cost: tokens of answered requests times the prices in gateway.yaml, not the bill."
          "\ncost unknown: calls to paid models that timed out. They may still be billed and are not in est. cost.")
    print("\nWhat happened on each call to a model:")
    for r in store.query("SELECT target, outcome, COUNT(*) AS n FROM attempts JOIN requests USING (request_id) "
                         "WHERE created_at >= ? GROUP BY target, outcome ORDER BY target, n DESC", (since,)):
        print(f"  {r['target']:<18}{r['outcome']:<24}{r['n']:>6}")


def main(argv=None):
    load_dotenv()
    parser = argparse.ArgumentParser(prog="python -m gateway.admin")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create-app")
    create.add_argument("name")
    create.add_argument("--rpm", type=int, default=60, help="requests per minute")
    create.add_argument("--daily-budget", type=float, default=1.00, help="US dollars per day")
    sub.add_parser("delete-app").add_argument("name")
    sub.add_parser("list-apps")
    sub.add_parser("report").add_argument("--hours", type=float, default=24)
    args = parser.parse_args(argv)
    store = Store(os.getenv("GATEWAY_DB", "data/gateway.db"))

    if args.command == "create-app":
        try:
            key = store.create_app(args.name, args.rpm, args.daily_budget)
        except sqlite3.IntegrityError:
            sys.exit(f"An app named '{args.name}' already exists.")
        print(f"Key for {args.name} (shown once, put it in that app's .env file):\n{key}")
    elif args.command == "delete-app":
        print("Deleted." if store.delete_app(args.name) else "No app with that name.")
    elif args.command == "list-apps":
        for a in store.list_apps():
            print(f"{a.name:<20}{a.requests_per_minute:>5} requests/min   ${a.daily_budget_usd:.2f}/day")
    else:
        report(store, args.hours, load_config())


if __name__ == "__main__":
    main()
