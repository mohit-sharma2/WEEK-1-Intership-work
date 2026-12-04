"""Data collection, resilient CSV ingestion, and exploratory profiling module.

Supports both remote Socrata/HTTP open-data fetching (with pagination and
exponential backoff) and local CSV ingestion with encoding auto-detection.
Generates a structured schema and data-quality profiling report prior to cleaning.
"""

from __future__ import annotations

import csv
import json
import logging
import re
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("logistics_ingest")

NULL_TOKENS = {"", "na", "n/a", "nan", "null", "none", "-", "--"}

DATE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("ISO-8601 (YYYY-MM-DD)", re.compile(r"^\d{4}-\d{2}-\d{2}(T.*)?$")),
    ("DD-Mon-YY", re.compile(r"^\d{1,2}-[A-Za-z]{3}-\d{2}$")),
    ("MM/DD/YYYY", re.compile(r"^\d{1,2}/\d{1,2}/\d{4}$")),
    ("YYYY/MM/DD", re.compile(r"^\d{4}/\d{1,2}/\d{1,2}$")),
    ("Mon YYYY", re.compile(r"^[A-Za-z]{3}\s+\d{4}$")),
]


@dataclass
class ColumnProfile:
    """Profiling metrics for a single dataset column."""

    name: str
    total_rows: int
    empty_or_null_count: int
    missing_pct: float
    unique_count: int
    leading_trailing_ws_count: int
    sample_values: list[str]
    detected_sentinels: dict[str, int]
    date_format_breakdown: dict[str, int]


@dataclass
class DatasetProfile:
    """Complete dataset-level preview and data quality diagnostics."""

    dataset_name: str
    source_path: str
    encoding_used: str
    row_count: int
    column_count: int
    columns: list[str]
    exact_duplicate_rows: int
    composite_key_columns: list[str]
    composite_key_duplicates: int
    preview_rows: list[dict[str, str]]
    column_profiles: list[ColumnProfile]


def fetch_socrata_csv_paginated(
    base_url: str,
    dest_path: Path,
    page_size: int = 10000,
    max_pages: int = 5,
    max_retries: int = 3,
) -> Path:
    """Fetch a public Socrata dataset via offset pagination with backoff.

    Example endpoint (US DOT BTS Border Crossing Entry Data):
        https://data.transportation.gov/resource/keg4-3bc2.csv
    """
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    header_written = False

    with dest_path.open("w", newline="", encoding="utf-8") as out_file:
        for page in range(max_pages):
            offset = page * page_size
            url = f"{base_url}?$limit={page_size}&$offset={offset}"
            payload = _http_get_with_retry(url, max_retries=max_retries)
            lines = payload.splitlines()
            if not lines or (header_written and len(lines) <= 1):
                logger.info("Pagination complete at page %d (offset=%d).", page, offset)
                break
            chunk_lines = lines if not header_written else lines[1:]
            out_file.write("\n".join(chunk_lines) + "\n")
            header_written = True
            if len(lines) - 1 < page_size:
                break

    return dest_path


def _http_get_with_retry(url: str, max_retries: int = 3, timeout: int = 20) -> str:
    """Execute HTTP GET with exponential backoff on transient failures."""
    for attempt in range(1, max_retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "LogisticsDataPipeline/1.0"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8")
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt == max_retries:
                raise RuntimeError(f"Failed to fetch {url} after {max_retries} attempts") from exc
            wait_sec = 2 ** (attempt - 1)
            logger.warning("Attempt %d failed (%s). Retrying in %ds...", attempt, exc, wait_sec)
            time.sleep(wait_sec)
    raise RuntimeError("Unreachable retry state")


def detect_encoding_and_read_csv(file_path: Path) -> tuple[str, list[str], list[dict[str, str]]]:
    """Read a CSV file while safely probing common legacy and UTF encodings."""
    candidate_encodings = ["utf-8-sig", "utf-8", "cp1252", "latin-1"]
    last_err: Exception | None = None

    for enc in candidate_encodings:
        try:
            with file_path.open("r", newline="", encoding=enc) as fh:
                reader = csv.DictReader(fh)
                if reader.fieldnames is None:
                    raise ValueError(f"CSV file {file_path} has no header row.")
                columns = list(reader.fieldnames)
                rows = [dict(row) for row in reader]
                return enc, columns, rows
        except UnicodeDecodeError as exc:
            last_err = exc
            continue

    raise UnicodeDecodeError(
        "unknown", b"", 0, 1, f"Unable to decode {file_path}: {last_err}"
    )


def _classify_date_formats(values: list[str]) -> dict[str, int]:
    """Identify distinct date string representations within a column."""
    counts: Counter[str] = Counter()
    for val in values:
        v = val.strip()
        if not v:
            continue
        matched = False
        for label, pat in DATE_PATTERNS:
            if pat.match(v):
                counts[label] += 1
                matched = True
                break
        if not matched:
            counts["Non-Date / Sentinel"] += 1
    return dict(counts)


def _find_logistics_sentinels(values: list[str]) -> dict[str, int]:
    """Detect domain-specific sentinel text and formatting artifacts."""
    counts: Counter[str] = Counter()
    for val in values:
        v = val.strip()
        if not v:
            continue
        if v.startswith("See ") and "ID#:" in v:
            counts["See DN/ASN Reference"] += 1
        elif "Freight Included" in v:
            counts["Freight Included in Commodity Cost"] += 1
        elif v in {"Weight Captured Separately", "Invoiced Separately", "Pre-PQ Process", "Date Not Captured"}:
            counts[v] += 1
        elif "$" in v or "kg" in v.lower():
            counts["Currency/Unit Symbol Attached"] += 1
        elif "," in v and re.fullmatch(r"[\d,\.\-]+", v):
            counts["Thousand-Separator Formatting"] += 1
    return dict(counts)


def profile_dataset(
    dataset_name: str,
    file_path: Path,
    composite_key_cols: list[str],
    date_cols: set[str],
    numeric_or_mixed_cols: set[str],
    preview_limit: int = 5,
) -> DatasetProfile:
    """Import a raw CSV dataset and compute a detailed structural & quality profile."""
    enc, columns, rows = detect_encoding_and_read_csv(file_path)
    total = len(rows)

    # Exact row duplicate detection (canonical tuple of values)
    seen_exact: set[tuple[str, ...]] = set()
    exact_dupes = 0
    for row in rows:
        sig = tuple(row.get(c, "") for c in columns)
        if sig in seen_exact:
            exact_dupes += 1
        else:
            seen_exact.add(sig)

    # Composite business-key duplicate detection (normalized whitespace)
    seen_keys: set[tuple[str, ...]] = set()
    key_dupes = 0
    for row in rows:
        key = tuple((row.get(c, "") or "").strip() for c in composite_key_cols)
        if key in seen_keys:
            key_dupes += 1
        else:
            seen_keys.add(key)

    col_profiles: list[ColumnProfile] = []
    for col in columns:
        raw_vals = [row.get(col, "") or "" for row in rows]
        null_count = sum(1 for v in raw_vals if v.strip().lower() in NULL_TOKENS)
        ws_count = sum(1 for v in raw_vals if v != v.strip())
        non_empty = [v.strip() for v in raw_vals if v.strip().lower() not in NULL_TOKENS]
        unique_cnt = len(set(non_empty))

        samples: list[str] = []
        for v in non_empty:
            if v not in samples:
                samples.append(v)
            if len(samples) >= 4:
                break

        sentinels = _find_logistics_sentinels(raw_vals) if col in numeric_or_mixed_cols or col in date_cols else {}
        date_fmt = _classify_date_formats(raw_vals) if col in date_cols else {}

        col_profiles.append(
            ColumnProfile(
                name=col,
                total_rows=total,
                empty_or_null_count=null_count,
                missing_pct=round((null_count / total) * 100, 2) if total else 0.0,
                unique_count=unique_cnt,
                leading_trailing_ws_count=ws_count,
                sample_values=samples,
                detected_sentinels=sentinels,
                date_format_breakdown=date_fmt,
            )
        )

    return DatasetProfile(
        dataset_name=dataset_name,
        source_path=str(file_path),
        encoding_used=enc,
        row_count=total,
        column_count=len(columns),
        columns=columns,
        exact_duplicate_rows=exact_dupes,
        composite_key_columns=composite_key_cols,
        composite_key_duplicates=key_dupes,
        preview_rows=rows[:preview_limit],
        column_profiles=col_profiles,
    )


def print_preview_summary(profile: DatasetProfile) -> None:
    """Print human-readable preview and anomaly summary to stdout."""
    print(f"\n=== DATASET PREVIEW: {profile.dataset_name} ===")
    print(f"Source: {profile.source_path} | Encoding: {profile.encoding_used}")
    print(f"Shape: {profile.row_count} rows x {profile.column_count} columns")
    print(
        f"Exact duplicate rows: {profile.exact_duplicate_rows} | "
        f"Composite key {profile.composite_key_columns} duplicates: {profile.composite_key_duplicates}"
    )

    key_cols = profile.columns[:6]
    print("\nFirst 3 rows (first 6 columns):")
    print(" | ".join(key_cols))
    for r in profile.preview_rows[:3]:
        print(" | ".join((r.get(c, "") or "")[:24] for c in key_cols))

    print("\nColumns with missing values, whitespace issues, or sentinels:")
    for cp in profile.column_profiles:
        if cp.empty_or_null_count or cp.leading_trailing_ws_count or cp.detected_sentinels or cp.date_format_breakdown:
            details: list[str] = []
            if cp.empty_or_null_count:
                details.append(f"missing={cp.empty_or_null_count} ({cp.missing_pct}%)")
            if cp.leading_trailing_ws_count:
                details.append(f"ws={cp.leading_trailing_ws_count}")
            if cp.detected_sentinels:
                details.append(f"sentinels={cp.detected_sentinels}")
            if cp.date_format_breakdown:
                details.append(f"date_formats={cp.date_format_breakdown}")
            print(f"  - {cp.name}: " + "; ".join(details))


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    raw_dir = root / "data" / "raw"
    reports_dir = root / "data" / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    scms_profile = profile_dataset(
        dataset_name="SCMS Logistics Shipment Benchmark",
        file_path=raw_dir / "scms_logistics_raw.csv",
        composite_key_cols=["ID", "PO / SO #", "ASN/DN #"],
        date_cols={
            "PQ First Sent to Client Date",
            "PO Sent to Vendor Date",
            "Scheduled Delivery Date",
            "Delivered to Client Date",
            "Delivery Recorded Date",
        },
        numeric_or_mixed_cols={
            "Weight (Kilograms)",
            "Freight Cost (USD)",
            "Line Item Insurance (USD)",
            "Line Item Quantity",
            "Line Item Value",
        },
    )

    bts_profile = profile_dataset(
        dataset_name="US DOT BTS Border Crossing Benchmark",
        file_path=raw_dir / "border_crossing_raw.csv",
        composite_key_cols=["Port Code", "Date", "Measure"],
        date_cols={"Date"},
        numeric_or_mixed_cols={"Value", "Latitude", "Longitude"},
    )

    print_preview_summary(scms_profile)
    print_preview_summary(bts_profile)

    summary_path = reports_dir / "profiling_summary.json"
    with summary_path.open("w", encoding="utf-8") as f:
        json.dump(
            {
                "scms": asdict(scms_profile),
                "bts": asdict(bts_profile),
            },
            f,
            indent=2,
            ensure_ascii=False,
        )
    logger.info("Saved profiling summary to %s", summary_path)


if __name__ == "__main__":
    main()

