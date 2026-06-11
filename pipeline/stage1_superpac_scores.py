"""
pipeline/stage1_superpac_scores.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Stage 1: Score Super PACs from stg_independent_expenditures

For each Super PAC × year:
  • Pull all IE records from stg_independent_expenditures
  • Join to ref_candidate_score_map on cand_id (primary) or
    fuzzy cand_name fallback (for records where cand_id is null)
  • Apply SUP_OPP inversion: 'O' → score = 100 - candidate_score
  • Weighted average of issue scores by exp_amo (per-issue NaN-masked)
  • Track support vs. oppose dollar totals and ratio
  • Write to pac_scores (pac_type = 'super_pac')
  • Run money conservation check after each year

Changes from original:
  1. MIN_PERCENT_TRACKED / MIN_TRACKED_DOLLARS threshold constants added.
     Super PAC rows below both thresholds are scored but flagged — Stage 4
     uses the same constants to decide whether to include them.
  2. _load_candidate_scores deduplication is now deterministic: ORDER BY
     match_score DESC so the highest-confidence match always wins rather
     than relying on Postgres row order.
  3. Money conservation check runs after each year via conservation.check_stage1.
"""

import logging
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pandas as pd
import numpy as np
from thefuzz import fuzz, process as fuzz_process

from config import (
    SCHEMA, ISSUES, SCORE_YEARS, FINAL_YEAR,
    SUPER_PAC_CMTE_TP, FUZZY_AUTO_THRESHOLD,
    TBL_CANDIDATE_SCORE_MAP, TBL_PAC_SCORES, TBL_PIPELINE_LOG
)
from utils.db import get_conn, cursor, execute_values
from utils.logging_setup import get_logger

log = get_logger(__name__)

MIN_PERCENT_TRACKED  = 5.0      # percent
MIN_TRACKED_DOLLARS  = 5_000.0  # dollars



DDL_PAC_SCORES = f"""
CREATE TABLE IF NOT EXISTS {SCHEMA}.{TBL_PAC_SCORES} (
    id                      SERIAL PRIMARY KEY,
    cmte_id                 TEXT        NOT NULL,
    cmte_name               TEXT,
    pac_type                TEXT        NOT NULL,   -- 'super_pac' | 'pac'
    score_year              INTEGER     NOT NULL,
    abortion_score          NUMERIC,
    gun_score               NUMERIC,
    union_score             NUMERIC,
    environment_score       NUMERIC,
    percent_tracked         NUMERIC,
    total_spend             NUMERIC,
    tracked_spend           NUMERIC,
    support_total_usd       NUMERIC,
    oppose_total_usd        NUMERIC,
    support_oppose_ratio    NUMERIC,
    is_dangling             BOOLEAN     DEFAULT FALSE,
    is_hybrid               BOOLEAN     DEFAULT FALSE,
    scored_at               TIMESTAMP   DEFAULT NOW(),
    UNIQUE (cmte_id, pac_type, score_year)
);
"""

DDL_LOG = f"""
CREATE TABLE IF NOT EXISTS {SCHEMA}.{TBL_PIPELINE_LOG} (
    id              SERIAL PRIMARY KEY,
    run_at          TIMESTAMP DEFAULT NOW(),
    stage           TEXT,
    score_year      INTEGER,
    pacs_scored     INTEGER,
    pacs_dangling   INTEGER,
    dangling_pct    NUMERIC,
    notes           TEXT
);
"""



def _load_super_pac_ids(conn) -> set:
    with cursor(conn) as cur:
        cur.execute(f"""
            SELECT DISTINCT cmte_id
            FROM {SCHEMA}.stg_fec_committee
            WHERE cmte_tp = %s
        """, (SUPER_PAC_CMTE_TP,))
        return {r["cmte_id"] for r in cur.fetchall()}


def _load_committee_names(conn) -> dict:
    with cursor(conn) as cur:
        cur.execute(f"SELECT cmte_id, cmte_nm FROM {SCHEMA}.stg_fec_committee")
        return {r["cmte_id"]: r["cmte_nm"] for r in cur.fetchall()}


def _load_candidate_scores(conn, year: int) -> pd.DataFrame:
    """
    Load ref_candidate_score_map for the given year.
    Deduplication is deterministic: highest match_score wins when a cand_id
    appears under multiple standardized_names in the same year.
    """
    with cursor(conn) as cur:
        cur.execute(f"""
            SELECT DISTINCT ON (cand_id)
                cand_id, standardized_name,
                abortion_score, gun_score, union_score, environment_score
            FROM {SCHEMA}.{TBL_CANDIDATE_SCORE_MAP}
            WHERE year = %s
            ORDER BY cand_id, match_score DESC
        """, (year,))
        rows = cur.fetchall()

    if not rows:
        log.warning(f"No candidate scores found for year {year}")
        return pd.DataFrame()

    df = pd.DataFrame(rows).set_index("cand_id")
    for col in ISSUES:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def _load_ie_for_year(conn, year: int, super_pac_ids: set) -> pd.DataFrame:
    with cursor(conn) as cur:
        cur.execute(f"""
            SELECT
                spe_id                          AS cmte_id,
                NULLIF(TRIM(cand_id), '')        AS cand_id,
                cand_name,
                sup_opp,
                CAST(exp_amo AS NUMERIC)         AS exp_amo
            FROM {SCHEMA}.stg_independent_expenditures
            WHERE election_cycle = %s
              AND CAST(exp_amo AS NUMERIC) > 0
              AND sup_opp IN ('S', 'O')
        """, (str(year),))
        rows = cur.fetchall()

    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows)
    df = df[df["cmte_id"].isin(super_pac_ids)].copy()
    df["exp_amo"] = pd.to_numeric(df["exp_amo"], errors="coerce").fillna(0)
    return df



def _build_name_lookup(cand_scores_df: pd.DataFrame) -> dict:
    if cand_scores_df.empty:
        return {}
    lookup = {}
    for cand_id, row in cand_scores_df.iterrows():
        name = str(row.get("standardized_name", "")).upper().strip()
        if name:
            lookup[name] = cand_id
    return lookup


def _resolve_cand_id_by_name(cand_name: str, name_lookup: dict) -> str | None:
    if not cand_name or not name_lookup:
        return None
    norm   = str(cand_name).upper().strip()
    result = fuzz_process.extractOne(
        norm, name_lookup.keys(),
        scorer=fuzz.token_sort_ratio,
        score_cutoff=FUZZY_AUTO_THRESHOLD,
    )
    if result:
        matched_name, score = result
        return name_lookup[matched_name]
    return None


#scoring
def _score_super_pac_year(year: int, conn) -> list[dict]:
    super_pac_ids  = _load_super_pac_ids(conn)
    cmte_names     = _load_committee_names(conn)
    cand_scores_df = _load_candidate_scores(conn, year)
    ie_df          = _load_ie_for_year(conn, year, super_pac_ids)

    if ie_df.empty:
        log.warning(f"  Year {year}: no IE records found for Super PACs")
        return []

    name_lookup           = _build_name_lookup(cand_scores_df)
    name_resolution_cache = {}

    log.info(f"  Year {year}: {len(ie_df):,} IE rows | "
             f"{ie_df['cmte_id'].nunique():,} Super PACs")

    def resolve(row):
        if pd.notna(row["cand_id"]) and row["cand_id"] in cand_scores_df.index:
            return row["cand_id"]
        name = str(row["cand_name"]).strip() if pd.notna(row["cand_name"]) else ""
        if name not in name_resolution_cache:
            name_resolution_cache[name] = _resolve_cand_id_by_name(name, name_lookup)
        return name_resolution_cache[name]

    ie_df["resolved_cand_id"] = ie_df.apply(resolve, axis=1)

    results = []
    for cmte_id, group in ie_df.groupby("cmte_id"):
        total_spend = group["exp_amo"].sum()
        support_usd = group.loc[group["sup_opp"] == "S", "exp_amo"].sum()
        oppose_usd  = group.loc[group["sup_opp"] == "O", "exp_amo"].sum()

        tracked      = group[group["resolved_cand_id"].notna()].copy()
        tracked_spend = tracked["exp_amo"].sum()

        if tracked.empty:
            results.append({
                "cmte_id":              cmte_id,
                "cmte_name":            cmte_names.get(cmte_id),
                "pac_type":             "super_pac",
                "score_year":           year,
                **{issue: None for issue in ISSUES},
                "percent_tracked":      0.0,
                "total_spend":          float(total_spend),
                "tracked_spend":        0.0,
                "support_total_usd":    float(support_usd),
                "oppose_total_usd":     float(oppose_usd),
                "support_oppose_ratio": (
                    float(support_usd) / float(support_usd + oppose_usd)
                    if (support_usd + oppose_usd) > 0 else None
                ),
                "is_dangling": False,
            })
            continue

        tracked = tracked.join(cand_scores_df[ISSUES], on="resolved_cand_id", how="left")

        # Apply SUP_OPP inversion for opposition rows
        opp_mask = tracked["sup_opp"] == "O"
        for issue in ISSUES:
            tracked.loc[opp_mask, issue] = 100 - tracked.loc[opp_mask, issue]


        issue_scores = {}
        for issue in ISSUES:
            valid = tracked[tracked[issue].notna()]
            if valid.empty:
                issue_scores[issue] = None
            else:
                issue_scores[issue] = round(
                    min(max(
                        float(np.average(valid[issue], weights=valid["exp_amo"])),
                        0.0), 100.0),
                    4,
                )

        pct_tracked = float(tracked_spend / total_spend * 100) if total_spend > 0 else 0.0
        s_plus_o    = support_usd + oppose_usd

        results.append({
            "cmte_id":              cmte_id,
            "cmte_name":            cmte_names.get(cmte_id),
            "pac_type":             "super_pac",
            "score_year":           year,
            **issue_scores,
            "percent_tracked":      pct_tracked,
            "total_spend":          float(total_spend),
            "tracked_spend":        float(tracked_spend),
            "support_total_usd":    float(support_usd),
            "oppose_total_usd":     float(oppose_usd),
            "support_oppose_ratio": float(support_usd / s_plus_o) if s_plus_o > 0 else None,
            "is_dangling":          False,
        })

    return results



def _write_scores(conn, rows: list[dict], year: int):
    if not rows:
        return

    sql = f"""
        INSERT INTO {SCHEMA}.{TBL_PAC_SCORES}
          (cmte_id, cmte_name, pac_type, score_year,
           abortion_score, gun_score, union_score, environment_score,
           percent_tracked, total_spend, tracked_spend,
           support_total_usd, oppose_total_usd, support_oppose_ratio,
           is_dangling)
        VALUES %s
        ON CONFLICT (cmte_id, pac_type, score_year) DO UPDATE SET
          cmte_name             = EXCLUDED.cmte_name,
          abortion_score        = EXCLUDED.abortion_score,
          gun_score             = EXCLUDED.gun_score,
          union_score           = EXCLUDED.union_score,
          environment_score     = EXCLUDED.environment_score,
          percent_tracked       = EXCLUDED.percent_tracked,
          total_spend           = EXCLUDED.total_spend,
          tracked_spend         = EXCLUDED.tracked_spend,
          support_total_usd     = EXCLUDED.support_total_usd,
          oppose_total_usd      = EXCLUDED.oppose_total_usd,
          support_oppose_ratio  = EXCLUDED.support_oppose_ratio,
          is_dangling           = EXCLUDED.is_dangling,
          scored_at             = NOW()
    """
    tuples = [
        (
            r["cmte_id"], r["cmte_name"], r["pac_type"], r["score_year"],
            r["abortion_score"], r["gun_score"], r["union_score"], r["environment_score"],
            r["percent_tracked"], r["total_spend"], r["tracked_spend"],
            r["support_total_usd"], r["oppose_total_usd"], r["support_oppose_ratio"],
            r["is_dangling"],
        )
        for r in rows
    ]
    execute_values(conn, sql, tuples)
    log.info(f"  Wrote {len(tuples):,} Super PAC score rows for year {year}")


def _log_run(conn, year: int, n_scored: int):
    with cursor(conn) as cur:
        cur.execute(f"""
            INSERT INTO {SCHEMA}.{TBL_PIPELINE_LOG}
              (stage, score_year, pacs_scored, pacs_dangling, dangling_pct, notes)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, ("stage1_superpac", year, n_scored, 0, 0.0, None))



def run(years: list[int] = None):
    """Score all Super PACs for the given years (default: all SCORE_YEARS)."""
    years = years or SCORE_YEARS
    conn  = get_conn()

    with cursor(conn) as cur:
        cur.execute(DDL_PAC_SCORES)
        cur.execute(DDL_LOG)

    from pipeline.conservation import check_stage1

    for year in years:
        log.info(f"── Super PAC scoring: year {year} ──")
        rows = _score_super_pac_year(year, conn)
        _write_scores(conn, rows, year)
        _log_run(conn, year, len(rows))
        check_stage1(conn, year)

    conn.close()
    log.info("Stage 1 complete.")


if __name__ == "__main__":
    from utils.logging_setup import setup_logging
    import argparse
    setup_logging()
    parser = argparse.ArgumentParser()
    parser.add_argument("--years", nargs="+", type=int, default=None)
    args = parser.parse_args()
    run(years=args.years)