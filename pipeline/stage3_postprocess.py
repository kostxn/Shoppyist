"""
pipeline/stage3_postprocess.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Stage 3: Post-processing — runs after Stage 1 and Stage 2.

Two responsibilities:

A) Hybrid PAC flagging
   Any cmte_id that appears in pac_scores as BOTH pac_type='pac' AND
   pac_type='super_pac' is a hybrid committee. Both rows get is_hybrid=TRUE
   so downstream consumers can distinguish them from pure-play entities.

B) ActBlue / WinRed passthrough scoring
   ActBlue (C00401224) and WinRed (C00694323) are conduit committees —
   individual donors earmark their contributions to specific recipients, and
   other_id in stg_fec_indiv_contributions carries the destination cmte_id
   directly. We treat each earmarked donation as a synthetic PAC→recipient
   edge, build a dollar-weighted composite score from those destinations,
   and write the result to pac_scores (pac_type='pac', is_hybrid=FALSE).

   This gives ActBlue and WinRed meaningful scores that reflect the actual
   political destinations of the money flowing through them, rather than
   zero-tracked dangling nodes.
"""

import logging
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pandas as pd
import numpy as np

from config import (
    SCHEMA, ISSUES, SCORE_YEARS, FINAL_YEAR,
    TBL_PAC_SCORES, TBL_CANDIDATE_SCORE_MAP, TBL_PIPELINE_LOG,
    STAGE3_HYBRID_FLAGGING, STAGE3_PASSTHROUGH_SCORING, PASSTHROUGH_VALID_YEARS
)
from utils.db import get_conn, cursor, execute_values
from utils.logging_setup import get_logger

log = get_logger(__name__)

# ── Passthrough committee registry ────────────────────────────────────────────
PASSTHROUGH_COMMITTEES = {
    "C00401224": "ACTBLUE",
    "C00694323": "WINRED",
}


# ── A: Hybrid PAC flagging ─────────────────────────────────────────────────────

def flag_hybrid_pacs(conn):
    """
    Find all cmte_ids present as both pac_type='pac' and pac_type='super_pac'
    in pac_scores, and set is_hybrid=TRUE on both rows.
    """
    log.info("Flagging hybrid PACs...")

    with cursor(conn) as cur:
        cur.execute(f"""
            ALTER TABLE {SCHEMA}.{TBL_PAC_SCORES}
            ADD COLUMN IF NOT EXISTS is_hybrid BOOLEAN DEFAULT FALSE
        """)

    with cursor(conn) as cur:
        cur.execute(f"""
            UPDATE {SCHEMA}.{TBL_PAC_SCORES}
            SET is_hybrid = TRUE
            WHERE cmte_id IN (
                SELECT cmte_id
                FROM {SCHEMA}.{TBL_PAC_SCORES}
                GROUP BY cmte_id
                HAVING COUNT(DISTINCT pac_type) > 1
            )
        """)
        updated = cur.rowcount

    log.info(f"  Flagged {updated:,} rows as hybrid (across all years and both pac_types)")
    return updated



def _load_passthrough_edges(conn, cmte_id: str, year: int) -> pd.DataFrame:
    """
    Pull all earmarked donations from a passthrough committee in year window
    Y and Y+1 (or Y only for FINAL_YEAR), where other_id is populated.

    Returns DataFrame with columns: other_id, amt
    """
    if year >= FINAL_YEAR:
        year_clause = "SUBSTRING(transaction_dt FROM 5 FOR 4) = %s"
        params = [str(year), cmte_id]
    else:
        year_clause = "SUBSTRING(transaction_dt FROM 5 FOR 4) IN (%s, %s)"
        params = [str(year), str(year + 1), cmte_id]

    with cursor(conn) as cur:
        cur.execute(f"""
            SELECT
                NULLIF(TRIM(other_id), '')       AS other_id,
                SUM(CAST(transaction_amt AS NUMERIC)) AS amt
            FROM {SCHEMA}.stg_fec_indiv_contributions
            WHERE {year_clause}
              AND cmte_id = %s
              AND CAST(transaction_amt AS NUMERIC) > 0
              AND NULLIF(TRIM(other_id), '') IS NOT NULL
            GROUP BY other_id
        """, params)
        rows = cur.fetchall()

    if not rows:
        return pd.DataFrame(columns=["other_id", "amt"])

    df = pd.DataFrame(rows)
    df["amt"] = df["amt"].apply(float)
    return df[df["amt"] > 0].copy()


def _load_recipient_scores(conn, recipient_ids: list, year: int) -> pd.DataFrame:
    """
    For each recipient cmte_id, look up its score in pac_scores for this year.
    Falls back to candidate score map for recipient IDs that are candidate
    principal campaign committees (via stg_fec_cand_cmte_linkage).

    Returns DataFrame indexed by cmte_id with issue score columns.
    """
    if not recipient_ids:
        return pd.DataFrame()

    placeholders = ",".join(["%s"] * len(recipient_ids))

    with cursor(conn) as cur:
        cur.execute(f"""
            SELECT cmte_id,
                   abortion_score, gun_score, union_score, environment_score,
                   percent_tracked
            FROM {SCHEMA}.{TBL_PAC_SCORES}
            WHERE cmte_id IN ({placeholders})
              AND score_year = %s
              AND NOT is_dangling
              AND percent_tracked > 0
        """, recipient_ids + [year])
        pac_rows = cur.fetchall()

    scored = {}
    if pac_rows:
        for r in pac_rows:
            scored[r["cmte_id"]] = {issue: float(r[issue]) if r[issue] is not None else None
                                     for issue in ISSUES}

    unscored = [rid for rid in recipient_ids if rid not in scored]
    if unscored:
        placeholders2 = ",".join(["%s"] * len(unscored))
        with cursor(conn) as cur:
            cur.execute(f"""
                SELECT l.cmte_id, s.abortion_score, s.gun_score,
                       s.union_score, s.environment_score
                FROM {SCHEMA}.stg_fec_cand_cmte_linkage l
                JOIN {SCHEMA}.{TBL_CANDIDATE_SCORE_MAP} s
                  ON l.cand_id = s.cand_id AND s.year = %s
                WHERE l.cmte_id IN ({placeholders2})
            """, [year] + unscored)
            cand_rows = cur.fetchall()

        for r in cand_rows:
            if r["cmte_id"] not in scored:
                scored[r["cmte_id"]] = {issue: float(r[issue]) if r[issue] is not None else None
                                         for issue in ISSUES}

    if not scored:
        return pd.DataFrame()

    df = pd.DataFrame.from_dict(scored, orient="index")
    df.index.name = "cmte_id"
    return df


def _score_passthrough_committee(cmte_id: str, cmte_name: str,
                                  conn, year: int) -> dict | None:
    """
    Build a dollar-weighted composite score for a passthrough committee
    by tracing its earmarked donations to their recipient scores.
    """
    edges = _load_passthrough_edges(conn, cmte_id, year)

    if edges.empty:
        log.info(f"  {cmte_name} year {year}: no earmarked edges found")
        return None

    total_spend = float(edges["amt"].sum())
    recipient_ids = edges["other_id"].dropna().tolist()

    recipient_scores = _load_recipient_scores(conn, recipient_ids, year)

    if recipient_scores.empty:
        log.info(f"  {cmte_name} year {year}: recipients found but none scored")
        return {
            "cmte_id":             cmte_id,
            "cmte_name":           cmte_name,
            "pac_type":            "pac",
            "score_year":          year,
            **{issue: None for issue in ISSUES},
            "percent_tracked":     0.0,
            "total_spend":         total_spend,
            "tracked_spend":       0.0,
            "support_total_usd":   None,
            "oppose_total_usd":    None,
            "support_oppose_ratio": None,
            "is_dangling":         False,
            "is_hybrid":           False,
        }

    # Merge edges with recipient scores
    merged = edges.join(recipient_scores, on="other_id", how="inner")
    tracked_spend = float(merged["amt"].sum())
    pct_tracked = round(tracked_spend / total_spend * 100, 4) if total_spend > 0 else 0.0

    issue_scores = {}
    for issue in ISSUES:
        valid = merged[merged[issue].notna()]
        if valid.empty:
            issue_scores[issue] = None
        else:
            issue_scores[issue] = round(
                min(max(float(np.average(valid[issue], weights=valid["amt"])), 0.0), 100.0),
                4
            )

    log.info(f"  {cmte_name} year {year}: "
             f"{len(merged):,} scored recipients | "
             f"tracked={pct_tracked:.1f}% | "
             f"abortion={issue_scores.get('abortion_score', 'N/A')}")

    return {
        "cmte_id":             cmte_id,
        "cmte_name":           cmte_name,
        "pac_type":            "pac",
        "score_year":          year,
        **issue_scores,
        "percent_tracked":     pct_tracked,
        "total_spend":         total_spend,
        "tracked_spend":       tracked_spend,
        "support_total_usd":   None,
        "oppose_total_usd":    None,
        "support_oppose_ratio": None,
        "is_dangling":         False,
        "is_hybrid":           False,
    }


def score_passthrough_committees(conn, years: list[int]):
    """Score all registered passthrough committees for each year."""
    log.info(f"Scoring passthrough committees: {list(PASSTHROUGH_COMMITTEES.values())}")

    all_rows = []
    for year in years:
        for cmte_id, cmte_name in PASSTHROUGH_COMMITTEES.items():
            row = _score_passthrough_committee(cmte_id, cmte_name, conn, year)
            if row:
                all_rows.append(row)

    if not all_rows:
        log.warning("No passthrough scores generated")
        return

    sql = f"""
        INSERT INTO {SCHEMA}.{TBL_PAC_SCORES}
          (cmte_id, cmte_name, pac_type, score_year,
           abortion_score, gun_score, union_score, environment_score,
           percent_tracked, total_spend, tracked_spend,
           support_total_usd, oppose_total_usd, support_oppose_ratio,
           is_dangling, is_hybrid)
        VALUES %s
        ON CONFLICT (cmte_id, pac_type, score_year) DO UPDATE SET
          cmte_name          = EXCLUDED.cmte_name,
          abortion_score     = EXCLUDED.abortion_score,
          gun_score          = EXCLUDED.gun_score,
          union_score        = EXCLUDED.union_score,
          environment_score  = EXCLUDED.environment_score,
          percent_tracked    = EXCLUDED.percent_tracked,
          total_spend        = EXCLUDED.total_spend,
          tracked_spend      = EXCLUDED.tracked_spend,
          is_dangling        = EXCLUDED.is_dangling,
          is_hybrid          = EXCLUDED.is_hybrid,
          scored_at          = NOW()
    """
    tuples = [
        (r["cmte_id"], r["cmte_name"], r["pac_type"], r["score_year"],
         r["abortion_score"], r["gun_score"], r["union_score"], r["environment_score"],
         r["percent_tracked"], r["total_spend"], r["tracked_spend"],
         r["support_total_usd"], r["oppose_total_usd"], r["support_oppose_ratio"],
         r["is_dangling"], r["is_hybrid"])
        for r in all_rows
    ]
    execute_values(conn, sql, tuples)
    log.info(f"Wrote {len(tuples):,} passthrough committee score rows")

    with cursor(conn) as cur:
        cur.execute(f"""
            INSERT INTO {SCHEMA}.{TBL_PIPELINE_LOG}
              (stage, score_year, pacs_scored, pacs_dangling, dangling_pct, notes)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, ("stage3_passthrough", None, len(tuples), 0, 0.0,
              f"committees={list(PASSTHROUGH_COMMITTEES.keys())}"))


# ── Entry point ───────────────────────────────────────────────────────────────

def run(years: list[int] = None):
    years = years or SCORE_YEARS
    conn  = get_conn()

    log.info("── Stage 3: Post-processing ──")

    if STAGE3_HYBRID_FLAGGING:
        flag_hybrid_pacs(conn)
    else:
        log.info("  Hybrid PAC flagging skipped (STAGE3_HYBRID_FLAGGING=False)")

    if STAGE3_PASSTHROUGH_SCORING:
        # Only score years with confirmed data
        valid_years = [y for y in years if y in PASSTHROUGH_VALID_YEARS]
        skipped     = sorted(set(years) - set(valid_years))
        if skipped:
            log.info(f"  Passthrough scoring skipping years with no data: {skipped}")
        if valid_years:
            score_passthrough_committees(conn, valid_years)
    else:
        log.info("  Passthrough scoring skipped (STAGE3_PASSTHROUGH_SCORING=False) — "
                 "re-enable in config.py when coordinated expenditure data is loaded")

    conn.close()
    log.info("Stage 3 complete.")


if __name__ == "__main__":
    from utils.logging_setup import setup_logging
    import argparse
    setup_logging()
    parser = argparse.ArgumentParser()
    parser.add_argument("--years", nargs="+", type=int, default=None)
    args = parser.parse_args()
    run(years=args.years)