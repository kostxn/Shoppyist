"""
pipeline/stage5_modeling_features.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Stage 5: Build donation_modeling_features

One row per individual donation from confirmed_company_donations,
enriched with every available feature from FEC, GLEIF, and SEC sources.

Sources joined:
  confirmed_company_donations   — base donation rows
  pac_scores                    — PAC/Super PAC issue scores at year of donation
  stg_fec_committee             — committee metadata (type, party, org type)
  stg_fec_cand_cmte_linkage     — bridge from committee to candidate
  stg_fec_candidate             — candidate metadata (office, party, state)
  ref_candidate_score_map       — candidate issue scores at year of donation
  enriched_gleif_sec_data       — LEI, FIGI, SIC, parent entity identifiers
  stg_sec_submissions           — SEC company metadata (SIC, state, CIK)

Built year by year to manage memory on 8.7M rows.
Indices created after full load for query performance.

Output table: donation_modeling_features
"""

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from config import SCHEMA, SCORE_YEARS, TBL_PAC_SCORES, TBL_CANDIDATE_SCORE_MAP, TBL_PIPELINE_LOG
from utils.db import get_conn, cursor
from utils.logging_setup import get_logger

log = get_logger(__name__)

TBL_FEATURES = "donation_modeling_features"


# ── DDL ───────────────────────────────────────────────────────────────────────

DDL_TABLE = f"""
CREATE TABLE {SCHEMA}.{TBL_FEATURES} (

    -- ── Donation ─────────────────────────────────────────────────────────────
    transaction_dt              DATE,
    transaction_amt             NUMERIC,
    donation_year               INTEGER,
    amndt_ind                   TEXT,           -- 'A' = amendment, 'O' = original
    transaction_tp              TEXT,           -- '15' | '15E' | '22Y'

    -- ── Donor ────────────────────────────────────────────────────────────────
    donor_state                 TEXT,

    -- ── Company match ────────────────────────────────────────────────────────
    original_employer           TEXT,
    matched_name                TEXT,
    ticker                      TEXT,
    match_confidence            TEXT,
    match_tier                  TEXT,

    -- ── Recipient committee ───────────────────────────────────────────────────
    cmte_id                     TEXT,
    cmte_name                   TEXT,
    cmte_type                   TEXT,           -- FEC cmte_tp code
    cmte_party                  TEXT,           -- FEC cmte_pty_affiliation
    cmte_org_type               TEXT,           -- FEC org_tp (corp, union, etc)

    -- ── PAC scoring at year of donation ──────────────────────────────────────
    pac_type                    TEXT,           -- 'pac' | 'super_pac'
    pac_is_hybrid               BOOLEAN,
    pac_is_dangling             BOOLEAN,
    pac_abortion_score          NUMERIC,
    pac_gun_score               NUMERIC,
    pac_union_score             NUMERIC,
    pac_environment_score       NUMERIC,
    pac_percent_tracked         NUMERIC,
    pac_total_spend_year        NUMERIC,
    pac_support_oppose_ratio    NUMERIC,        -- Super PACs only
    pac_score_confidence        TEXT,           -- 'high' | 'medium' | 'low' | 'unscored'

    -- ── Candidate (where donation links to a specific candidate) ─────────────
    cand_id                     TEXT,
    cand_party                  TEXT,
    cand_office                 TEXT,           -- H/S/P
    cand_office_state           TEXT,
    cand_abortion_score         NUMERIC,
    cand_gun_score              NUMERIC,
    cand_union_score            NUMERIC,
    cand_environment_score      NUMERIC,

    -- ── Company entity (GLEIF / SEC) ─────────────────────────────────────────
    lei                         TEXT,
    figi                        TEXT,
    cik                         TEXT,
    sic_code                    TEXT,
    hq_state                    TEXT,
    hq_country                  TEXT,
    ultimate_parent_lei         TEXT
);
"""

DDL_INDICES = f"""
CREATE INDEX IF NOT EXISTS idx_dmf_ticker        ON {SCHEMA}.{TBL_FEATURES} (ticker);
CREATE INDEX IF NOT EXISTS idx_dmf_matched_name  ON {SCHEMA}.{TBL_FEATURES} (matched_name);
CREATE INDEX IF NOT EXISTS idx_dmf_tran_dt       ON {SCHEMA}.{TBL_FEATURES} (transaction_dt);
CREATE INDEX IF NOT EXISTS idx_dmf_donation_year ON {SCHEMA}.{TBL_FEATURES} (donation_year);
CREATE INDEX IF NOT EXISTS idx_dmf_cmte_id       ON {SCHEMA}.{TBL_FEATURES} (cmte_id);
CREATE INDEX IF NOT EXISTS idx_dmf_cand_id       ON {SCHEMA}.{TBL_FEATURES} (cand_id);
CREATE INDEX IF NOT EXISTS idx_dmf_pac_type      ON {SCHEMA}.{TBL_FEATURES} (pac_type);
CREATE INDEX IF NOT EXISTS idx_dmf_sic_code      ON {SCHEMA}.{TBL_FEATURES} (sic_code);
CREATE INDEX IF NOT EXISTS idx_dmf_lei           ON {SCHEMA}.{TBL_FEATURES} (lei);
CREATE INDEX IF NOT EXISTS idx_dmf_ticker_year   ON {SCHEMA}.{TBL_FEATURES} (ticker, donation_year);
"""


# ── Per-year insert ───────────────────────────────────────────────────────────

INSERT_SQL = f"""
INSERT INTO {SCHEMA}.{TBL_FEATURES}

WITH

-- Deduplicate pac_scores: for hybrid committees prefer super_pac row
pac AS (
    SELECT DISTINCT ON (cmte_id, score_year)
        cmte_id,
        cmte_nm                                         AS cmte_name,
        pac_type,
        is_hybrid                                       AS pac_is_hybrid,
        is_dangling                                     AS pac_is_dangling,
        ROUND(abortion_score::NUMERIC,    4)            AS pac_abortion_score,
        ROUND(gun_score::NUMERIC,         4)            AS pac_gun_score,
        ROUND(union_score::NUMERIC,       4)            AS pac_union_score,
        ROUND(environment_score::NUMERIC, 4)            AS pac_environment_score,
        ROUND(percent_tracked::NUMERIC,   4)            AS pac_percent_tracked,
        ROUND(total_spend::NUMERIC,       2)            AS pac_total_spend_year,
        ROUND(support_oppose_ratio::NUMERIC, 4)         AS pac_support_oppose_ratio,
        CASE
            WHEN percent_tracked >= 50 THEN 'high'
            WHEN percent_tracked >= 20 THEN 'medium'
            WHEN percent_tracked >  0  THEN 'low'
            ELSE 'unscored'
        END                                             AS pac_score_confidence
    FROM {SCHEMA}.{TBL_PAC_SCORES} ps
    LEFT JOIN {SCHEMA}.stg_fec_committee cm USING (cmte_id)
    WHERE score_year = %(year)s
    ORDER BY cmte_id, score_year,
             CASE WHEN pac_type = 'super_pac' THEN 0 ELSE 1 END
),

-- Candidate linkage: map committee → candidate for the year
cand_link AS (
    SELECT DISTINCT ON (cmte_id)
        l.cmte_id,
        c.cand_id,
        c.cand_pty_affiliation                          AS cand_party,
        c.cand_office,
        c.cand_office_st                                AS cand_office_state,
        s.abortion_score                                AS cand_abortion_score,
        s.gun_score                                     AS cand_gun_score,
        s.union_score                                   AS cand_union_score,
        s.environment_score                             AS cand_environment_score
    FROM {SCHEMA}.stg_fec_cand_cmte_linkage l
    JOIN {SCHEMA}.stg_fec_candidate c USING (cand_id)
    LEFT JOIN {SCHEMA}.{TBL_CANDIDATE_SCORE_MAP} s
           ON c.cand_id = s.cand_id AND s.year = %(year)s
    WHERE l.fec_election_yr = %(year_str)s
       OR l.cand_election_yr = %(year_str)s
    ORDER BY l.cmte_id,
             ABS(l.fec_election_yr::int - %(year)s) ASC NULLS LAST
),

-- Entity enrichment: join on lei first (covers tickerless subsidiaries),
-- fall back to ticker for public companies where lei may not be in confirmed_company_donations
entity AS (
    SELECT DISTINCT ON (e.ticker, e.lei)
        e.ticker,
        e.lei,
        e.figi,
        e.cik,
        COALESCE(e.sic_code, s.sic_code)               AS sic_code,
        COALESCE(e.hq_state, s.primary_state)           AS hq_state,
        e.hq_country,
        e.ultimate_parent_lei
    FROM {SCHEMA}.enriched_gleif_sec_data e
    LEFT JOIN {SCHEMA}.stg_sec_submissions s USING (ticker)
    ORDER BY e.ticker, e.lei
)

SELECT
    -- Donation
    TO_DATE(d.transaction_dt, 'MMDDYYYY'),
    d.transaction_amt::numeric,
    EXTRACT(YEAR FROM TO_DATE(d.transaction_dt, 'MMDDYYYY'))::integer   AS donation_year,
    d.amndt_ind,
    d.transaction_tp,

    -- Donor
    d.donor_state,

    -- Company match
    d.original_employer,
    d.matched_name,
    d.ticker,
    d.match_confidence,
    d.match_tier,

    -- Committee (FEC)
    d.cmte_id,
    COALESCE(p.cmte_name, cm.cmte_nm)                   AS cmte_name,
    cm.cmte_tp                                          AS cmte_type,
    cm.cmte_pty_affiliation                             AS cmte_party,
    cm.org_tp                                           AS cmte_org_type,

    -- PAC scores
    p.pac_type,
    p.pac_is_hybrid,
    p.pac_is_dangling,
    p.pac_abortion_score,
    p.pac_gun_score,
    p.pac_union_score,
    p.pac_environment_score,
    p.pac_percent_tracked,
    p.pac_total_spend_year,
    p.pac_support_oppose_ratio,
    p.pac_score_confidence,

    -- Candidate
    cl.cand_id,
    cl.cand_party,
    cl.cand_office,
    cl.cand_office_state,
    cl.cand_abortion_score,
    cl.cand_gun_score,
    cl.cand_union_score,
    cl.cand_environment_score,

    -- Entity (GLEIF/SEC)
    en.lei,
    en.figi,
    en.cik,
    en.sic_code,
    en.hq_state,
    en.hq_country,
    en.ultimate_parent_lei

FROM {SCHEMA}.confirmed_company_donations d

-- Committee metadata
LEFT JOIN {SCHEMA}.stg_fec_committee cm
       ON d.cmte_id = cm.cmte_id

-- PAC scores for the donation's year
LEFT JOIN pac p
       ON d.cmte_id = p.cmte_id

-- Candidate linkage
LEFT JOIN cand_link cl
       ON d.cmte_id = cl.cmte_id

-- Entity enrichment: join on lei first to catch tickerless subsidiaries,
-- fall back to ticker for public companies
LEFT JOIN entity en
       ON COALESCE(d.lei, d.ticker) = COALESCE(en.lei, en.ticker)

WHERE EXTRACT(YEAR FROM TO_DATE(d.transaction_dt, 'MMDDYYYY'))::integer = %(year)s
  AND d.matched_name IS NOT NULL
  AND TRIM(d.matched_name) != ''
  AND d.transaction_amt::numeric > 0
"""



def run(years: list[int] = None):
    years = years or SCORE_YEARS
    conn  = get_conn()

    log.info("── Stage 5: Building donation modeling features table ──")

    # Drop and recreate table
    with cursor(conn) as cur:
        log.info(f"  Dropping existing {TBL_FEATURES} if present...")
        cur.execute(f"DROP TABLE IF EXISTS {SCHEMA}.{TBL_FEATURES} CASCADE")
        cur.execute(DDL_TABLE)
    log.info(f"  Table {TBL_FEATURES} created")

    total_rows = 0
    for year in years:
        log.info(f"  Loading year {year}...")
        with cursor(conn) as cur:
            cur.execute(INSERT_SQL, {
                "year":     year,
                "year_str": str(year),
            })
            inserted = cur.rowcount

        total_rows += inserted
        log.info(f"  Year {year}: {inserted:,} rows inserted")

    # Build indices after full load for efficiency
    log.info("  Building indices...")
    with cursor(conn) as cur:
        for stmt in DDL_INDICES.strip().split("\n"):
            stmt = stmt.strip()
            if stmt:
                cur.execute(stmt)
    log.info("  Indices created")

    with cursor(conn) as cur:
        cur.execute(f"""
            INSERT INTO {SCHEMA}.{TBL_PIPELINE_LOG}
              (stage, score_year, pacs_scored, pacs_dangling, dangling_pct, notes)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, ("stage5_modeling_features", None, total_rows, 0, 0.0,
              f"years={years}, total_rows={total_rows}"))

    conn.close()
    log.info(f"Stage 5 complete — {total_rows:,} total rows in {TBL_FEATURES}")


if __name__ == "__main__":
    from utils.logging_setup import setup_logging
    import argparse
    setup_logging()
    parser = argparse.ArgumentParser()
    parser.add_argument("--years", nargs="+", type=int, default=None)
    args = parser.parse_args()
    run(years=args.years)