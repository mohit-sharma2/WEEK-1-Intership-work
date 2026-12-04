"""Unit and integration tests for the logistics data cleaning pipeline."""

from __future__ import annotations

import csv
import sys
import tempfile
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from logistics_cleaner import (  # noqa: E402
    clean_bts_dataset,
    clean_cell_whitespace,
    clean_scms_dataset,
    deduplicate_rows,
    parse_heterogeneous_date,
    parse_logistics_numeric,
)


class TestLogisticsCleanerPrimitives(unittest.TestCase):
    """Verify unit-level cleaning, coercion, and deduplication primitives."""

    def test_clean_cell_whitespace_and_null_tokens(self) -> None:
        self.assertEqual(clean_cell_whitespace("  Nigeria "), ("Nigeria", True))
        self.assertEqual(clean_cell_whitespace("N/A"), ("", True))
        self.assertEqual(clean_cell_whitespace("null"), ("", True))
        self.assertEqual(clean_cell_whitespace("Air"), ("Air", False))

    def test_parse_heterogeneous_date_formats_and_sentinels(self) -> None:
        self.assertEqual(parse_heterogeneous_date("14-Oct-13"), ("2013-10-14", "iso_valid"))
        self.assertEqual(parse_heterogeneous_date("2024-09-01T00:00:00.000"), ("2024-09-01", "iso_valid"))
        self.assertEqual(parse_heterogeneous_date("03/15/2023"), ("2023-03-15", "iso_valid"))
        self.assertEqual(parse_heterogeneous_date("Jan 2023"), ("2023-01-01", "iso_valid"))
        self.assertEqual(parse_heterogeneous_date("Pre-PQ Process"), ("", "sentinel"))
        self.assertEqual(parse_heterogeneous_date("Date Not Captured"), ("", "sentinel"))
        self.assertEqual(parse_heterogeneous_date(""), ("", "missing"))

    def test_parse_logistics_numeric_sentinels(self) -> None:
        self.assertEqual(
            parse_logistics_numeric("See DN-1234 (ID#:10005)", "Freight"),
            (0.0, "Bundled_ASN_Ref", False),
        )
        self.assertEqual(
            parse_logistics_numeric("Freight Included in Commodity Cost", "Freight"),
            (0.0, "Included_In_Commodity_Cost", False),
        )
        self.assertEqual(
            parse_logistics_numeric("Weight Captured Separately", "Weight"),
            (None, "Captured_Separately", False),
        )
        self.assertEqual(
            parse_logistics_numeric("$1,250.50", "Freight"),
            (1250.5, "Valid_Numeric", True),
        )
        self.assertEqual(
            parse_logistics_numeric("-42", "CrossingValue"),
            (None, "Negative_Anomaly", False),
        )

    def test_deduplicate_rows_prefers_richest_record(self) -> None:
        cols = ["ID", "Country", "Freight"]
        rows = [
            {"ID": "1", "Country": "Kenya", "Freight": ""},
            {"ID": "1", "Country": "Kenya", "Freight": "500.0"},
            {"ID": "1", "Country": "Kenya", "Freight": "500.0"},  # exact dupe
        ]
        deduped, exact_rm, key_rm = deduplicate_rows(rows, cols, ["ID"])
        self.assertEqual(exact_rm, 1)
        self.assertEqual(key_rm, 1)
        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0]["Freight"], "500.0")


class TestEndToEndPipelines(unittest.TestCase):
    """Integration checks on generated benchmark datasets and idempotency."""

    def test_scms_cleaned_output_invariants(self) -> None:
        root = Path(__file__).resolve().parent.parent
        raw_path = root / "data" / "raw" / "scms_logistics_raw.csv"
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / "scms_out.csv"
            audit = clean_scms_dataset(raw_path, out_path)
            self.assertEqual(audit.cleaned_rows, 1200)
            self.assertEqual(audit.exact_duplicates_removed, 35)
            self.assertEqual(audit.composite_key_duplicates_removed, 15)

            with out_path.open("r", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 1200)
            for row in rows:
                # No leading/trailing whitespace in categorical fields
                self.assertEqual(row["Shipment Mode"], row["Shipment Mode"].strip())
                # Freight and Weight are always valid non-negative floats after cleaning
                self.assertGreaterEqual(float(row["Freight Cost (USD)"]), 0.0)
                self.assertGreaterEqual(float(row["Weight (Kilograms)"]), 0.0)

    def test_bts_cleaned_output_invariants(self) -> None:
        root = Path(__file__).resolve().parent.parent
        raw_path = root / "data" / "raw" / "border_crossing_raw.csv"
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / "bts_out.csv"
            audit = clean_bts_dataset(raw_path, out_path)
            self.assertGreater(audit.cleaned_rows, 0)
            with out_path.open("r", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            seen_keys = set()
            for row in rows:
                self.assertEqual(len(row["Port Code"]), 4)
                self.assertGreaterEqual(int(row["Value"]), 0)
                lat = float(row["Latitude"])
                lon = float(row["Longitude"])
                self.assertTrue(-90.0 <= lat <= 90.0)
                self.assertTrue(-180.0 <= lon <= 180.0)
                self.assertTrue(row["Point"].startswith("POINT ("))
                key = (row["Port Code"], row["Date"], row["Measure"])
                self.assertNotIn(key, seen_keys)
                seen_keys.add(key)


if __name__ == "__main__":
    unittest.main(verbosity=2)

