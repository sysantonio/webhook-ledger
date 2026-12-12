"""Read-only comparison of normalized provider and internal operation exports."""

import csv
import json
import re
import sys
from argparse import Namespace
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

FORMATS = ("cents", "decimal-point", "decimal-comma")
DEFAULT_COLUMNS = "operation_id,amount_cents,currency"
DELIMITERS = {"comma": ",", "semicolon": ";", "tab": "\t"}


class InputError(ValueError):
    """Safe to display without copying financial records or paths to logs."""


@dataclass
class Operation:
    amount: int
    currency: str
    rows: int = 1
    conflict: bool = False

    def observe(self, amount: int, currency: str) -> None:
        self.rows += 1
        if (amount, currency) != (self.amount, self.currency):
            self.conflict = True


def parse_cents(raw: str, amount_format: str, where: str) -> int:
    """Convert explicit units exactly, including negative values smaller than one."""
    if amount_format == "cents":
        if not re.fullmatch(r"[+-]?[1-9][0-9]{0,18}", raw):
            raise InputError(f"{where}: expected nonzero signed integer amount_cents")
        cents = int(raw)
    else:
        separator = "." if amount_format == "decimal-point" else ","
        whole, _, fraction = raw.partition(separator)
        if not (re.fullmatch(r"[+-]?(0|[1-9][0-9]{0,16})", whole)
                and re.fullmatch(r"[0-9]{1,2}", fraction)):
            raise InputError(f"{where}: expected {amount_format} with 1 or 2 fractional digits")
        cents = int(whole + fraction.ljust(2, "0"))
    if not 1 <= abs(cents) <= 2**63 - 1:
        raise InputError(f"{where}: amount must be nonzero and fit the supported range")
    return cents


def load_export(
    path: Path, side: str, columns: str = DEFAULT_COLUMNS, delimiter: str = ",",
    amount_format: str = "cents",
) -> dict[str, Operation]:
    if amount_format not in FORMATS:
        raise InputError(f"{side}: unsupported amount format")
    names = columns.split(",")
    if len(names) != 3 or len(set(names)) != 3 or not all(name.strip() for name in names):
        raise InputError(f"{side}: map three distinct columns in ID,amount,currency order")

    operations: dict[str, Operation] = {}
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, delimiter=delimiter, strict=True)
            header = next(reader, [])
            if not header or any(not h.strip() for h in header) or len(set(header)) != len(header):
                raise InputError(f"{side}: expected a header with distinct, nonempty names")
            for field, name in zip(DEFAULT_COLUMNS.split(","), names):
                if name not in header:
                    raise InputError(f"{side}: missing {field} column, check --{side}-columns")
            positions = [header.index(name) for name in names]
            for row in reader:
                where = f"{side} line {reader.line_num}"
                if len(row) != len(header):
                    raise InputError(f"{where}: column count differs from header")
                key, raw, currency = (row[i] for i in positions)
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:@-]{0,127}", key):
                    raise InputError(f"{where}: invalid operation_id")
                cents = parse_cents(raw, amount_format, where)
                if amount_format != "cents" and currency.isascii():
                    currency = currency.upper()
                if not re.fullmatch(r"[A-Z]{3}", currency):
                    raise InputError(f"{where}: expected three uppercase currency letters")
                if key in operations:
                    operations[key].observe(cents, currency)
                else:
                    operations[key] = Operation(cents, currency)
    except UnicodeError:
        raise InputError(f"{side}: export must be UTF-8") from None
    except csv.Error:
        raise InputError(f"{side} line {reader.line_num}: invalid CSV or oversized field") from None
    except OSError as exc:
        raise InputError(f"{side}: could not read export ({type(exc).__name__})") from None
    return operations


def compare(provider: dict[str, Operation], internal: dict[str, Operation]) -> dict:
    differences = []
    keys = provider.keys() | internal.keys()
    for key in sorted(keys):
        left, right = provider.get(key), internal.get(key)
        reasons = []
        for side, op in (("provider", left), ("internal", right)):
            if op is None:
                reasons.append(f"missing_{side}")
            elif op.conflict:
                reasons.append(f"conflict_{side}")
            elif op.rows > 1:
                reasons.append(f"duplicate_{side}")

        # Comparing arbitrary representatives of a conflict would depend on CSV order.
        if left and right and not (left.conflict or right.conflict):
            if left.amount != right.amount:
                reasons.append("amount_mismatch")
            if left.currency != right.currency:
                reasons.append("currency_mismatch")
        if reasons:
            differences.append({
                "operation_id": key,
                "reasons": reasons,
                "provider_rows": left.rows if left else 0,
                "internal_rows": right.rows if right else 0,
            })
    return {
        "provider_rows": sum(op.rows for op in provider.values()),
        "internal_rows": sum(op.rows for op in internal.values()),
        "matched": len(keys) - len(differences),
        "differences": differences,
    }


def render(report: dict) -> str:
    lines = [
        f"Provider rows {report['provider_rows']} | Internal rows {report['internal_rows']} | "
        f"Matched IDs {report['matched']} | IDs to review {len(report['differences'])}"
    ]
    for item in report["differences"]:
        labels = ", ".join(reason.replace("_", " ") for reason in item["reasons"])
        lines.append(
            f"{item['operation_id']}  {labels}  "
            f"(provider {item['provider_rows']}, internal {item['internal_rows']})"
        )
    return "\n".join(lines)


def run(args: Namespace) -> int:
    def read(side: str) -> dict[str, Operation]:
        return load_export(
            getattr(args, side), side, getattr(args, side + "_columns"),
            DELIMITERS[getattr(args, side + "_delimiter")], getattr(args, side + "_format"),
        )

    try:
        report = compare(read("provider"), read("internal"))
        print(json.dumps(report, sort_keys=True) if args.json else render(report))
        sys.stdout.flush()
    except InputError as exc:
        print(f"reconcile: {exc}", file=sys.stderr)
        return 2
    except OSError:
        # Prevent a second flush at interpreter shutdown from overriding exit 2.
        with suppress(OSError):
            sys.stdout.close()
        print("reconcile: could not write report", file=sys.stderr)
        return 2
    return 1 if report["differences"] else 0
