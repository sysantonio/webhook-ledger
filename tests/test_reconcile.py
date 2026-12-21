import json
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from webhook_ledger.__main__ import main

ROOT = Path(__file__).resolve().parents[1]
HEADER = "operation_id,amount_cents,currency\n"


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.provider = Path(folder.name, "sensitive-client-export.csv")
        self.internal = Path(folder.name, "internal.csv")
        for path in (self.provider, self.internal):
            path.write_text(HEADER + "op1,700,EUR\n", encoding="utf-8")

    def run_check(self, *args, expected=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["reconcile", str(self.provider), str(self.internal), *args])
        self.assertEqual(code, expected, err.getvalue())
        if expected == 2:
            self.assertEqual(out.getvalue(), "")
            self.assertIn("reconcile:", err.getvalue())
            self.assertNotIn("sensitive-client", err.getvalue())
            return err.getvalue()
        self.assertEqual(err.getvalue(), "")
        return out.getvalue()

    def test_clean_exports_ignore_order_and_plus_sign(self):
        self.provider.write_text(HEADER + "charge,+705,USD\nrefund,-99,USD\n")
        self.internal.write_text(HEADER + "refund,-99,USD\ncharge,705,USD\n")
        self.assertEqual(json.loads(self.run_check("--json")), {
            "provider_rows": 2, "internal_rows": 2, "matched": 2, "differences": [],
        })

    def test_cli_example_identifies_each_problem(self):
        result = subprocess.run(
            [sys.executable, "-m", "webhook_ledger", "reconcile",
             "examples/provider.csv", "examples/internal.csv", "--json"],
            cwd=ROOT, text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["matched"], 2)
        self.assertEqual([row["reasons"] for row in report["differences"]], [
            ["missing_internal"], ["duplicate_provider"], ["conflict_internal"],
            ["currency_mismatch"], ["missing_provider"], ["amount_mismatch"],
        ])

    def test_distinct_mappings_bom_quoted_fields_and_private_columns(self):
        self.provider.write_text(
            '\ufeffNote;Gross;Transaction;Currency\r\n"private;note";700;op1;EUR\r\n',
            encoding="utf-8",
            newline="",  # Preserve explicit CRLF on Windows as well as POSIX.
        )
        self.internal.write_text("ref\tccy\tnet\nop1\tUSD\t601\n")
        args = [
            "--provider-columns", "Transaction,Gross,Currency", "--provider-delimiter", "semicolon",
            "--internal-columns", "ref,net,ccy", "--internal-delimiter", "tab",
        ]
        report = self.run_check(*args, "--json", expected=1)
        self.assertEqual(json.loads(report)["differences"], [{
            "operation_id": "op1", "provider_rows": 1, "internal_rows": 1,
            "reasons": ["amount_mismatch", "currency_mismatch"],
        }])
        text = self.run_check(*args, expected=1)
        self.assertIn("op1", text)
        for value in ("private", "EUR", "USD", "700", "601"):
            self.assertNotIn(value, report + text)

    def test_conflicting_repeats_never_pick_a_winner(self):
        rows = ["op1,700,EUR\n", "op1,500,EUR\n", "op1,500,EUR\n"]
        self.internal.write_text(HEADER + "op1,700,USD\n" * 2)
        for ordered in (rows, list(reversed(rows))):
            self.provider.write_text(HEADER + "".join(ordered))
            difference = json.loads(self.run_check("--json", expected=1))["differences"][0]
            self.assertEqual(difference["reasons"], ["conflict_provider", "duplicate_internal"])
            self.assertEqual(difference["provider_rows"], 3)

    def test_same_duplicates_on_both_sides_are_still_exceptions(self):
        for path in (self.provider, self.internal):
            path.write_text(HEADER + "op1,700,EUR\n" * 2)
        result = json.loads(self.run_check("--json", expected=1))
        self.assertEqual(result["matched"], 0)
        self.assertEqual(result["differences"][0]["reasons"],
                         ["duplicate_provider", "duplicate_internal"])

    def test_header_only_export_reports_absent_keys(self):
        self.provider.write_text(HEADER)
        result = self.run_check(expected=1)
        self.assertIn("missing provider", result)
        self.internal.write_text(HEADER)
        self.assertIn("IDs to review 0", self.run_check())

    def test_rejects_ambiguous_headers_and_column_mapping(self):
        for header in ["", "x,y,z", "operation_id,amount_cents,currency,currency", HEADER.strip() + ","]:
            with self.subTest(header=header):
                self.provider.write_text(header)
                self.run_check(expected=2)
        self.provider.write_text(HEADER)
        for spec in ("a,b", "a,a,c", ",b,c", "a,b,c,d"):
            self.run_check("--provider-columns", spec, expected=2)

    def test_rejects_ambiguous_values_and_returns_no_partial_output(self):
        for bad in [
            "secret-key,1.00,EUR", "secret-key,0,EUR", "secret-key,01,EUR",
            "secret-key,9223372036854775808,EUR", "secret-key,10,eur",
            "secret-key,10,EUR,extra", "secret-key,10", "secret-key,10,",
            "secret-key, 10,EUR", ",1,GBP", "secret-key\x1b,10,EUR", '"secret-key,10,EUR',
        ]:
            with self.subTest(bad=bad):
                self.internal.write_text(HEADER + "valid,20,USD\n" + bad + "\n")
                error = self.run_check("--json", expected=2)
                self.assertIn("internal line 3", error)
                self.assertNotIn("secret-key", error)

    def test_missing_and_non_utf8_files_fail_without_paths(self):
        self.provider.unlink()
        self.assertIn("provider", self.run_check(expected=2))
        self.provider.write_bytes(b"\xff")
        self.assertIn("UTF-8", self.run_check(expected=2))

    @unittest.skipUnless(Path("/dev/full").exists(), "requires a full-device test sink")
    def test_failed_write_preserves_error_exit(self):
        with Path("/dev/full").open("wb") as full:
            result = subprocess.run(
                [sys.executable, "-m", "webhook_ledger", "reconcile",
                 str(self.provider), str(self.internal)],
                cwd=ROOT, stdout=full, stderr=subprocess.PIPE,
            )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(b"could not write report", result.stderr)

    def test_spanish_store_matches_integer_cents_including_negative_cent(self):
        self.provider.write_text(
            "Referencia;Importe;Divisa\nch_1;125,00;eur\nre_1;-0,01;eUr\nsmall;+0,5;EUR\n"
        )
        self.internal.write_text(HEADER + "ch_1,12500,EUR\nre_1,-1,EUR\nsmall,50,EUR\n")
        report = self.run_check(
            "--provider-columns", "Referencia,Importe,Divisa",
            "--provider-format", "decimal-comma", "--provider-delimiter", "semicolon", "--json",
        )
        self.assertEqual(json.loads(report)["matched"], 3)

    def test_independent_decimal_formats_preserve_full_integer_precision(self):
        self.provider.write_text(HEADER + 'big,"92233720368547758,07",usd\nsmall,"12,50",eur\n')
        self.internal.write_text(HEADER + "big,92233720368547758.07,USD\nsmall,12.5,EUR\n")
        args = ["--provider-format", "decimal-comma", "--internal-format", "decimal-point"]
        self.assertIn("Matched IDs 2", self.run_check(*args))
        self.internal.write_text(HEADER + "big,92233720368547758.06,USD\nsmall,12.5,EUR\n")
        self.assertIn("amount mismatch", self.run_check(*args, expected=1))

    def test_decimal_modes_reject_ambiguous_or_overprecise_input(self):
        for mode, cases in [
            ("decimal-point", ["12", ".50", "12.", "1,000.00", "1.000", "1,99", "12.345",
                               "0.00", "92233720368547758.08", "01.50", "1.0e2", "1. 0"]),
            ("decimal-comma", ["12", "12.34", "1.000,00", "1,000", "1,2,3", "-0,00"]),
        ]:
            for raw in cases:
                with self.subTest(mode=mode, raw=raw):
                    self.internal.write_text(HEADER + f'op1,"{raw}",EUR\n')
                    error = self.run_check("--internal-format", mode, expected=2)
                    self.assertIn("internal line 2", error)
