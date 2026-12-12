# What survives a crash?

One database tracks one upstream account in one currency. The caller authenticates the payload and converts it to an immutable event. A provider's event ID identifies a notification. A business operation ID identifies **one** payment or **one** refund across notifications. Two partial refunds need distinct operation IDs even if they have the same amount.

## The write boundary

Every writer takes SQLite's write lock with `BEGIN IMMEDIATE` before checking any IDs. That makes the deduplication decision and subsequent writes one serialized operation, even with separate connections. Only acknowledge an incoming webhook after `ingest` commits.

| Incoming IDs | Effect | Result |
| --- | --- | --- |
| New event, new operation | Record both IDs, add signed cents to the invoice and enqueue one delivery | `applied` |
| Known event, matching data | Leave all tables unchanged | `redelivered` |
| New event, matching operation | Remember the extra event ID only | `duplicate` |
| Event remapped or operation data changed | Roll back the transaction | `Conflict` |

The projection must equal the sum of signed operations per invoice. Each refund is a negative delta, so an early refund can produce a temporarily negative balance. Deltas commute as long as all intermediate totals fit in signed 64-bit integers. A database constraint rejects SQLite's promotion of an overflowing balance to a floating-point value.

This is a projection of accepted events. It cannot decide whether a refund should be authorized or whether a provider omitted an event. The caller must investigate conflicting IDs.

## Delivery across two databases

`claim()` commits a random token, an attempt counter and a deadline before returning. The worker can then contact a receiver without holding a database lock. Each delivery carries the **operation ID** as its idempotency key. The token belongs to a single attempt and stays on the sender side.

| Worker stops | What happens next |
| --- | --- |
| Before inbox commit | SQLite rolls back. The sender must redeliver. |
| After inbox commit, before the incoming HTTP response | The event ID absorbs the retry. |
| After claiming, before delivery | Another worker can reclaim the row when its lease expires. |
| After the receiver commits, before the worker calls `ack` | A second delivery is possible. The receiver must deduplicate atomically with its own effect. |
| After `ack` commits | Future claims skip this row. |

Both `ack` and `retry` require the current token and an unexpired lease. A false result means the worker lost ownership. Neither function can cancel an external request already in flight. Explicit retries wait 1, 2, 4, … seconds up to 300 seconds. A crash leaves the lease to expire. Attempts continue as long as a worker polls.

The [offline receiver](../webhook_ledger/__main__.py) uses a unique operation ID on the receipt itself. The [crash test](../tests/test_ledger.py) runs delivery in a separate process, exits after the receipt commits, advances a controlled clock, and checks that replay leaves one receipt.

## Operational limits

- Use a local database file. A single writer trades throughput for a small, inspectable transaction boundary. Lock contention can raise an error after 10 seconds. Callers must handle transient database errors.
- Leases use a shared wall clock. Large clock adjustments may postpone or accelerate recovery. Choose a lease longer than expected delivery latency.
- The example retains all IDs and delivered rows indefinitely. Deleting deduplication keys reopens the replay window. A deployment would need an explicit retention horizon and a policy for persistent delivery failures.
- This package starts after HTTP parsing and authentication. It provides no network server, provider adapter, reconciliation feed or real payment integration.
