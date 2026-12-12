import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from os import PathLike, fspath
from typing import Literal

_SCHEMA = """
CREATE TABLE IF NOT EXISTS operations (
    operation_id TEXT PRIMARY KEY NOT NULL,
    invoice_id   TEXT NOT NULL,
    delta_cents  INTEGER NOT NULL CHECK (delta_cents != 0)
);
CREATE TABLE IF NOT EXISTS inbox (
    event_id     TEXT PRIMARY KEY NOT NULL,
    operation_id TEXT NOT NULL REFERENCES operations
);
CREATE TABLE IF NOT EXISTS balances (
    invoice_id TEXT PRIMARY KEY NOT NULL,
    net_cents  INTEGER NOT NULL CHECK (typeof(net_cents) = 'integer')
);
CREATE TABLE IF NOT EXISTS outbox (
    operation_id TEXT PRIMARY KEY NOT NULL REFERENCES operations,
    due          REAL NOT NULL,
    attempt      INTEGER NOT NULL DEFAULT 0,
    token        TEXT,
    delivered    REAL
);
CREATE INDEX IF NOT EXISTS ready ON outbox(due, operation_id)
    WHERE delivered IS NULL;
"""


class Conflict(ValueError):
    """A known event or operation ID now refers to different data."""


@dataclass(frozen=True)
class Event:
    event_id: str
    operation_id: str
    invoice_id: str
    kind: Literal["payment", "refund"]
    cents: int

    def __post_init__(self) -> None:
        for key in (self.event_id, self.operation_id, self.invoice_id):
            if not isinstance(key, str) or not key.strip():
                raise ValueError("expected non-empty string IDs")
        if self.kind not in ("payment", "refund"):
            raise ValueError("unknown operation kind")
        if type(self.cents) is not int or not 0 < self.cents < 2**63:
            raise ValueError("expected positive integer cents within signed 64 bits")

    @property
    def delta_cents(self) -> int:
        return self.cents if self.kind == "payment" else -self.cents


@dataclass(frozen=True)
class Claim:
    operation_id: str
    invoice_id: str
    delta_cents: int
    attempt: int
    token: str


class Ledger:
    """One account and currency per database. Each call owns its connection."""

    def __init__(self, path: str | PathLike, *, clock: Callable[[], float] = time.time):
        self.path = fspath(path)
        if self.path in ("", ":memory:"):
            raise ValueError("a persistent SQLite file is required")
        self.clock = clock
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def _transaction(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            if write:
                # Serialize read/decide/write sequences across processes.
                db.execute("BEGIN IMMEDIATE")
            yield db

    def ingest(self, event: Event) -> Literal["applied", "redelivered", "duplicate"]:
        op = event.operation_id
        delta = event.delta_cents
        with self._transaction() as db:
            known = db.execute(
                "SELECT operation_id FROM inbox WHERE event_id = ?", (event.event_id,)
            ).fetchone()
            if known and known != (op,):
                raise Conflict("event ID changed operation")

            previous = db.execute(
                "SELECT invoice_id, delta_cents FROM operations WHERE operation_id = ?",
                (op,),
            ).fetchone()
            if previous and previous != (event.invoice_id, delta):
                raise Conflict("operation ID changed invoice or amount")
            if known:
                return "redelivered"

            if not previous:
                db.execute(
                    "INSERT INTO operations VALUES (?, ?, ?)", (op, event.invoice_id, delta)
                )
                db.execute(
                    """INSERT INTO balances VALUES (?, ?)
                       ON CONFLICT(invoice_id) DO UPDATE
                       SET net_cents = net_cents + excluded.net_cents""",
                    (event.invoice_id, delta),
                )
                db.execute(
                    "INSERT INTO outbox(operation_id, due) VALUES (?, ?)", (op, self.clock())
                )

            # Remember even a new event that repeats an existing operation.
            db.execute("INSERT INTO inbox VALUES (?, ?)", (event.event_id, op))
            return "duplicate" if previous else "applied"

    def balance(self, invoice_id: str) -> int:
        with self._transaction(write=False) as db:
            row = db.execute(
                "SELECT net_cents FROM balances WHERE invoice_id = ?", (invoice_id,)
            ).fetchone()
            return row[0] if row else 0

    def claim(self, lease_seconds: int = 30) -> Claim | None:
        if type(lease_seconds) is not int or lease_seconds <= 0:
            raise ValueError("lease must last a positive number of seconds")
        with self._transaction() as db:
            now = self.clock()
            row = db.execute(
                """SELECT operation_id, invoice_id, delta_cents, attempt
                   FROM outbox JOIN operations USING(operation_id)
                   WHERE delivered IS NULL AND due <= ?
                   ORDER BY due, operation_id LIMIT 1""",
                (now,),
            ).fetchone()
            if row is None:
                return None
            op, invoice, delta, attempt = row
            token = uuid.uuid4().hex
            db.execute(
                """UPDATE outbox SET token = ?, due = ?, attempt = attempt + 1
                   WHERE operation_id = ?""",
                (token, now + lease_seconds, op),
            )
            return Claim(op, invoice, delta, attempt + 1, token)

    def ack(self, claim: Claim) -> bool:
        return self._finish(claim, success=True)

    def retry(self, claim: Claim) -> bool:
        return self._finish(claim, success=False)

    def _finish(self, claim: Claim, *, success: bool) -> bool:
        with self._transaction() as db:
            now = self.clock()
            # Bound the exponent even if a worker has retried for days.
            delay = 0 if success else min(300, 2 ** min(claim.attempt - 1, 9))
            updated = db.execute(
                """UPDATE outbox SET token = NULL, delivered = ?, due = ?
                   WHERE operation_id = ? AND token = ? AND due > ? AND delivered IS NULL""",
                (now if success else None, now + delay, claim.operation_id, claim.token, now),
            )
            return updated.rowcount == 1
