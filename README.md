# Shoppyist Company Score Pipeline

This repository contains the clean submission version of the Shoppyist company
score pipeline. It keeps the code, SQL, documentation, and small reference
files needed to explain and rerun the scoring process, while excluding raw FEC
bulk downloads and generated outputs that are too large for GitHub.

## What The Pipeline Produces

The pipeline creates company-level political issue scores from federal campaign
finance data. It combines:

- FEC individual contributions
- FEC candidate and committee metadata
- company-to-employer matching rules
- company PAC committee mappings
- candidate issue scorecards

The main final outputs are yearly company score CSVs such as:

```text
data/clean/company_scores_by_year/company_scores_2024.csv
```

Those outputs are generated files and are intentionally not committed.

## Repository Layout

```text
analysis/
  company_volatility_regression.R       Post-pipeline volatility regression and heatmap analysis

data/
  companies.txt                         Company universe
  company_aliases.csv                   Company/employer alias rules
  company_match_overrides.csv           Manual employer match corrections
  company_entity_flags.csv              Company-level scoring flags
  raw/                                  Small reference score sources only
  clean/scorecards/                     Normalized scorecard inputs

docs/
  methodology.md                        Scoring methodology
  postgres_fec_import.md                FEC/Postgres import notes
  project_guide.md                      Plain-English project walkthrough

scripts/
  import_fec_to_postgres.py             Loads local FEC bulk files into Postgres
  load_postgres_scoring_refs.py         Loads matched reference tables
  build_company_scores_by_year.py       Builds yearly company scores
  build_company_scores.py               Builds multi-cycle company scores
  join_tables.py                        CSV-based join path
  clean_utils.py                        Shared matching/cleaning helpers
  build_joint_issue_scorecard.py        Combines issue scorecard inputs

sql/postgres/
  001_fec_raw_schema.sql                Raw FEC table definitions
  002_fec_clean_tables.sql              Clean typed FEC tables
  003_export_pipeline_csvs.sql          Optional CSV export layer
  004_scorecards.sql                    Scorecard tables/views
  004_scoring_input_tables.sql          Postgres scoring input tables
```

## Data Not Included

The raw FEC bulk files are not included because they are very large. Place them
locally under:

```text
data/raw/fec/<cycle>/
```

For example:

```text
data/raw/fec/2024/itcont.txt
data/raw/fec/2024/cm.txt
data/raw/fec/2024/cn.txt
data/raw/fec/2024/ccl.txt
data/raw/fec/2024/itpas2.txt
```

Generated outputs under `data/clean/`, `data/archive/`, `data/figures/`, and
`visualizations/` are also excluded from Git.

## Setup

Create a virtual environment and install dependencies:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Create a local Postgres database:

```bash
createdb shoppyist
```

If your database uses a connection URL, set:

```bash
export DATABASE_URL="postgresql://USER:PASSWORD@HOST:PORT/DBNAME"
```

## Run Order

Import local FEC bulk files:

```bash
python3 scripts/import_fec_to_postgres.py --dbname "${DATABASE_URL:-shoppyist}" --cycles 2018 2020 2022 2024
```

Build clean FEC tables:

```bash
psql "${DATABASE_URL:-shoppyist}" -v ON_ERROR_STOP=1 -f sql/postgres/002_fec_clean_tables.sql
```

Load normalized scorecard tables:

```bash
psql "${DATABASE_URL:-shoppyist}" -v ON_ERROR_STOP=1 -f sql/postgres/004_scorecards.sql
```

Load pipeline reference tables used by the Postgres scoring inputs:

```bash
python3 scripts/load_postgres_scoring_refs.py --dbname "${DATABASE_URL:-shoppyist}"
```

Build Postgres-backed scoring input tables:

```bash
psql "${DATABASE_URL:-shoppyist}" -v ON_ERROR_STOP=1 -f sql/postgres/004_scoring_input_tables.sql
```

Build yearly company scores:

```bash
python3 scripts/build_company_scores_by_year.py --source postgres --dbname "${DATABASE_URL:-shoppyist}" --years 2018 2020 2022 2024
```

## Optional Volatility Analysis

The `analysis/company_volatility_regression.R` script is a post-pipeline R
analysis. It reads four final score CSVs, combines them across election cycles,
creates lagged issue-score changes, runs a volatility regression, and builds a
heatmap of companies with the largest ideological shifts.

The script expects these files in the R working directory:

```text
2018_company_final_scores.csv
2020_company_final_scores.csv
2022_company_final_scores.csv
2024_company_final_scores.csv
```

If using the yearly pipeline outputs directly, copy or rename:

```text
data/clean/company_scores_by_year/company_scores_2018.csv
data/clean/company_scores_by_year/company_scores_2020.csv
data/clean/company_scores_by_year/company_scores_2022.csv
data/clean/company_scores_by_year/company_scores_2024.csv
```

to the corresponding `*_company_final_scores.csv` names before running the R
script.

The R script uses `dplyr`, `readr`, and `ggplot2`.

## Notes

- `DATABASE_URL` is optional if your local database is named `shoppyist`.
- The SQL path is the preferred path for large FEC files.
- The CSV join path is retained for transparency and smaller local experiments.
- Final scores are evidence-based estimates from donation patterns, not proof
  of official company political positions.
