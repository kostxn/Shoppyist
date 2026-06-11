"""
pipeline/stage4_company_scores.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Stage 4: Company scoring from confirmed_company_donations

Scores each confirmed company entity (matched_name) independently.

Logic:
  For each matched_name × year:
    1. Pull all rows from confirmed_company_donations for that entity/year
       (deduplicated: highest sub_id per tran_id)
    2. Join each donation's cmte_id to pac_scores for that year
       (PAC path — must meet MIN_PERCENT_TRACKED + MIN_TRACKED_DOLLARS)
    3. For donations with no pac_scores row, check if cmte_id is a candidate
       principal campaign committee via stg_fec_cand_cmte_linkage.
       If so, use candidate score directly (percent_tracked = 100, spend = donation_amt).
       This is classified as spend_to_candidate_direct.
    4. Dollar-weighted average of all scored contributions → company issue score
    5. Track total spend, tracked spend, percent tracked, spend breakdown
    6. Write annual scores to company_scores_annual
    7. Pivot into company_scores_final
    8. Run money conservation check after all years

Changes from original:
  1. MIN_PERCENT_TRACKED / MIN_TRACKED_DOLLARS threshold constants replace
     hardcoded AND percent_tracked > 0 filter.
  2. Hybrid PAC deduplication uses explicit CASE sort key, not alphabetical
     pac_type ordering (fragile).
  3. Direct candidate committee scoring path added: donations to H/S/P-prefix
     committees with a scored candidate link are scored at 100% confidence
     and classified as spend_to_candidate_direct (a new column).
  4. Amendment deduplication applied at load time: DISTINCT ON (tran_id)
     keeping highest sub_id, matching the conservation check expectation.
  5. percent_tracked reflects the effective tracked fraction including
     candidate-direct donations.
  6. spend_to_candidate_direct added to DDL and scoring output.
  7. Conservation check runs after all years complete.
"""

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import numpy as np
import pandas as pd

from config import SCHEMA, ISSUES, SCORE_YEARS, TBL_PAC_SCORES, TBL_PIPELINE_LOG, TBL_CANDIDATE_SCORE_MAP
from utils.db import get_conn, cursor, execute_values
from utils.logging_setup import get_logger

log = get_logger(__name__)

TBL_COMPANY_ANNUAL = "company_scores_annual"
TBL_COMPANY_FINAL  = "company_scores_final"
VIEW_ANALYST       = "vw_company_scores"

# ── Threshold constants ───────────────────────────────────────────────────────
MIN_PERCENT_TRACKED  = 5.0
MIN_TRACKED_DOLLARS  = 5_000.0


# ── DDL ───────────────────────────────────────────────────────────────────────

DDL_ANNUAL = f"""
CREATE TABLE IF NOT EXISTS {SCHEMA}.{TBL_COMPANY_ANNUAL} (
    id                          SERIAL PRIMARY KEY,
    matched_name                TEXT        NOT NULL,
    ticker                      TEXT,
    score_year                  INTEGER     NOT NULL,
    abortion_score              NUMERIC,
    gun_score                   NUMERIC,
    union_score                 NUMERIC,
    environment_score           NUMERIC,
    total_donations             INTEGER,
    total_spend                 NUMERIC,
    tracked_spend               NUMERIC,
    percent_tracked             NUMERIC,
    spend_to_super_pac          NUMERIC,
    spend_to_pac                NUMERIC,
    spend_to_hybrid             NUMERIC,
    spend_to_candidate_direct   NUMERIC,    -- donations to candidate PCCs (scored at 100%)
    unique_pacs_donated_to      INTEGER,
    scored_at                   TIMESTAMP   DEFAULT NOW(),
    UNIQUE (matched_name, score_year)
);
"""

DDL_FINAL = f"""
CREATE TABLE IF NOT EXISTS {SCHEMA}.{TBL_COMPANY_FINAL} (
    id                      SERIAL PRIMARY KEY,
    matched_name            TEXT        NOT NULL UNIQUE,
    ticker                  TEXT,
    abortion_2014   NUMERIC, gun_2014   NUMERIC, union_2014   NUMERIC, env_2014   NUMERIC, tracked_2014   NUMERIC,
    abortion_2015   NUMERIC, gun_2015   NUMERIC, union_2015   NUMERIC, env_2015   NUMERIC, tracked_2015   NUMERIC,
    abortion_2016   NUMERIC, gun_2016   NUMERIC, union_2016   NUMERIC, env_2016   NUMERIC, tracked_2016   NUMERIC,
    abortion_2017   NUMERIC, gun_2017   NUMERIC, union_2017   NUMERIC, env_2017   NUMERIC, tracked_2017   NUMERIC,
    abortion_2018   NUMERIC, gun_2018   NUMERIC, union_2018   NUMERIC, env_2018   NUMERIC, tracked_2018   NUMERIC,
    abortion_2019   NUMERIC, gun_2019   NUMERIC, union_2019   NUMERIC, env_2019   NUMERIC, tracked_2019   NUMERIC,
    abortion_2020   NUMERIC, gun_2020   NUMERIC, union_2020   NUMERIC, env_2020   NUMERIC, tracked_2020   NUMERIC,
    abortion_2021   NUMERIC, gun_2021   NUMERIC, union_2021   NUMERIC, env_2021   NUMERIC, tracked_2021   NUMERIC,
    abortion_2022   NUMERIC, gun_2022   NUMERIC, union_2022   NUMERIC, env_2022   NUMERIC, tracked_2022   NUMERIC,
    abortion_2023   NUMERIC, gun_2023   NUMERIC, union_2023   NUMERIC, env_2023   NUMERIC, tracked_2023   NUMERIC,
    abortion_2024   NUMERIC, gun_2024   NUMERIC, union_2024   NUMERIC, env_2024   NUMERIC, tracked_2024   NUMERIC,
    abortion_lifetime       NUMERIC,
    gun_lifetime            NUMERIC,
    union_lifetime          NUMERIC,
    environment_lifetime    NUMERIC,
    first_donation_year     INTEGER,
    last_donation_year      INTEGER,
    total_years_active      INTEGER,
    total_spend_all_years   NUMERIC,
    avg_annual_spend        NUMERIC,
    scored_at               TIMESTAMP   DEFAULT NOW()
);
"""

DDL_VIEW = f"""
CREATE OR REPLACE VIEW {SCHEMA}.{VIEW_ANALYST} AS
SELECT
    a.matched_name,
    a.ticker,
    a.score_year,
    ROUND(a.abortion_score::NUMERIC,     2) AS abortion_score,
    ROUND(a.gun_score::NUMERIC,          2) AS gun_score,
    ROUND(a.union_score::NUMERIC,        2) AS union_score,
    ROUND(a.environment_score::NUMERIC,  2) AS environment_score,
    ROUND(a.percent_tracked::NUMERIC,    1) AS percent_tracked,
    CASE
        WHEN a.percent_tracked >= 50 THEN 'high'
        WHEN a.percent_tracked >= 20 THEN 'medium'
        WHEN a.percent_tracked >  0  THEN 'low'
        ELSE 'unscored'
    END AS score_confidence,
    a.total_donations,
    a.total_spend,
    a.tracked_spend,
    a.unique_pacs_donated_to,
    a.spend_to_pac,
    a.spend_to_super_pac,
    a.spend_to_hybrid,
    a.spend_to_candidate_direct,
    ROUND(f.abortion_lifetime::NUMERIC,     2) AS abortion_lifetime,
    ROUND(f.gun_lifetime::NUMERIC,          2) AS gun_lifetime,
    ROUND(f.union_lifetime::NUMERIC,        2) AS union_lifetime,
    ROUND(f.environment_lifetime::NUMERIC,  2) AS environment_lifetime,
    f.first_donation_year,
    f.last_donation_year,
    f.total_years_active,
    f.total_spend_all_years,
    f.avg_annual_spend,
    a.scored_at
FROM {SCHEMA}.{TBL_COMPANY_ANNUAL} a
LEFT JOIN {SCHEMA}.{TBL_COMPANY_FINAL} f ON a.matched_name = f.matched_name
ORDER BY a.matched_name, a.score_year;
"""



def _load_pac_scores_for_year(conn, year: int) -> pd.DataFrame:
    """
    Load qualifying PAC scores for a year, indexed by cmte_id.
    Threshold filter: percent_tracked >= MIN_PERCENT_TRACKED
                  AND tracked_spend   >= MIN_TRACKED_DOLLARS.
    Hybrid dedup: explicit sort key prefers super_pac over pac (not alphabetical).
    """
    with cursor(conn) as cur:
        cur.execute(f"""
            SELECT cmte_id, pac_type, is_hybrid,
                   abortion_score, gun_score, union_score, environment_score,
                   percent_tracked
            FROM {SCHEMA}.{TBL_PAC_SCORES}
            WHERE score_year = %s
              AND NOT is_dangling
              AND percent_tracked >= %s
              AND tracked_spend   >= %s
        """, (year, MIN_PERCENT_TRACKED, MIN_TRACKED_DOLLARS))
        rows = cur.fetchall()

    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows)
    for col in ISSUES:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["percent_tracked"] = pd.to_numeric(df["percent_tracked"], errors="coerce")
    df["is_hybrid"]       = df["is_hybrid"].fillna(False)

    # Explicit sort key: super_pac = 0, pac = 1 → keep super_pac for hybrids
    df["_type_sort"] = df["pac_type"].map({"super_pac": 0, "pac": 1}).fillna(1)
    df = (df.sort_values("_type_sort")
            .drop_duplicates(subset=["cmte_id"], keep="first")
            .drop(columns=["_type_sort"])
            .set_index("cmte_id"))
    return df


def _load_candidate_direct_scores(conn, year: int) -> pd.DataFrame:
    """
    Load candidate scores for use in the direct candidate committee path.
    Returns a DataFrame indexed by cmte_id (the PCC committee ID) with
    ISSUES columns, for all PCCs linked to scored candidates in this year.
    Deterministic dedup: highest match_score wins per cand_id.
    """
    with cursor(conn) as cur:
        cur.execute(f"""
            SELECT DISTINCT ON (l.cmte_id)
                l.cmte_id,
                s.abortion_score,
                s.gun_score,
                s.union_score,
                s.environment_score
            FROM {SCHEMA}.stg_fec_cand_cmte_linkage l
            JOIN (
                SELECT DISTINCT ON (cand_id)
                    cand_id,
                    abortion_score, gun_score, union_score, environment_score
                FROM {SCHEMA}.{TBL_CANDIDATE_SCORE_MAP}
                WHERE year = %s
                ORDER BY cand_id, match_score DESC
            ) s ON l.cand_id = s.cand_id
            ORDER BY l.cmte_id
        """, (year,))
        rows = cur.fetchall()

    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows).set_index("cmte_id")
    for col in ISSUES:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def _load_company_donations_for_year(conn, year: int) -> pd.DataFrame:
    """
    Load confirmed company donations for a year, deduplicated.
    Deduplication: DISTINCT ON (tran_id) keeping highest sub_id.
    This ensures the conservation check and scoring use the same universe.
    """
    with cursor(conn) as cur:
        cur.execute(f"""
            SELECT
                matched_name,
                ticker,
                cmte_id,
                transaction_amt::numeric AS amt
            FROM (
                SELECT DISTINCT ON (tran_id)
                    matched_name, ticker, cmte_id,
                    transaction_amt, sub_id
                FROM {SCHEMA}.confirmed_company_donations
                WHERE EXTRACT(YEAR FROM TO_DATE(transaction_dt, 'MMDDYYYY')) = %s
                  AND matched_name IS NOT NULL
                  AND TRIM(matched_name) != ''
                  AND cmte_id IS NOT NULL
                  AND TRIM(cmte_id) != ''
                  AND transaction_amt::numeric > 0
                ORDER BY tran_id, sub_id DESC
            ) deduped
        """, (year,))
        rows = cur.fetchall()

    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows)
    df["amt"] = df["amt"].apply(float)
    return df



def _score_companies_for_year(year: int, conn) -> list[dict]:
    pac_scores    = _load_pac_scores_for_year(conn, year)
    cand_direct   = _load_candidate_direct_scores(conn, year)
    donations     = _load_company_donations_for_year(conn, year)

    if donations.empty:
        log.warning(f"  Year {year}: no confirmed company donations found")
        return []
    if pac_scores.empty and cand_direct.empty:
        log.warning(f"  Year {year}: no PAC or candidate scores available")
        return []

    log.info(
        f"  Year {year}: {donations['matched_name'].nunique():,} companies | "
        f"{len(donations):,} donation rows | "
        f"{len(pac_scores):,} qualifying PAC scores | "
        f"{len(cand_direct):,} direct candidate PCCs"
    )

    results = []
    for matched_name, group in donations.groupby("matched_name"):
        ticker      = group["ticker"].mode().iloc[0] if group["ticker"].notna().any() else None
        total_spend = float(group["amt"].sum())
        total_dons  = len(group)
        unique_pacs = group["cmte_id"].nunique()

        pac_cols = ISSUES + ["pac_type", "is_hybrid", "percent_tracked"]
        available_pac_cols = [c for c in pac_cols if c in pac_scores.columns]
        merged_pac = group.join(pac_scores[available_pac_cols], on="cmte_id", how="inner")


        unmatched = group[~group["cmte_id"].isin(pac_scores.index)].copy()
        merged_cand = unmatched.join(cand_direct[ISSUES], on="cmte_id", how="inner")


        if not merged_cand.empty:
            merged_cand = merged_cand.copy()
            merged_cand["pac_type"]       = "candidate_direct"
            merged_cand["is_hybrid"]      = False
            merged_cand["percent_tracked"] = 100.0

        all_scored = pd.concat(
            [merged_pac, merged_cand] if not merged_cand.empty else [merged_pac],
            ignore_index=True,
        )

        tracked_spend = float(all_scored["amt"].sum()) if not all_scored.empty else 0.0
        pct_tracked   = round(tracked_spend / total_spend * 100, 4) if total_spend > 0 else 0.0

        spend_super  = float(merged_pac.loc[
            merged_pac["pac_type"] == "super_pac", "amt"].sum()) if not merged_pac.empty else 0.0
        spend_pac    = float(merged_pac.loc[
            (merged_pac["pac_type"] == "pac") &
            (~merged_pac["is_hybrid"]), "amt"].sum()) if not merged_pac.empty else 0.0
        spend_hybrid = float(merged_pac.loc[
            merged_pac["is_hybrid"], "amt"].sum()) if not merged_pac.empty else 0.0
        spend_cand_direct = float(merged_cand["amt"].sum()) if not merged_cand.empty else 0.0

        issue_scores = {}
        for issue in ISSUES:
            if all_scored.empty:
                issue_scores[issue] = None
                continue
            valid = all_scored[all_scored[issue].notna()].copy()
            if valid.empty:
                issue_scores[issue] = None
            else:
                issue_scores[issue] = round(
                    min(max(float(np.average(valid[issue], weights=valid["amt"])), 0.0), 100.0),
                    4,
                )

        results.append({
            "matched_name":             matched_name,
            "ticker":                   ticker,
            "score_year":               year,
            **issue_scores,
            "total_donations":          total_dons,
            "total_spend":              total_spend,
            "tracked_spend":            tracked_spend,
            "percent_tracked":          pct_tracked,
            "spend_to_super_pac":       spend_super,
            "spend_to_pac":             spend_pac,
            "spend_to_hybrid":          spend_hybrid,
            "spend_to_candidate_direct": spend_cand_direct,
            "unique_pacs_donated_to":   unique_pacs,
        })

    return results



def _build_final_table(conn):
    log.info("Building final company scores table...")

    with cursor(conn) as cur:
        cur.execute(f"""
            SELECT matched_name, ticker, score_year,
                   abortion_score, gun_score, union_score, environment_score,
                   percent_tracked, total_spend
            FROM {SCHEMA}.{TBL_COMPANY_ANNUAL}
            ORDER BY matched_name, score_year
        """)
        rows = cur.fetchall()

    if not rows:
        log.warning("No annual scores found — skipping final table build")
        return

    df = pd.DataFrame(rows)
    for col in ISSUES + ["percent_tracked", "total_spend"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    final_rows = []
    for matched_name, grp in df.groupby("matched_name"):
        ticker = grp["ticker"].dropna().mode().iloc[0] if grp["ticker"].notna().any() else None
        row    = {"matched_name": matched_name, "ticker": ticker}

        for year in SCORE_YEARS:
            yr = grp[grp["score_year"] == year]
            for issue in ISSUES:
                short = issue.replace("_score", "").replace("environment", "env")
                row[f"{short}_{year}"] = (
                    float(yr[issue].iloc[0])
                    if not yr.empty and pd.notna(yr[issue].iloc[0])
                    else None
                )
            row[f"tracked_{year}"] = (
                float(yr["percent_tracked"].iloc[0]) if not yr.empty else None
            )

        for issue in ISSUES:
            valid = grp[grp[issue].notna() & grp["total_spend"].notna()]
            short = issue.replace("_score", "")
            row[f"{short}_lifetime"] = (
                round(float(np.average(valid[issue], weights=valid["total_spend"])), 4)
                if not valid.empty else None
            )

        row["first_donation_year"]   = int(grp["score_year"].min())
        row["last_donation_year"]    = int(grp["score_year"].max())
        row["total_years_active"]    = int(grp["score_year"].nunique())
        row["total_spend_all_years"] = float(grp["total_spend"].sum())
        row["avg_annual_spend"]      = round(float(grp["total_spend"].mean()), 2)
        final_rows.append(row)

    with cursor(conn) as cur:
        cur.execute(f"TRUNCATE {SCHEMA}.{TBL_COMPANY_FINAL}")

    sql = f"""
        INSERT INTO {SCHEMA}.{TBL_COMPANY_FINAL} (
            matched_name, ticker,
            abortion_2014, gun_2014, union_2014, env_2014, tracked_2014,
            abortion_2015, gun_2015, union_2015, env_2015, tracked_2015,
            abortion_2016, gun_2016, union_2016, env_2016, tracked_2016,
            abortion_2017, gun_2017, union_2017, env_2017, tracked_2017,
            abortion_2018, gun_2018, union_2018, env_2018, tracked_2018,
            abortion_2019, gun_2019, union_2019, env_2019, tracked_2019,
            abortion_2020, gun_2020, union_2020, env_2020, tracked_2020,
            abortion_2021, gun_2021, union_2021, env_2021, tracked_2021,
            abortion_2022, gun_2022, union_2022, env_2022, tracked_2022,
            abortion_2023, gun_2023, union_2023, env_2023, tracked_2023,
            abortion_2024, gun_2024, union_2024, env_2024, tracked_2024,
            abortion_lifetime, gun_lifetime, union_lifetime, environment_lifetime,
            first_donation_year, last_donation_year, total_years_active,
            total_spend_all_years, avg_annual_spend
        ) VALUES %s
        ON CONFLICT (matched_name) DO UPDATE SET
            ticker                = EXCLUDED.ticker,
            abortion_2014 = EXCLUDED.abortion_2014, gun_2014 = EXCLUDED.gun_2014,
            union_2014 = EXCLUDED.union_2014, env_2014 = EXCLUDED.env_2014,
            tracked_2014 = EXCLUDED.tracked_2014,
            abortion_2015 = EXCLUDED.abortion_2015, gun_2015 = EXCLUDED.gun_2015,
            union_2015 = EXCLUDED.union_2015, env_2015 = EXCLUDED.env_2015,
            tracked_2015 = EXCLUDED.tracked_2015,
            abortion_2016 = EXCLUDED.abortion_2016, gun_2016 = EXCLUDED.gun_2016,
            union_2016 = EXCLUDED.union_2016, env_2016 = EXCLUDED.env_2016,
            tracked_2016 = EXCLUDED.tracked_2016,
            abortion_2017 = EXCLUDED.abortion_2017, gun_2017 = EXCLUDED.gun_2017,
            union_2017 = EXCLUDED.union_2017, env_2017 = EXCLUDED.env_2017,
            tracked_2017 = EXCLUDED.tracked_2017,
            abortion_2018 = EXCLUDED.abortion_2018, gun_2018 = EXCLUDED.gun_2018,
            union_2018 = EXCLUDED.union_2018, env_2018 = EXCLUDED.env_2018,
            tracked_2018 = EXCLUDED.tracked_2018,
            abortion_2019 = EXCLUDED.abortion_2019, gun_2019 = EXCLUDED.gun_2019,
            union_2019 = EXCLUDED.union_2019, env_2019 = EXCLUDED.env_2019,
            tracked_2019 = EXCLUDED.tracked_2019,
            abortion_2020 = EXCLUDED.abortion_2020, gun_2020 = EXCLUDED.gun_2020,
            union_2020 = EXCLUDED.union_2020, env_2020 = EXCLUDED.env_2020,
            tracked_2020 = EXCLUDED.tracked_2020,
            abortion_2021 = EXCLUDED.abortion_2021, gun_2021 = EXCLUDED.gun_2021,
            union_2021 = EXCLUDED.union_2021, env_2021 = EXCLUDED.env_2021,
            tracked_2021 = EXCLUDED.tracked_2021,
            abortion_2022 = EXCLUDED.abortion_2022, gun_2022 = EXCLUDED.gun_2022,
            union_2022 = EXCLUDED.union_2022, env_2022 = EXCLUDED.env_2022,
            tracked_2022 = EXCLUDED.tracked_2022,
            abortion_2023 = EXCLUDED.abortion_2023, gun_2023 = EXCLUDED.gun_2023,
            union_2023 = EXCLUDED.union_2023, env_2023 = EXCLUDED.env_2023,
            tracked_2023 = EXCLUDED.tracked_2023,
            abortion_2024 = EXCLUDED.abortion_2024, gun_2024 = EXCLUDED.gun_2024,
            union_2024 = EXCLUDED.union_2024, env_2024 = EXCLUDED.env_2024,
            tracked_2024 = EXCLUDED.tracked_2024,
            abortion_lifetime = EXCLUDED.abortion_lifetime,
            gun_lifetime = EXCLUDED.gun_lifetime,
            union_lifetime = EXCLUDED.union_lifetime,
            environment_lifetime = EXCLUDED.environment_lifetime,
            first_donation_year = EXCLUDED.first_donation_year,
            last_donation_year = EXCLUDED.last_donation_year,
            total_years_active = EXCLUDED.total_years_active,
            total_spend_all_years = EXCLUDED.total_spend_all_years,
            avg_annual_spend = EXCLUDED.avg_annual_spend,
            scored_at = NOW()
    """
    tuples = []
    for r in final_rows:
        tuples.append((
            r["matched_name"], r["ticker"],
            r.get("abortion_2014"), r.get("gun_2014"), r.get("union_2014"),
            r.get("env_2014"),      r.get("tracked_2014"),
            r.get("abortion_2015"), r.get("gun_2015"), r.get("union_2015"),
            r.get("env_2015"),      r.get("tracked_2015"),
            r.get("abortion_2016"), r.get("gun_2016"), r.get("union_2016"),
            r.get("env_2016"),      r.get("tracked_2016"),
            r.get("abortion_2017"), r.get("gun_2017"), r.get("union_2017"),
            r.get("env_2017"),      r.get("tracked_2017"),
            r.get("abortion_2018"), r.get("gun_2018"), r.get("union_2018"),
            r.get("env_2018"),      r.get("tracked_2018"),
            r.get("abortion_2019"), r.get("gun_2019"), r.get("union_2019"),
            r.get("env_2019"),      r.get("tracked_2019"),
            r.get("abortion_2020"), r.get("gun_2020"), r.get("union_2020"),
            r.get("env_2020"),      r.get("tracked_2020"),
            r.get("abortion_2021"), r.get("gun_2021"), r.get("union_2021"),
            r.get("env_2021"),      r.get("tracked_2021"),
            r.get("abortion_2022"), r.get("gun_2022"), r.get("union_2022"),
            r.get("env_2022"),      r.get("tracked_2022"),
            r.get("abortion_2023"), r.get("gun_2023"), r.get("union_2023"),
            r.get("env_2023"),      r.get("tracked_2023"),
            r.get("abortion_2024"), r.get("gun_2024"), r.get("union_2024"),
            r.get("env_2024"),      r.get("tracked_2024"),
            r.get("abortion_lifetime"), r.get("gun_lifetime"),
            r.get("union_lifetime"),    r.get("environment_lifetime"),
            r["first_donation_year"],   r["last_donation_year"],
            r["total_years_active"],    r["total_spend_all_years"],
            r["avg_annual_spend"],
        ))
    execute_values(conn, sql, tuples)
    log.info(f"  Wrote {len(tuples):,} rows to {TBL_COMPANY_FINAL}")



def _write_annual_scores(conn, rows: list[dict]):
    if not rows:
        return
    sql = f"""
        INSERT INTO {SCHEMA}.{TBL_COMPANY_ANNUAL}
          (matched_name, ticker, score_year,
           abortion_score, gun_score, union_score, environment_score,
           total_donations, total_spend, tracked_spend, percent_tracked,
           spend_to_super_pac, spend_to_pac, spend_to_hybrid,
           spend_to_candidate_direct, unique_pacs_donated_to)
        VALUES %s
        ON CONFLICT (matched_name, score_year) DO UPDATE SET
          ticker                   = EXCLUDED.ticker,
          abortion_score           = EXCLUDED.abortion_score,
          gun_score                = EXCLUDED.gun_score,
          union_score              = EXCLUDED.union_score,
          environment_score        = EXCLUDED.environment_score,
          total_donations          = EXCLUDED.total_donations,
          total_spend              = EXCLUDED.total_spend,
          tracked_spend            = EXCLUDED.tracked_spend,
          percent_tracked          = EXCLUDED.percent_tracked,
          spend_to_super_pac       = EXCLUDED.spend_to_super_pac,
          spend_to_pac             = EXCLUDED.spend_to_pac,
          spend_to_hybrid          = EXCLUDED.spend_to_hybrid,
          spend_to_candidate_direct = EXCLUDED.spend_to_candidate_direct,
          unique_pacs_donated_to   = EXCLUDED.unique_pacs_donated_to,
          scored_at                = NOW()
    """
    execute_values(conn, sql, [
        (r["matched_name"], r["ticker"], r["score_year"],
         r["abortion_score"], r["gun_score"], r["union_score"], r["environment_score"],
         r["total_donations"], r["total_spend"], r["tracked_spend"], r["percent_tracked"],
         r["spend_to_super_pac"], r["spend_to_pac"], r["spend_to_hybrid"],
         r["spend_to_candidate_direct"], r["unique_pacs_donated_to"])
        for r in rows
    ])
    log.info(f"  Wrote {len(rows):,} annual score rows")



def run(years: list[int] = None):
    years = years or SCORE_YEARS
    conn  = get_conn()

    log.info("── Stage 4: Company scoring ──")

    with cursor(conn) as cur:
        cur.execute(f"DROP TABLE IF EXISTS {SCHEMA}.{TBL_COMPANY_ANNUAL} CASCADE")
        cur.execute(f"DROP TABLE IF EXISTS {SCHEMA}.{TBL_COMPANY_FINAL} CASCADE")
        cur.execute(DDL_ANNUAL)
        cur.execute(DDL_FINAL)

    all_rows = []
    for year in years:
        log.info(f"  Scoring companies for year {year}...")
        rows = _score_companies_for_year(year, conn)
        _write_annual_scores(conn, rows)
        all_rows.extend(rows)
        log.info(f"  Year {year}: {len(rows):,} companies scored")

    _build_final_table(conn)

    with cursor(conn) as cur:
        cur.execute(DDL_VIEW)

    with cursor(conn) as cur:
        cur.execute(f"""
            INSERT INTO {SCHEMA}.{TBL_PIPELINE_LOG}
              (stage, score_year, pacs_scored, pacs_dangling, dangling_pct, notes)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, ("stage4_company_scores", None, len(all_rows), 0, 0.0,
              f"years={years}, grouped_by=matched_name"))

    from pipeline.conservation import check_stage4
    for year in years:
        check_stage4(conn, year)

    conn.close()
    log.info("Stage 4 complete.")


if __name__ == "__main__":
    from utils.logging_setup import setup_logging
    import argparse
    setup_logging()
    parser = argparse.ArgumentParser()
    parser.add_argument("--years", nargs="+", type=int, default=None)
    args = parser.parse_args()
    run(years=args.years)