# Reconcile two payment exports

Use the provider's operation ID to check yesterday's completed payments and
refunds against your own records. Choose the same merchant account, cutoff,
time zone, transaction statuses and gross or net basis on both sides. Include
a separate row and stable ID for each partial refund. An invoice ID alone
cannot distinguish two refunds.

## Run locally

From the checkout with Python 3.11 or newer, run the synthetic pair.

```sh
python3 -m webhook_ledger reconcile examples/provider.csv examples/internal.csv
```

The sample deliberately returns **1**. Eight rows on each side conceal six
discrepancies, including a refund recorded as positive.

```text
Provider rows 8 | Internal rows 8 | Matched IDs 2 | IDs to review 6
ch_1002  missing internal  (provider 1, internal 0)
ch_1003  duplicate provider  (provider 2, internal 1)
ch_1004  conflict internal  (provider 1, internal 2)
ch_1005  currency mismatch  (provider 1, internal 1)
ch_1006  missing provider  (provider 0, internal 1)
re_1004a  amount mismatch  (provider 1, internal 1)
```

For a console command, install inside an environment with pip, setuptools
65+ and wheel already available. The module command above needs none of them.

```sh
python3 -m pip install --no-index --no-build-isolation --no-deps .
webhook-ledger reconcile provider.csv internal.csv --json
```

## Prepare input

Save each file as UTF-8 CSV, optionally with a BOM. Include one header with
unique, nonempty names and the same field count on every subsequent row.
Quoted CSV fields are supported. Additional columns are ignored. Blank rows
are invalid. A header alone means zero operations.

```csv
operation_id,amount_cents,currency
ch_1001,12500,EUR
re_1001a,-2500,EUR
```

| Field | Required form |
| --- | --- |
| `operation_id` | Case-sensitive string of 1–128 ASCII characters. Start with a letter or digit. Remaining characters may also include `_ . / : @ -`. Leading zeroes are significant. |
| `amount_cents` | Positive payment or negative refund. Optional sign and decimal digits, no spaces, leading zeroes, fractions or separators. Magnitude from 1 to 9223372036854775807. |
| `currency` | Three uppercase ASCII letters, compared exactly. Currency membership and decimal scales are not validated. This default applies in `cents` mode. |

Map different headers explicitly in **ID, amount, currency** order. Each
mapping uses commas even if the input uses semicolons. Column names match
exactly and cannot contain commas in a mapping. Supported delimiters are
`comma` (default), `semicolon` and `tab`, independently per file.

```sh
python3 -m webhook_ledger reconcile provider.csv internal.csv \
  --provider-columns 'Transaction ID,Gross cents,ISO' --provider-delimiter semicolon \
  --internal-columns 'reference,delta_cents,ccy' --internal-delimiter tab --json
```

## Import decimal amounts

Choose `--provider-format` and `--internal-format` separately. Each defaults to
`cents`. Use `decimal-comma` for `12,50` or `decimal-point` for `12.50`.
Both represent 1250 cents. For example, a Spanish shop might export this file.

```csv
Referencia;Importe;Divisa
ch_1001;125,00;eur
re_1001a;-25,00;eur
```

Compare it with the two canonical rows above using the following command.

```sh
python3 -m webhook_ledger reconcile tienda.csv internal.csv \
  --provider-columns Referencia,Importe,Divisa \
  --provider-format decimal-comma --provider-delimiter semicolon
```

If a comma is also the CSV separator, quote the amount as `"12,50"`.
Decimal modes require an integer part, the selected decimal mark and one or
two fractional digits. Requiring the mark prevents reading `1250` cents as
1250 euros by mistake. Values such as `-0,01` and `12.5` convert exactly to
−1 and 1250 cents under the corresponding formats. Conversion uses integer
arithmetic. Grouping separators, currency symbols, excess precision, zero
and out-of-range amounts fail validation. Only decimal modes accept
lowercase ASCII currency letters, normalizing them to uppercase. Use these
formats only when a whole unit equals 100 cents.

## Automate and investigate

| Exit | Meaning | Next step |
| --- | --- | --- |
| 0 | Every ID occurs exactly once on both sides with matching values | Check the row counts too. Two empty exports can agree. |
| 1 | Valid inputs with differences | Review the returned operation IDs. |
| 2 | Invalid arguments, malformed input or an I/O failure | Discard any output and inspect stderr. |

With `--json`, stdout contains one object with `provider_rows`, `internal_rows`,
`matched` (clean IDs) and `differences`. Each flagged ID appears once in sorted
order. For example, the sign reversal above produces this entry.

```json
{"operation_id":"re_1004a","provider_rows":1,"internal_rows":1,"reasons":["amount_mismatch"]}
```

- `missing_internal` or `missing_provider` indicates which export lacks the ID.
  Check settlement delays, cutoff and filters before investigating lost events.
- `duplicate_provider` or `duplicate_internal` means repeated rows agree on
  amount and currency. Check export joins and delivery history.
- `conflict_provider` or `conflict_internal` means one ID has different values
  within a source. Resolve that ambiguity first. Cross-source value comparison
  is skipped for that ID, so reordering rows cannot change the decision.
- `amount_mismatch` and `currency_mismatch` can occur together. Inspect signs,
  fees, units and currency conversion in the source records.

The command opens the exports read-only, never contacts a provider and writes
no ledger entries. It reports IDs, counts and reasons only. Keep real exports
and reports outside the repository and protect the IDs as sensitive data.
A discrepancy alone cannot establish whether a payment should be retried.

Memory scales with distinct operation IDs. Sorting those IDs costs
O(n log n). Python's CSV field size limit applies even to ignored columns.
