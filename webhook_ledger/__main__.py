"""Compare payment exports or run an offline webhook recovery scenario."""

import argparse
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from . import Claim, Conflict, Event, Ledger, reconcile


def deliver(path: Path, message: Claim) -> bool:
    """The receiver uses its own database, independent of the sender's lease."""
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS receipts (
                   operation_id TEXT PRIMARY KEY, invoice_id TEXT, delta_cents INTEGER
               )"""
        )
        added = db.execute(
            "INSERT INTO receipts VALUES (?, ?, ?) ON CONFLICT(operation_id) DO NOTHING",
            (message.operation_id, message.invoice_id, message.delta_cents),
        )
        return added.rowcount == 1


def next_message(ledger: Ledger) -> Claim:
    message = ledger.claim()
    if message is None:
        raise RuntimeError("expected a delivery")
    return message


def demo(folder: Path) -> None:
    now = 1000
    db, sink = folder / "ledger.db", folder / "receiver.db"
    ledger = Ledger(db, clock=lambda: now)
    refund = Event("evt-1", "refund-1", "inv-7", "refund", 2500)
    payment = Event("evt-2", "sale-1", "inv-7", "payment", 12500)

    print("INBOX                                  NET CENTS")
    for label, event in [
        ("Refund arrives first", refund),
        ("Payment arrives", payment),
        ("Same event ID", payment),
        ("New ID, same sale", replace(payment, event_id="evt-3")),
        ("Changed amount", replace(payment, cents=1)),
    ]:
        try:
            outcome = ledger.ingest(event)
        except Conflict:
            outcome = "conflict"
        print(f"{label:23}{outcome:16}{ledger.balance('inv-7'):>9}")
        now += 1

    print("\nOUTBOX")
    first = next_message(ledger)
    deliver(sink, first)
    if not ledger.ack(first):
        raise RuntimeError("unexpected lease expiry")
    print(f"{first.operation_id}  delivered and acknowledged")

    lost = next_message(ledger)
    deliver(sink, lost)
    print(f"{lost.operation_id}    receiver committed, worker stopped before ACK")
    now += 30  # No sleeps. Reopen the database after the lease expires.
    restarted = Ledger(db, clock=lambda: now)
    replay = next_message(restarted)
    inserted = deliver(sink, replay)
    if inserted or restarted.ack(lost) or not restarted.ack(replay):
        raise RuntimeError("unsafe replay")
    print(
        f"{replay.operation_id}    attempt {replay.attempt}, "
        "duplicate ignored, stale ACK rejected"
    )

    with closing(sqlite3.connect(sink)) as receiver:
        count, net = receiver.execute("SELECT count(*), sum(delta_cents) FROM receipts").fetchone()
    if (count, net) != (2, 10000) or net != restarted.balance("inv-7") or restarted.claim():
        raise RuntimeError("reconciliation failed")
    print(f"OK        {count} unique receipts, both databases agree on {net} cents")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="replay a failure using temporary databases")
    check = commands.add_parser(
        "reconcile", help="compare two CSVs by operation ID",
        description="Compare provider and internal exports. Exit 0 clean, 1 differences, 2 invalid.",
        allow_abbrev=False,
    )
    for side in ("provider", "internal"):
        check.add_argument(side, type=Path, metavar=f"{side}.csv")
        check.add_argument(
            f"--{side}-columns", default=reconcile.DEFAULT_COLUMNS, metavar="ID,AMOUNT,CURRENCY",
            help=f"exact header names, default {reconcile.DEFAULT_COLUMNS}",
        )
        check.add_argument(
            f"--{side}-delimiter", choices=reconcile.DELIMITERS, default="comma",
            help="field separator (default comma)",
        )
        check.add_argument(
            f"--{side}-format", choices=reconcile.FORMATS, default="cents",
            help="amount units (default cents). Decimal formats require 1 or 2 fractional digits.",
        )
    check.add_argument("--json", action="store_true", help="emit a single JSON report")
    args = parser.parse_args(argv)
    if args.command == "reconcile":
        return reconcile.run(args)
    with TemporaryDirectory() as tmp:
        demo(Path(tmp))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
