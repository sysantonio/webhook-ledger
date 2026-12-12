# Webhook Ledger

**Find payments and refunds missing from your system.** Compare the CSV from a payment provider with your own export, then investigate the flagged operation IDs. Both files stay on your machine.

A companion SQLite library handles webhook retries and delivery recovery for applications that need to prevent duplicates at ingestion.

## Check two exports

Python 3.11+ with the standard library. Run from a checkout without installing packages.

```sh
git clone https://github.com/sysantonio/webhook-ledger.git
cd webhook-ledger
python3 -m webhook_ledger reconcile examples/provider.csv examples/internal.csv
```

The two [example files](examples) have eight rows each. Only two operations match cleanly.

```text
Provider rows 8 | Internal rows 8 | Matched IDs 2 | IDs to review 6
ch_1002  missing internal  (provider 1, internal 0)
ch_1003  duplicate provider  (provider 2, internal 1)
ch_1004  conflict internal  (provider 1, internal 2)
ch_1005  currency mismatch  (provider 1, internal 1)
ch_1006  missing provider  (provider 0, internal 1)
re_1004a  amount mismatch  (provider 1, internal 1)
```

Use the same account, time range and settlement filters on both sides. Match by a stable operation ID, with a distinct ID for each refund. The default CSV header is `operation_id,amount_cents,currency`. Refunds use negative amounts.

If a provider exports `Referencia;Importe;Divisa` with decimal commas and your application stores integer cents, map only the provider side.

```sh
python3 -m webhook_ledger reconcile provider.csv internal.csv \
  --provider-columns Referencia,Importe,Divisa \
  --provider-delimiter semicolon --provider-format decimal-comma --json
```

Exit code **0** means the exports agree, **1** flags differences and **2** reports an input or I/O error. The included example intentionally returns 1. The command never changes either file or sends a payment. Review mismatches before taking any action.

[CSV formats, automation and error handling](docs/reconcile.md) · [Reconciliation tests](tests/test_reconcile.py)

## Recover a webhook delivery

The receiver committed and the worker stopped before acknowledging success. A retry must use the original operation ID. Reproduce this failure with two temporary SQLite databases and a controlled clock.

```sh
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
