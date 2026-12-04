"""Modular logistics data cleaning pipeline.

Implements domain-aware cleaning for:
1. USAID SCMS Delivery History schema (33 raw columns -> enriched cleaned schema)
2. US DOT BTS Border Crossing Entry schema (10 raw columns -> validated schema)

Every transformation records deterministic before/after metrics in a structured
audit log (`cleaning_audit.json`) without mutating raw input files.
"""

from __future__ import annotations

import csv
import json
import logging
import math
import re
import statistics
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from collect_and_preview import NULL_TOKENS, detect_encoding_and_read_csv

logger = logging.getLogger("logistics_cleaner")

DATE_PARSE_FORMATS = ("%Y-%m-%d", "%d-%b-%y", "%m/%d/%Y", "%Y/%m/%d", "%b %Y")
DATE_SENTINELS = {"pre-pq process", "date not captured"}

SHIPMENT_MODE_MAP = {
    "air": "Air",
    "truck": "Truck",
    "ocean": "Ocean",
    "sea": "Ocean",
    "air charter": "Air Charter",
    "air-charter": "Air Charter",
}

FULFILL_VIA_MAP = {
    "direct drop": "Direct Drop",
    "from rdc": "From RDC",
}

BORDER_MAP = {
    "us-mexico": "US-Mexico Border",
    "us-mexico border": "US-Mexico Border",
    "us-canada": "US-Canada Border",
    "us-canada border": "US-Canada Border",
}


@dataclass
class CleaningAudit:
    """Quantitative audit log tracking every data cleaning intervention."""

    dataset_name: str
    raw_rows: int = 0
    exact_duplicates_removed: int = 0
    composite_key_duplicates_removed: int = 0
    whitespace_cells_trimmed: int = 0
    categorical_values_standardized: int = 0
    dates_standardized_to_iso: int = 0
    date_sentinels_handled: int = 0
    chronological_anomalies_flagged: int = 0
    numeric_currency_or_unit_cleaned: int = 0
    bundled_asn_references_isolated: int = 0
    freight_included_in_commodity_flagged: int = 0
    missing_values_imputed: int = 0
    negative_values_corrected: int = 0
    geospatial_coords_repaired: int = 0
    wkt_points_reconstructed: int = 0
    outliers_flagged_iqr: int = 0
    cleaned_rows: int = 0
    notes: list[str] = field(default_factory=list)


def clean_cell_whitespace(value: str | None) -> tuple[str, bool]:
    """Trim whitespace and collapse canonical null tokens to empty string."""
    if value is None:
        return "", False
    trimmed = value.strip()
    changed = trimmed != value
    if trimmed.lower() in NULL_TOKENS:
        return "", changed or bool(trimmed)
    return trimmed, changed


def parse_heterogeneous_date(raw_val: str) -> tuple[str, str]:
    """Parse mixed date strings to ISO-8601 (YYYY-MM-DD).

    Returns:
        (iso_date_or_empty, status) where status is one of:
        'iso_valid', 'sentinel', 'missing', 'unparseable'.
    """
    val = raw_val.strip()
    if not val or val.lower() in NULL_TOKENS:
        return "", "missing"
    if val.lower() in DATE_SENTINELS:
        return "", "sentinel"

    # Handle Socrata floating timestamp e.g. '2024-09-01T00:00:00.000'
    if "T" in val and re.match(r"^\d{4}-\d{2}-\d{2}T", val):
        val = val.split("T", maxsplit=1)[0]

    for fmt in DATE_PARSE_FORMATS:
        try:
            parsed = datetime.strptime(val, fmt).date()
            return parsed.isoformat(), "iso_valid"
        except ValueError:
            continue
    return "", "unparseable"


def parse_logistics_numeric(
    raw_val: str, field_kind: str
) -> tuple[float | None, str, bool]:
    """Coerce logistics numeric fields while preserving domain sentinel semantics.

    Returns:
        (numeric_value_or_None, status_label, had_formatting_symbols)
    """
    val = raw_val.strip()
    if not val or val.lower() in NULL_TOKENS:
        return None, "Missing", False

    lower = val.lower()
    if val.startswith("See ") and "ID#:" in val:
        return 0.0, "Bundled_ASN_Ref", False
    if "freight included" in lower:
        return 0.0, "Included_In_Commodity_Cost", False
    if lower in {"weight captured separately", "invoiced separately"}:
        return None, "Captured_Separately", False

    # Strip currency symbols, unit suffixes, and thousand separators
    cleaned = re.sub(r"[$€£,\s]", "", val)
    cleaned = re.sub(r"(kg|usd)$", "", cleaned, flags=re.IGNORECASE)
    had_symbols = cleaned != val

    try:
        num = float(cleaned)
    except ValueError:
        return None, f"Unparseable_{field_kind}", had_symbols

    if num < 0:
        return None, "Negative_Anomaly", had_symbols
    return num, "Valid_Numeric", had_symbols


def deduplicate_rows(
    rows: list[dict[str, str]],
    columns: list[str],
    composite_key_cols: list[str],
) -> tuple[list[dict[str, str]], int, int]:
    """Remove exact duplicates, then resolve composite-key collisions by richness."""
    seen_exact: set[tuple[str, ...]] = set()
    after_exact: list[dict[str, str]] = []
    exact_removed = 0

    for row in rows:
        sig = tuple(row.get(c, "") for c in columns)
        if sig in seen_exact:
            exact_removed += 1
        else:
            seen_exact.add(sig)
            after_exact.append(row)

    best_by_key: dict[tuple[str, ...], dict[str, str]] = {}
    key_order: list[tuple[str, ...]] = []
    key_removed = 0

    def _completeness_score(r: dict[str, str]) -> int:
        return sum(1 for c in columns if (r.get(c, "") or "").strip() != "")

    for row in after_exact:
        key = tuple((row.get(c, "") or "").strip() for c in composite_key_cols)
        if key not in best_by_key:
            best_by_key[key] = row
            key_order.append(key)
        else:
            key_removed += 1
            if _completeness_score(row) > _completeness_score(best_by_key[key]):
                best_by_key[key] = row

    return [best_by_key[k] for k in key_order], exact_removed, key_removed


def _compute_iqr_upper_fence(values: list[float]) -> float | None:
    """Compute Tukey Q3 + 1.5 * IQR upper threshold for right-skewed costs."""
    if len(values) < 4:
        return None
    sorted_vals = sorted(values)
    n = len(sorted_vals)
    q1 = sorted_vals[n // 4]
    q3 = sorted_vals[(3 * n) // 4]
    iqr = q3 - q1
    return q3 + 1.5 * iqr


def clean_scms_dataset(raw_path: Path, cleaned_path: Path) -> CleaningAudit:
    """Execute the full cleaning pipeline on an SCMS-schema CSV dataset."""
    audit = CleaningAudit(dataset_name="SCMS Logistics Shipment Benchmark")
    _, columns, raw_rows = detect_encoding_and_read_csv(raw_path)
    audit.raw_rows = len(raw_rows)

    # 1. Trim whitespace & collapse null tokens
    normalized_rows: list[dict[str, str]] = []
    for row in raw_rows:
        clean_row: dict[str, str] = {}
        for col in columns:
            val, changed = clean_cell_whitespace(row.get(col, ""))
            if changed:
                audit.whitespace_cells_trimmed += 1
            clean_row[col] = val
        normalized_rows.append(clean_row)

    # 2. Deduplicate exact rows, then composite key (ID, PO / SO #, ASN/DN #)
    deduped_rows, exact_rm, key_rm = deduplicate_rows(
        normalized_rows, columns, ["ID", "PO / SO #", "ASN/DN #"]
    )
    audit.exact_duplicates_removed = exact_rm
    audit.composite_key_duplicates_removed = key_rm

    # 3. Standardize categoricals, dates, and numeric fields
    date_columns = [
        "PQ First Sent to Client Date",
        "PO Sent to Vendor Date",
        "Scheduled Delivery Date",
        "Delivered to Client Date",
        "Delivery Recorded Date",
    ]

    for row in deduped_rows:
        # Categorical standardization
        raw_mode = row.get("Shipment Mode", "")
        canon_mode = SHIPMENT_MODE_MAP.get(raw_mode.lower(), "Unknown" if not raw_mode else raw_mode)
        if canon_mode != raw_mode:
            audit.categorical_values_standardized += 1
        row["Shipment Mode"] = canon_mode

        raw_fulfill = row.get("Fulfill Via", "")
        canon_fulfill = FULFILL_VIA_MAP.get(raw_fulfill.lower(), raw_fulfill)
        if canon_fulfill != raw_fulfill:
            audit.categorical_values_standardized += 1
        row["Fulfill Via"] = canon_fulfill

        raw_inco = row.get("Vendor INCO Term", "")
        canon_inco = raw_inco.upper() if raw_inco and raw_inco.lower() != "n/a - from rdc" else ("N/A - From RDC" if raw_inco else "")
        if canon_inco != raw_inco:
            audit.categorical_values_standardized += 1
        row["Vendor INCO Term"] = canon_inco

        raw_country = row.get("Country", "")
        if raw_country and raw_country != "Côte d'Ivoire" and raw_country.islower():
            row["Country"] = "Côte d'Ivoire" if "ivoire" in raw_country else raw_country.title()
            audit.categorical_values_standardized += 1

        # Date standardization
        for dcol in date_columns:
            iso_dt, dstatus = parse_heterogeneous_date(row.get(dcol, ""))
            if dstatus == "iso_valid":
                audit.dates_standardized_to_iso += 1
            elif dstatus == "sentinel":
                audit.date_sentinels_handled += 1
            row[dcol] = iso_dt

        # Chronological integrity check & lead-time delay computation
        po_iso = row.get("PO Sent to Vendor Date", "")
        sched_iso = row.get("Scheduled Delivery Date", "")
        deliv_iso = row.get("Delivered to Client Date", "")

        chron_anomaly = False
        if po_iso and deliv_iso:
            if date.fromisoformat(deliv_iso) < date.fromisoformat(po_iso):
                chron_anomaly = True
                audit.chronological_anomalies_flagged += 1
        row["chronology_anomaly_flag"] = str(chron_anomaly)

        if sched_iso and deliv_iso and not chron_anomaly:
            delay = (date.fromisoformat(deliv_iso) - date.fromisoformat(sched_iso)).days
            row["delivery_delay_days"] = str(delay)
        else:
            row["delivery_delay_days"] = ""

        # Numeric parsing with sentinel preservation
        w_val, w_status, w_sym = parse_logistics_numeric(row.get("Weight (Kilograms)", ""), "Weight")
        f_val, f_status, f_sym = parse_logistics_numeric(row.get("Freight Cost (USD)", ""), "Freight")
        ins_val, _, ins_sym = parse_logistics_numeric(row.get("Line Item Insurance (USD)", ""), "Insurance")

        if w_sym:
            audit.numeric_currency_or_unit_cleaned += 1
        if f_sym:
            audit.numeric_currency_or_unit_cleaned += 1
        if ins_sym:
            audit.numeric_currency_or_unit_cleaned += 1

        if w_status == "Bundled_ASN_Ref":
            audit.bundled_asn_references_isolated += 1
        if f_status == "Bundled_ASN_Ref":
            audit.bundled_asn_references_isolated += 1
        if f_status == "Included_In_Commodity_Cost":
            audit.freight_included_in_commodity_flagged += 1

        row["weight_status"] = w_status
        row["freight_status"] = f_status
        row["_w_num"] = "" if w_val is None else str(w_val)
        row["_f_num"] = "" if f_val is None else str(f_val)
        row["_ins_num"] = "" if ins_val is None else str(ins_val)

    # 4. Mode-conditioned median imputation for standalone missing Weight / Freight
    weight_by_group: dict[tuple[str, str], list[float]] = defaultdict(list)
    weight_by_mode: dict[str, list[float]] = defaultdict(list)
    freight_by_group: dict[tuple[str, str], list[float]] = defaultdict(list)
    freight_by_mode: dict[str, list[float]] = defaultdict(list)
    ins_rates: list[float] = []
    valid_freights: list[float] = []

    for row in deduped_rows:
        mode = row["Shipment Mode"]
        country = row["Country"]
        if row["weight_status"] == "Valid_Numeric" and row["_w_num"]:
            wv = float(row["_w_num"])
            weight_by_group[(mode, country)].append(wv)
            weight_by_mode[mode].append(wv)
        if row["freight_status"] == "Valid_Numeric" and row["_f_num"]:
            fv = float(row["_f_num"])
            freight_by_group[(mode, country)].append(fv)
            freight_by_mode[mode].append(fv)
            valid_freights.append(fv)
        if row["_ins_num"] and row.get("Line Item Value"):
            liv = float(row["Line Item Value"])
            if liv > 0:
                ins_rates.append(float(row["_ins_num"]) / liv)

    global_w_med = statistics.median(v for vals in weight_by_mode.values() for v in vals) if weight_by_mode else 0.0
    global_f_med = statistics.median(valid_freights) if valid_freights else 0.0
    median_ins_rate = statistics.median(ins_rates) if ins_rates else 0.0016
    iqr_upper_freight = _compute_iqr_upper_fence(valid_freights)

    for row in deduped_rows:
        mode = row["Shipment Mode"]
        country = row["Country"]

        # Weight imputation
        w_imputed = False
        if row["_w_num"] == "":
            pool = weight_by_group.get((mode, country)) or weight_by_mode.get(mode)
            imputed_w = statistics.median(pool) if pool else global_w_med
            row["Weight (Kilograms)"] = f"{imputed_w:.2f}"
            w_imputed = True
            audit.missing_values_imputed += 1
        else:
            row["Weight (Kilograms)"] = f"{float(row['_w_num']):.2f}"
        row["weight_imputed_flag"] = str(w_imputed)

        # Freight imputation
        f_imputed = False
        if row["_f_num"] == "":
            pool = freight_by_group.get((mode, country)) or freight_by_mode.get(mode)
            imputed_f = statistics.median(pool) if pool else global_f_med
            row["Freight Cost (USD)"] = f"{imputed_f:.2f}"
            f_imputed = True
            audit.missing_values_imputed += 1
        else:
            row["Freight Cost (USD)"] = f"{float(row['_f_num']):.2f}"
        row["freight_imputed_flag"] = str(f_imputed)

        # Insurance imputation
        ins_imputed = False
        if row["_ins_num"] == "" and row.get("Line Item Value"):
            imputed_ins = float(row["Line Item Value"]) * median_ins_rate
            row["Line Item Insurance (USD)"] = f"{imputed_ins:.2f}"
            ins_imputed = True
            audit.missing_values_imputed += 1
        elif row["_ins_num"]:
            row["Line Item Insurance (USD)"] = f"{float(row['_ins_num']):.2f}"
        row["insurance_imputed_flag"] = str(ins_imputed)

        # Outlier flagging & log transform (preserve valid extreme charters)
        final_f = float(row["Freight Cost (USD)"])
        is_outlier = bool(
            iqr_upper_freight is not None
            and row["freight_status"] == "Valid_Numeric"
            and final_f > iqr_upper_freight
        )
        if is_outlier:
            audit.outliers_flagged_iqr += 1
        row["freight_outlier_flag"] = str(is_outlier)
        row["log1p_freight_cost"] = f"{math.log1p(max(0.0, final_f)):.4f}"

        # Remove internal temp keys
        del row["_w_num"], row["_f_num"], row["_ins_num"]

    extra_cols = [
        "weight_status",
        "freight_status",
        "weight_imputed_flag",
        "freight_imputed_flag",
        "insurance_imputed_flag",
        "delivery_delay_days",
        "chronology_anomaly_flag",
        "freight_outlier_flag",
        "log1p_freight_cost",
    ]
    out_columns = columns + extra_cols
    cleaned_path.parent.mkdir(parents=True, exist_ok=True)
    with cleaned_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=out_columns)
        writer.writeheader()
        writer.writerows(deduped_rows)

    audit.cleaned_rows = len(deduped_rows)
    if iqr_upper_freight is not None:
        audit.notes.append(f"Freight IQR upper fence: ${iqr_upper_freight:,.2f}")
    return audit


def clean_bts_dataset(raw_path: Path, cleaned_path: Path) -> CleaningAudit:
    """Execute the cleaning pipeline on a US DOT BTS Border Crossing CSV dataset."""
    audit = CleaningAudit(dataset_name="US DOT BTS Border Crossing Benchmark")
    _, columns, raw_rows = detect_encoding_and_read_csv(raw_path)
    audit.raw_rows = len(raw_rows)

    # 1. Trim whitespace, zero-pad Port Code, standardize Border & Date before key dedup
    normalized_rows: list[dict[str, str]] = []
    valid_port_coords: dict[str, tuple[float, float]] = {}

    for row in raw_rows:
        clean_row: dict[str, str] = {}
        for col in columns:
            val, changed = clean_cell_whitespace(row.get(col, ""))
            if changed:
                audit.whitespace_cells_trimmed += 1
            clean_row[col] = val

        # Zero-pad Port Code to 4 digits
        raw_code = clean_row.get("Port Code", "")
        if raw_code.isdigit() and len(raw_code) < 4:
            clean_row["Port Code"] = raw_code.zfill(4)
            audit.categorical_values_standardized += 1

        # Standardize Border label
        raw_border = clean_row.get("Border", "")
        canon_border = BORDER_MAP.get(raw_border.lower(), raw_border)
        if canon_border != raw_border:
            clean_row["Border"] = canon_border
            audit.categorical_values_standardized += 1

        # Standardize Date
        iso_dt, dstatus = parse_heterogeneous_date(clean_row.get("Date", ""))
        if dstatus == "iso_valid":
            audit.dates_standardized_to_iso += 1
        clean_row["Date"] = iso_dt

        # Collect valid reference coordinates per port
        lat_raw = clean_row.get("Latitude", "")
        lon_raw = clean_row.get("Longitude", "")
        if lat_raw and lon_raw:
            try:
                lat_f, lon_f = float(lat_raw), float(lon_raw)
                if -90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0:
                    valid_port_coords[clean_row["Port Code"]] = (lat_f, lon_f)
            except ValueError:
                pass

        normalized_rows.append(clean_row)

    # 2. Deduplicate exact rows, then composite key (Port Code, Date, Measure)
    deduped_rows, exact_rm, key_rm = deduplicate_rows(
        normalized_rows, columns, ["Port Code", "Date", "Measure"]
    )
    audit.exact_duplicates_removed = exact_rm
    audit.composite_key_duplicates_removed = key_rm

    # 3. Validate numeric Value, repair invalid coords, reconstruct WKT Point
    vals_by_port_measure: dict[tuple[str, str], list[float]] = defaultdict(list)
    for row in deduped_rows:
        num_val, status, had_sym = parse_logistics_numeric(row.get("Value", ""), "CrossingValue")
        if had_sym:
            audit.numeric_currency_or_unit_cleaned += 1
        if status == "Negative_Anomaly":
            audit.negative_values_corrected += 1
        if num_val is not None and status == "Valid_Numeric":
            vals_by_port_measure[(row["Port Code"], row["Measure"])].append(num_val)
            row["_v_num"] = str(int(round(num_val)))
            row["_v_status"] = "Valid"
        else:
            row["_v_num"] = ""
            row["_v_status"] = status

    all_valid_vals = [v for vals in vals_by_port_measure.values() for v in vals]
    global_val_med = statistics.median(all_valid_vals) if all_valid_vals else 0.0

    for row in deduped_rows:
        imputed_flag = False
        if row["_v_num"] == "":
            pool = vals_by_port_measure.get((row["Port Code"], row["Measure"]))
            med = statistics.median(pool) if pool else global_val_med
            row["Value"] = str(int(round(med)))
            imputed_flag = True
            audit.missing_values_imputed += 1
        else:
            row["Value"] = row["_v_num"]
        row["value_imputed_flag"] = str(imputed_flag)
        row["value_anomaly_flag"] = str(row["_v_status"] == "Negative_Anomaly")

        # Geospatial check and repair
        pcode = row["Port Code"]
        lat_ok = False
        lon_ok = False
        lat_val: float | None = None
        lon_val: float | None = None
        try:
            lat_val = float(row["Latitude"])
            lat_ok = -90.0 <= lat_val <= 90.0
        except ValueError:
            lat_ok = False
        try:
            lon_val = float(row["Longitude"])
            lon_ok = -180.0 <= lon_val <= 180.0
        except ValueError:
            lon_ok = False

        if (not lat_ok or not lon_ok) and pcode in valid_port_coords:
            ref_lat, ref_lon = valid_port_coords[pcode]
            row["Latitude"] = f"{ref_lat:.4f}"
            row["Longitude"] = f"{ref_lon:.4f}"
            audit.geospatial_coords_repaired += 1
            lat_val, lon_val = ref_lat, ref_lon

        expected_point = f"POINT ({lon_val} {lat_val})" if lat_val is not None and lon_val is not None else ""
        if row.get("Point", "") == "" and expected_point:
            row["Point"] = expected_point
            audit.wkt_points_reconstructed += 1

        del row["_v_num"], row["_v_status"]

    out_columns = columns + ["value_imputed_flag", "value_anomaly_flag"]
    cleaned_path.parent.mkdir(parents=True, exist_ok=True)
    with cleaned_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=out_columns)
        writer.writeheader()
        writer.writerows(deduped_rows)

    audit.cleaned_rows = len(deduped_rows)
    return audit


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    root = Path(__file__).resolve().parent.parent
    raw_dir = root / "data" / "raw"
    cleaned_dir = root / "data" / "cleaned"
    reports_dir = root / "data" / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    scms_audit = clean_scms_dataset(
        raw_dir / "scms_logistics_raw.csv",
        cleaned_dir / "scms_logistics_cleaned.csv",
    )
    bts_audit = clean_bts_dataset(
        raw_dir / "border_crossing_raw.csv",
        cleaned_dir / "border_crossing_cleaned.csv",
    )

    audit_path = reports_dir / "cleaning_audit.json"
    with audit_path.open("w", encoding="utf-8") as f:
        json.dump(
            {"scms": asdict(scms_audit), "bts": asdict(bts_audit)},
            f,
            indent=2,
        )

    print("SCMS Cleaning Audit:", json.dumps(asdict(scms_audit), indent=2))
    print("BTS Cleaning Audit:", json.dumps(asdict(bts_audit), indent=2))


if __name__ == "__main__":
    main()

