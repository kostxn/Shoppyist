# Postgres FEC Bulk Import

This adds a disk-backed import path for the large FEC bulk text files.

## 1. Create a database

```bash
createdb shoppyist
```

If you already have a database, use that name or a `DATABASE_URL`.

## 2. Import raw FEC files

Import one cycle first:

```bash
python3 scripts/import_fec_to_postgres.py --dbname shoppyist --cycles 2018 --types itcont cn ccl cm pas2
```

Import the current scoring window:

```bash
python3 scripts/import_fec_to_postgres.py --dbname shoppyist --cycles 2018 2020 2022 2024
```

The loader:

- Creates the raw schema from `sql/postgres/001_fec_raw_schema.sql`.
- Finds files in `data/raw/fec/<cycle>/`.
- Extracts ZIP files to `data/cache/postgres_extract/` only when needed.
- Uses client-side `psql \copy`, so Postgres does not need direct access to the repo files.
- Deletes and reloads each requested cycle/type by default, making reruns idempotent.

Use `--append` if you intentionally want to append instead.

## 3. Build clean tables

```bash
psql -d shoppyist -v ON_ERROR_STOP=1 -f sql/postgres/002_fec_clean_tables.sql
```

The main clean table for individual contributions is:

```sql
SELECT cycle, count(*)
FROM shoppyist.fec_individual_contributions_clean
GROUP BY cycle
ORDER BY cycle;
```

## 4. Export CSVs if needed

```bash
psql -d shoppyist -f sql/postgres/003_export_pipeline_csvs.sql
```

This writes:

- `data/clean/fec_contributions_from_postgres.csv`
- `data/clean/candidates_from_postgres.csv`
- `data/clean/candidate_committee_linkages_from_postgres.csv`
- `data/clean/committees_from_postgres.csv`

## Notes

- Raw columns are imported as `text` to avoid failing on historical formatting issues.
- Clean SQL casts amounts and dates after filtering.
- Refund reconciliation is staged as `shoppyist.fec_refunds_clean`, but it is not netted into `fec_individual_contributions_clean` yet.
- Company matching is still handled by the existing Python pipeline.
