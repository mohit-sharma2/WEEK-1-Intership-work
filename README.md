# Week 1: Data Collection and Cleaning Strategies in Logistics

Modular Python pipeline for resilient logistics data ingestion, schema profiling, domain-aware cleaning, automated verification, and executive `.docx` report generation.

## Repository Layout

- `src/generate_benchmark_sample.py`: Deterministic benchmark generator modeling the 33-column USAID SCMS Delivery History schema and 10-column US DOT BTS Border Crossing (`keg4-3bc2`) schema.
- `src/collect_and_preview.py`: Resilient Socrata API paginated fetcher + encoding-safe CSV reader and exploratory data profiler (`data/reports/profiling_summary.json`).
- `src/logistics_cleaner.py`: Domain-aware data cleaning pipeline (`data/cleaned/*.csv`, `data/reports/cleaning_audit.json`).
- `src/generate_charts.py`: High-resolution PNG chart generator (`assets/*.png`) driven directly by live pipeline outputs.
- `src/build_report.py`: Builds `Week1_Logistics_Data_Collection_and_Cleaning_Report.docx`.
- `tests/test_logistics_cleaner.py`: Automated `unittest` suite verifying cleaning primitives and pipeline invariants.

## Reproduction

```powershell
python src/generate_benchmark_sample.py
python src/collect_and_preview.py
python src/logistics_cleaner.py
python -m unittest discover -s tests -v
python src/generate_charts.py
python src/build_report.py
```

