import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from itertools import permutations
from pathlib import Path
from threading import Barrier

from webhook_ledger import Conflict, Event, Ledger
from webhook_ledger.__main__ import deliver


class LedgerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "ledger.db"
        self.now = 1000
        self.ledger = Ledger(self.path, clock=lambda: self.now)
        self.sale = Event("e1", "sale", "invoice", "payment", 12500)

    def test_operation_and_delivery_have_different_keys(self):
        self.assertEqual(self.ledger.ingest(self.sale), "applied")
        self.assertEqual(self.ledger.ingest(self.sale), "redelivered")
        alias = replace(self.sale, event_id="e2")
        self.assertEqual(self.ledger.ingest(alias), "duplicate")
        self.assertEqual(self.ledger.ingest(alias), "redelivered")
        with self.assertRaises(Conflict):
            self.ledger.ingest(replace(alias, operation_id="second-sale"))
        self.assertEqual(self.ledger.balance("invoice"), 12500)
        self.assertEqual(self.ledger.claim().operation_id, "sale")
        self.assertIsNone(self.ledger.claim())

    def test_conflict_does_not_consume_new_id(self):
        self.ledger.ingest(self.sale)
        for change in ({"invoice_id": "elsewhere"}, {"kind": "refund"}, {"cents": 9}):
            with self.assertRaises(Conflict):
                self.ledger.ingest(replace(self.sale, event_id="e2", **change))
        self.assertEqual(self.ledger.ingest(replace(self.sale, event_id="e2")), "duplicate")
        self.assertEqual(self.ledger.balance("elsewhere"), 0)

    def test_all_arrival_orders_converge(self):
        refund = Event("e2", "refund", "invoice", "refund", 2500)
        alias = replace(self.sale, event_id="e3")
        for index, order in enumerate(permutations([self.sale, refund, alias])):
            with self.subTest(order=order):
                ledger = Ledger(self.path.with_suffix(f".{index}"))
                for event in order:
                    ledger.ingest(event)
                self.assertEqual(ledger.balance("invoice"), 10000)
                self.assertEqual({ledger.claim().delta_cents for _ in range(2)}, {-2500, 12500})
                self.assertIsNone(ledger.claim())

    def test_rejects_invalid_inputs(self):
        for value in (True, 1.1, "50", 0, -1, 2**63):
            with self.subTest(cents=value), self.assertRaises(ValueError):
                replace(self.sale, cents=value)
        for change in ({"invoice_id": " "}, {"event_id": None}, {"kind": "debit"}):
            with self.assertRaises(ValueError):
                replace(self.sale, **change)
        with self.assertRaises(ValueError):
            self.ledger.claim(0)

    def test_balance_overflow_rolls_back_instead_of_rounding(self):
        self.ledger.ingest(replace(self.sale, cents=2**63 - 1))
        with self.assertRaises(sqlite3.IntegrityError):
            self.ledger.ingest(Event("e2", "extra", "invoice", "payment", 1))
        self.assertEqual(self.ledger.balance("invoice"), 2**63 - 1)
        self.assertEqual(self.ledger.claim().operation_id, "sale")
        self.assertIsNone(self.ledger.claim())

    def test_fault_on_last_insert_rolls_back_entire_transaction(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TRIGGER failure BEFORE INSERT ON inbox
                          BEGIN SELECT RAISE(ABORT, 'injected failure'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "injected failure"):
                self.ledger.ingest(self.sale)
            for table in ("operations", "balances", "outbox", "inbox"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone(), (0,))
            db.execute("DROP TRIGGER failure")
        self.assertEqual(self.ledger.ingest(self.sale), "applied")

    def test_racing_deliveries_and_workers(self):
        workers = 8
        barrier = Barrier(workers)

        def ingest(index):
            barrier.wait(timeout=10)
            return self.ledger.ingest(replace(self.sale, event_id=str(index)))

        def claim(_):
            barrier.wait(timeout=10)
            return self.ledger.claim()

        with ThreadPoolExecutor(workers) as pool:
            outcomes = list(pool.map(ingest, range(workers)))
            self.assertEqual(outcomes.count("applied"), 1)
            self.assertEqual(outcomes.count("duplicate"), workers - 1)
            self.assertEqual(self.ledger.balance("invoice"), 12500)
            leases = list(pool.map(claim, range(workers)))
            self.assertEqual(leases.count(None), workers - 1)

    def test_concurrent_conflicting_events_have_one_winner(self):
        barrier = Barrier(2)

        def ingest(amount):
            barrier.wait(timeout=10)
            try:
                self.ledger.ingest(replace(self.sale, cents=amount))
                return amount
            except Conflict:
                return 0

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(ingest, [100, 200]))
        self.assertEqual(results.count(0), 1)
        self.assertEqual(self.ledger.balance("invoice"), sum(results))

    def test_retry_backoff_is_capped_and_invalidates_ownership(self):
        self.ledger.ingest(self.sale)
        for delay in (1, 2, 4, 8, 16, 32, 64, 128, 256, 300, 300):
            claim = self.ledger.claim()
            self.assertTrue(self.ledger.retry(claim))
            self.assertFalse(self.ledger.ack(claim))
            self.now += delay - 1
            self.assertIsNone(self.ledger.claim())
            self.now += 1
        self.assertTrue(self.ledger.ack(self.ledger.claim()))

    def test_expired_worker_cannot_override_new_owner(self):
        self.ledger.ingest(self.sale)
        old = self.ledger.claim(lease_seconds=10)
        self.now += 10
        self.assertFalse(self.ledger.ack(old))
        current = self.ledger.claim()
        self.assertNotEqual(old.token, current.token)
        self.assertFalse(self.ledger.retry(old))
        self.assertFalse(self.ledger.ack(old))
        self.assertTrue(self.ledger.ack(current))
        self.assertFalse(self.ledger.ack(current))

    def test_worker_dies_after_receiver_commit(self):
        self.ledger.ingest(self.sale)
        receiver = self.path.with_name("sink.db")
        program = """
import os, sys
from pathlib import Path
from webhook_ledger import Ledger
from webhook_ledger.__main__ import deliver
claim = Ledger(sys.argv[1], clock=lambda: 1000).claim()
deliver(Path(sys.argv[2]), claim)
os._exit(42)
"""
        worker = subprocess.run(
            [sys.executable, "-c", program, str(self.path), str(receiver)], timeout=15
        )
        self.assertEqual(worker.returncode, 42)
        self.assertIsNone(self.ledger.claim())
        self.now += 30
        replay = self.ledger.claim()
        self.assertEqual(replay.attempt, 2)
        self.assertFalse(deliver(receiver, replay))
        self.assertTrue(self.ledger.ack(replay))
        self.now += 3600
        self.assertIsNone(self.ledger.claim())
        with closing(sqlite3.connect(receiver)) as db:
            receipts = db.execute("SELECT * FROM receipts").fetchall()
            self.assertEqual(receipts, [("sale", "invoice", 12500)])
