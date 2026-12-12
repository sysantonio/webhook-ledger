# Webhook Ledger

**The receiver committed. The worker died. Should the next worker send the message again?**

Yes, with the same operation ID. This small Python library lets you reproduce that failure with two independent SQLite databases, inspect the retry and verify the final balance.

## Run the failure

Python 3.11+ with SQLite. No packages, accounts or network access required.

```sh
git clone https://github.com/sysantonio/webhook-ledger.git
cd webhook-ledger
python3 -m webhook_ledger demo
python3 -m unittest discover -v
```

A refund arrives before its payment. The provider repeats the payment twice, then reuses an ID with a different amount. All amounts are synthetic and in integer cents.

```text
INBOX                                  NET CENTS
Refund arrives first   applied             -2500
Payment arrives        applied             10000
Same event ID          redelivered         10000
New ID, same sale      duplicate           10000
Changed amount         conflict            10000

OUTBOX
refund-1  delivered and acknowledged
sale-1    receiver committed, worker stopped before ACK
sale-1    attempt 2, duplicate ignored, stale ACK rejected
OK        2 unique receipts, both databases agree on 10000 cents
```

The demo uses temporary files and advances a controlled clock. The [recovery test](tests/test_ledger.py) goes a step further and terminates a separate process between the receiver's commit and the acknowledgement.

## Why three IDs?

| Identifier | Lifetime | Why it exists |
| --- | --- | --- |
| Event ID | One provider notification | Recognize a redelivery |
| Operation ID | One sale or refund | Fold distinct notifications into one effect on both sides |
| Claim token | One worker attempt | Stop an expired worker from acknowledging another worker's delivery |

```python
from webhook_ledger import Event, Ledger

ledger = Ledger("example.db")
event = Event("evt-1", "sale-1", "inv-7", "payment", 12500)
print(ledger.ingest(event))  # applied on a fresh database
print(ledger.ingest(event))  # redelivered
print(ledger.balance("inv-7"))  # 12500
```

[Ingestion](webhook_ledger/ledger.py) writes the inbox, operation, balance and outbox in one transaction. Workers claim pending rows and release the database lock before delivery. They call `ack` after success or `retry` on failure. A lost worker's lease expires.

**Delivery is at least once.** The [receiver](webhook_ledger/__main__.py) stores a unique operation ID atomically with its effect. Without that second boundary a retry could apply the sale twice.

## Scope

One provider account and currency per database. This is the persistence layer after webhook authentication. It does not charge cards or contact a payment provider. SQLite serializes writers and this example retains deduplication keys indefinitely.

[Failure matrix and trade-offs](docs/design.md) · [Concurrency, rollback and crash tests](tests/test_ledger.py)
