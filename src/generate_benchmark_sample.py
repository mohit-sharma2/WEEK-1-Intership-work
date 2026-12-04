"""Generate deterministic offline validation benchmark datasets.

These datasets mirror the exact schemas and documented real-world data quality
issues of two benchmark public logistics datasets:
1. USAID SCMS Delivery History Dataset (33 columns)
2. US DOT BTS Border Crossing Entry Data (10 columns, Socrata ID: keg4-3bc2)

Using a fixed PRNG seed guarantees 100% reproducible profiling, cleaning,
and test outcomes in offline or air-gapped environments.
"""

from __future__ import annotations

import csv
import random
from datetime import date, timedelta
from pathlib import Path

SEED = 20261204

SCMS_COLUMNS = [
    "ID",
    "Project Code",
    "PQ #",
    "PO / SO #",
    "ASN/DN #",
    "Country",
    "Managed By",
    "Fulfill Via",
    "Vendor INCO Term",
    "Shipment Mode",
    "PQ First Sent to Client Date",
    "PO Sent to Vendor Date",
    "Scheduled Delivery Date",
    "Delivered to Client Date",
    "Delivery Recorded Date",
    "Product Group",
    "Sub Classification",
    "Vendor",
    "Item Description",
    "Molecule/Test Type",
    "Brand",
    "Dosage",
    "Dosage Form",
    "Unit of Measure (Per Pack)",
    "Line Item Quantity",
    "Line Item Value",
    "Pack Price",
    "Unit Price",
    "Manufacturing Site",
    "First Line Designation",
    "Weight (Kilograms)",
    "Freight Cost (USD)",
    "Line Item Insurance (USD)",
]

BTS_COLUMNS = [
    "Port Name",
    "State",
    "Port Code",
    "Border",
    "Date",
    "Measure",
    "Value",
    "Latitude",
    "Longitude",
    "Point",
]


def _format_mixed_date(dt: date, rng: random.Random) -> str:
    """Format a date using heterogeneous string conventions seen in legacy ERPs."""
    roll = rng.random()
    if roll < 0.55:
        return dt.strftime("%d-%b-%y")  # Classic SCMS format: 14-Oct-13
    if roll < 0.78:
        return dt.strftime("%Y-%m-%d")  # ISO-8601
    if roll < 0.90:
        return dt.strftime("%m/%d/%Y")  # US slash format
    return dt.strftime("%Y/%m/%d")      # Variant slash format


def generate_scms_benchmark(output_path: Path, n_base: int = 1200) -> dict[str, int]:
    """Generate a realistic dirty SCMS-schema CSV dataset."""
    rng = random.Random(SEED)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    countries = [
        "Nigeria", "South Africa", "Kenya", "Uganda", "Tanzania",
        "Haiti", "Côte d'Ivoire", "Zambia", "Ethiopia", "Vietnam",
    ]
    modes_clean = ["Air", "Truck", "Ocean", "Air Charter"]
    mode_dirty_variants = {
        "Air": ["Air", "air", "AIR ", " Air"],
        "Truck": ["Truck", "truck", "TRUCK", "Truck "],
        "Ocean": ["Ocean", "ocean", "SEA", "Ocean "],
        "Air Charter": ["Air Charter", "air charter", "Air-Charter"],
    }
    inco_variants = ["EXW", "FCA", "CIP", "CIF", "DDP", "DAP", "N/A - From RDC", "exw ", "cif"]
    fulfill_options = ["Direct Drop", "From RDC", "direct drop", "FROM RDC "]
    vendors = [
        "Orgenics, Ltd", "Aurobindo Pharma Limited", "Trinity Biotech, Plc",
        "CIPLA LIMITED", "Mylan Laboratories Limited", "AbbVie Inc.",
    ]
    sites = [
        "Aurobindo Unit III, India", "Cipla Goa, India", "Alere Medical, Japan",
        "Hetero Unit III Hyderabad IN", "ABBVIE Ludwigshafen Germany",
    ]
    products = [
        ("ARV", "Adult", "Efavirenz 600mg, Tablets, 30 Tabs", "Efavirenz", "Generic", "600mg", "Tablet", 30, 4.85),
        ("ARV", "Pediatric", "Nevirapine 10mg/ml, Oral Susp, 240ml", "Nevirapine", "Generic", "10mg/ml", "Oral suspension", 240, 2.40),
        ("HRDT", "HIV test", "Determine HIV-1/2 Ag/Ab Combo, 100 Tests", "HIV 1/2", "Determine", "N/A", "Test kit", 100, 88.00),
        ("ARV", "Adult", "Tenofovir/Lamivudine 300/300mg, 30 Tabs", "TDF/3TC", "Generic", "300/300mg", "Tablet", 30, 6.20),
    ]

    rows: list[list[str]] = []
    start_date = date(2011, 1, 10)
    asn_pool: list[tuple[str, int]] = []

    for i in range(n_base):
        rec_id = 10001 + i
        proj_code = f"100-{rng.choice(['GH', 'NG', 'KE', 'ZA', 'HT'])}-T{rng.randint(10, 99)}"
        pq_num = f"PQ-{rng.randint(1000, 9999)}" if rng.random() > 0.08 else "Pre-PQ Process"
        po_num = f"PO-{rng.randint(20000, 49999)}"
        asn_num = f"DN-{rng.randint(1000, 3999)}"
        country = rng.choice(countries)
        managed_by = rng.choice(["PMO - US", "Haiti Field Office", "South Africa Field Office"])
        fulfill = rng.choice(fulfill_options)
        inco = rng.choice(inco_variants)

        canonical_mode = rng.choices(modes_clean, weights=[0.50, 0.25, 0.18, 0.07])[0]
        if rng.random() < 0.04:
            mode_val = rng.choice(["N/A", "", "  "])
        else:
            mode_val = rng.choice(mode_dirty_variants[canonical_mode])

        pq_dt = start_date + timedelta(days=rng.randint(0, 1400))
        po_dt = pq_dt + timedelta(days=rng.randint(5, 30))
        sched_dt = po_dt + timedelta(days=rng.randint(25, 90))
        delay_offset = int(rng.gauss(4, 14))
        deliv_dt = sched_dt + timedelta(days=delay_offset)
        rec_dt = deliv_dt + timedelta(days=rng.randint(0, 5))

        # Inject heterogeneous / sentinel / impossible dates
        pq_str = "Pre-PQ Process" if pq_num == "Pre-PQ Process" else _format_mixed_date(pq_dt, rng)
        po_str = "Date Not Captured" if rng.random() < 0.03 else _format_mixed_date(po_dt, rng)
        sched_str = _format_mixed_date(sched_dt, rng)
        if rng.random() < 0.015:
            # Chronological anomaly: Delivered before PO date
            deliv_str = _format_mixed_date(po_dt - timedelta(days=rng.randint(3, 20)), rng)
        elif rng.random() < 0.02:
            deliv_str = ""
        else:
            deliv_str = _format_mixed_date(deliv_dt, rng)
        rec_str = _format_mixed_date(rec_dt, rng)

        pg, subc, item_desc, mol, brand, dosage, dform, uom, pack_price = rng.choice(products)
        vendor = rng.choice(vendors)
        site = rng.choice(sites)
        qty = rng.randint(50, 8000)
        line_val = round(qty * pack_price, 2)
        unit_price = round(pack_price / uom, 4)

        # First Line Designation & bundled ASN freight/weight behavior
        is_first_line = rng.random() > 0.22 or len(asn_pool) == 0
        if is_first_line:
            first_line = "Yes"
            asn_pool.append((asn_num, rec_id))
            weight_kg = round(qty * rng.uniform(0.08, 0.45), 1)
            base_rate = {"Air": 4.2, "Truck": 1.6, "Ocean": 0.9, "Air Charter": 9.8}[canonical_mode]
            freight_usd = round(max(120.0, weight_kg * base_rate * rng.uniform(0.75, 1.35)), 2)

            # Inject real-world SCMS anomalies in Weight & Freight Cost
            w_roll = rng.random()
            if w_roll < 0.04:
                weight_str = "Weight Captured Separately"
            elif w_roll < 0.065:
                weight_str = ""
            elif w_roll < 0.08:
                weight_str = f"{weight_kg:,} kg"
            else:
                weight_str = str(weight_kg)

            f_roll = rng.random()
            if f_roll < 0.045 and inco.upper().startswith(("CIP", "CIF", "DDP")):
                freight_str = "Freight Included in Commodity Cost"
            elif f_roll < 0.085:
                freight_str = rng.choice(["", "N/A", "Invoiced Separately"])
            elif f_roll < 0.105:
                freight_str = f"${freight_usd:,.2f}"
            elif f_roll < 0.115:
                # Extreme outlier (e.g., emergency cold-chain charter)
                freight_str = str(round(freight_usd * rng.uniform(18, 35), 2))
            else:
                freight_str = str(freight_usd)
        else:
            first_line = "No"
            ref_asn, ref_id = rng.choice(asn_pool[-15:])
            asn_num = ref_asn
            weight_str = f"See {ref_asn} (ID#:{ref_id})"
            freight_str = f"See {ref_asn} (ID#:{ref_id})"

        insurance_str = "" if rng.random() < 0.05 else str(round(line_val * 0.0016, 2))

        row = [
            str(rec_id), proj_code, pq_num, po_num, asn_num,
            f" {country} " if rng.random() < 0.05 else country,
            managed_by, fulfill, inco, mode_val,
            pq_str, po_str, sched_str, deliv_str, rec_str,
            pg, subc, vendor, item_desc, mol, brand, dosage, dform,
            str(uom), str(qty), str(line_val), str(pack_price), str(unit_price),
            site, first_line, weight_str, freight_str, insurance_str,
        ]
        rows.append(row)

    # Inject 35 exact duplicate rows + 15 composite-key duplicates (same ID/PO/ASN, slightly altered whitespace/price)
    exact_dupes = [list(r) for r in rng.sample(rows, 35)]
    key_dupes: list[list[str]] = []
    for r in rng.sample(rows, 15):
        dup = list(r)
        dup[5] = f"  {dup[5].strip().lower()}  "
        key_dupes.append(dup)

    all_rows = rows + exact_dupes + key_dupes
    rng.shuffle(all_rows)

    with output_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(SCMS_COLUMNS)
        writer.writerows(all_rows)

    return {
        "base_rows": n_base,
        "exact_duplicates_injected": len(exact_dupes),
        "key_duplicates_injected": len(key_dupes),
        "total_rows_written": len(all_rows),
    }


def generate_bts_benchmark(output_path: Path, n_base: int = 580) -> dict[str, int]:
    """Generate a realistic dirty US DOT BTS Border Crossing Entry benchmark CSV."""
    rng = random.Random(SEED + 1)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    ports = [
        ("Laredo", "Texas", "2304", "US-Mexico Border", 27.5036, -99.5075),
        ("Otay Mesa", "California", "2506", "US-Mexico Border", 32.5503, -116.9389),
        ("El Paso", "Texas", "2402", "US-Mexico Border", 31.7619, -106.4850),
        ("Detroit", "Michigan", "3801", "US-Canada Border", 42.3314, -83.0458),
        ("Buffalo-Niagara Falls", "New York", "0901", "US-Canada Border", 42.8864, -78.8784),
        ("Blaine", "Washington", "3004", "US-Canada Border", 48.9937, -122.7471),
    ]
    measures = [
        "Trucks", "Truck Containers Loaded", "Truck Containers Empty",
        "Trains", "Rail Containers Loaded", "Buses",
    ]
    months = [date(2023, m, 1) for m in range(1, 13)] + [date(2024, m, 1) for m in range(1, 13)]

    rows: list[list[str]] = []
    for i in range(n_base):
        port_name, state, port_code, border, lat, lon = rng.choice(ports)
        dt = rng.choice(months)
        measure = rng.choice(measures)
        val = int(abs(rng.gauss(42000 if "Truck" in measure else 1800, 15000)))

        # Dirty injections
        p_code_out = port_code.lstrip("0") if rng.random() < 0.15 else port_code
        border_out = rng.choice(["US-Mexico", "us-mexico border", border]) if "Mexico" in border else border
        date_out = dt.strftime("%b %Y") if rng.random() < 0.18 else dt.strftime("%Y-%m-%dT00:00:00.000")
        val_out = "" if rng.random() < 0.04 else (f"-{val}" if rng.random() < 0.015 else f"{val:,}" if rng.random() < 0.08 else str(val))
        lat_out = str(lat + 200.0) if rng.random() < 0.015 else str(lat)  # Invalid latitude (>90)
        lon_out = "" if rng.random() < 0.02 else str(lon)
        point_out = f"POINT ({lon} {lat})" if rng.random() > 0.05 else ""

        rows.append([
            port_name, state, p_code_out, border_out, date_out,
            measure, val_out, lat_out, lon_out, point_out,
        ])

    dupes = [list(r) for r in rng.sample(rows, 20)]
    all_rows = rows + dupes
    rng.shuffle(all_rows)

    with output_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(BTS_COLUMNS)
        writer.writerows(all_rows)

    return {
        "base_rows": n_base,
        "duplicates_injected": len(dupes),
        "total_rows_written": len(all_rows),
    }


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    raw_dir = root / "data" / "raw"
    scms_stats = generate_scms_benchmark(raw_dir / "scms_logistics_raw.csv")
    bts_stats = generate_bts_benchmark(raw_dir / "border_crossing_raw.csv")
    print("SCMS benchmark generated:", scms_stats)
    print("BTS benchmark generated:", bts_stats)


if __name__ == "__main__":
    main()

