"""
pipeline/stage0_candidate_map.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Stage 0: Build ref_candidate_score_map
  • Reads candidate_scores CSV (standardized_name × year × issue scores)
  • Fuzzy-matches each standardized_name against stg_fec_candidate.cand_name
  • Auto-confirms matches ≥ FUZZY_AUTO_THRESHOLD
  • Sends 75–89 matches to ref_candidate_score_review_queue
  • Writes confirmed map to ref_candidate_score_map

This stage is idempotent — re-running drops and rebuilds the output tables.
Human reviewers edit ref_candidate_score_review_queue.confirmed_cand_id,
then re-run with --merge-reviews to fold their decisions into the map.
"""

import argparse
import logging
import sys
from pathlib import Path

import pandas as pd
from thefuzz import process as fuzz_process
from thefuzz import fuzz

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from config import (
    SCHEMA, ISSUES, FUZZY_AUTO_THRESHOLD, FUZZY_REVIEW_THRESHOLD,
    TBL_CANDIDATE_SCORE_MAP, TBL_HUMAN_REVIEW, SCORE_YEARS
)
from utils.db import get_conn, cursor, execute_values
from utils.logging_setup import setup_logging, get_logger

log = get_logger(__name__)



DDL_SCORE_MAP = f"""
CREATE TABLE IF NOT EXISTS {SCHEMA}.{TBL_CANDIDATE_SCORE_MAP} (
    id                  SERIAL PRIMARY KEY,
    standardized_name   TEXT        NOT NULL,
    cand_id             TEXT        NOT NULL,
    year                INTEGER     NOT NULL,
    abortion_score      NUMERIC,
    gun_score           NUMERIC,
    union_score         NUMERIC,
    environment_score   NUMERIC,
    match_score         INTEGER     NOT NULL,
    match_method        TEXT        NOT NULL,   -- 'exact', 'fuzzy_auto', 'human_review'
    UNIQUE (standardized_name, cand_id, year)
);
"""

DDL_REVIEW_QUEUE = f"""
CREATE TABLE IF NOT EXISTS {SCHEMA}.{TBL_HUMAN_REVIEW} (
    id                  SERIAL PRIMARY KEY,
    standardized_name   TEXT        NOT NULL,
    year                INTEGER     NOT NULL,
    candidate_1_name    TEXT,
    candidate_1_id      TEXT,
    candidate_1_score   INTEGER,
    candidate_2_name    TEXT,
    candidate_2_id      TEXT,
    candidate_2_score   INTEGER,
    candidate_3_name    TEXT,
    candidate_3_id      TEXT,
    candidate_3_score   INTEGER,
    confirmed_cand_id   TEXT,       -- reviewer fills this in
    review_status       TEXT        NOT NULL DEFAULT 'pending',   -- pending | confirmed | rejected
    review_notes        TEXT,
    -- issue scores carried from CSV for when reviewer confirms
    abortion_score      NUMERIC,
    gun_score           NUMERIC,
    union_score         NUMERIC,
    environment_score   NUMERIC,
    UNIQUE (standardized_name, year)
);
"""



def _norm(name: str) -> str:
    """Uppercase + strip for comparison; keep LASTNAME, FIRSTNAME format."""
    return str(name).upper().strip() if name else ""


def _load_fec_candidates(conn) -> pd.DataFrame:
    """
    Pull all distinct (cand_id, cand_name) pairs from stg_fec_candidate.
    A candidate can appear multiple times (different election years) — we keep
    all rows so the matcher can pick the best one; dedup on cand_id happens
    after matching if needed.
    """
    sql = f"""
        SELECT DISTINCT cand_id, cand_name
        FROM {SCHEMA}.stg_fec_candidate
        WHERE cand_id IS NOT NULL
          AND cand_name IS NOT NULL
          AND TRIM(cand_id) != ''
          AND TRIM(cand_name) != ''
    """
    with cursor(conn) as cur:
        cur.execute(sql)
        rows = cur.fetchall()
    df = pd.DataFrame(rows, columns=["cand_id", "cand_name"])
    df["cand_name_norm"] = df["cand_name"].apply(_norm)
    return df


def _fuzzy_match_name(name: str, fec_df: pd.DataFrame):
    """
    Match a single standardized_name against the FEC candidate list.
    Returns list of (cand_id, cand_name, score) for top 3.
    Uses token_sort_ratio which handles word-order differences.
    """
    name_norm = _norm(name)
    choices = dict(zip(fec_df["cand_name_norm"], fec_df["cand_id"]))

    results = fuzz_process.extractBests(
        name_norm,
        choices.keys(),
        scorer=fuzz.token_sort_ratio,
        limit=3,
        score_cutoff=FUZZY_REVIEW_THRESHOLD,
    )
    # results: [(matched_name, score), ...]
    out = []
    for matched_name, score in results:
        cand_id = choices[matched_name]
        out.append((cand_id, matched_name, score))
    return out


# ── Core matching logic ───────────────────────────────────────────────────────

def build_candidate_map(scores_csv_path: str):
    log.info("Stage 0 — Building candidate score map")
    df_scores = pd.read_csv(scores_csv_path)

    required_cols = {"standardized_name", "year"} | set(ISSUES)
    missing = required_cols - set(df_scores.columns)
    if missing:
        raise ValueError(f"CSV missing columns: {missing}")

    for col in ISSUES:
        df_scores[col] = pd.to_numeric(df_scores[col], errors="coerce")

    conn = get_conn()

    # Create output tables
    with cursor(conn) as cur:
        cur.execute(f"DROP TABLE IF EXISTS {SCHEMA}.{TBL_CANDIDATE_SCORE_MAP} CASCADE")
        cur.execute(f"DROP TABLE IF EXISTS {SCHEMA}.{TBL_HUMAN_REVIEW} CASCADE")
        cur.execute(DDL_SCORE_MAP)
        cur.execute(DDL_REVIEW_QUEUE)
    log.info("Output tables created")

    fec_df = _load_fec_candidates(conn)
    log.info(f"Loaded {len(fec_df):,} FEC candidates")

    unique_names = df_scores["standardized_name"].dropna().unique()
    log.info(f"Unique candidate names to match: {len(unique_names):,}")

    # ── Match each name ───────────────────────────────────────────────────────
    confirmed_rows = []   # → ref_candidate_score_map
    review_rows    = []   # → ref_candidate_score_review_queue
    unmatched      = []

    for name in unique_names:
        matches = _fuzzy_match_name(name, fec_df)

        if not matches:
            unmatched.append(name)
            continue

        top_cand_id, top_name, top_score = matches[0]

        if top_score >= FUZZY_AUTO_THRESHOLD:
            method = "exact" if top_score == 100 else "fuzzy_auto"
            name_rows = df_scores[df_scores["standardized_name"] == name]
            for _, row in name_rows.iterrows():
                confirmed_rows.append({
                    "standardized_name": name,
                    "cand_id":           top_cand_id,
                    "year":              int(row["year"]),
                    "abortion_score":    row["abortion_score"] if pd.notna(row["abortion_score"]) else None,
                    "gun_score":         row["gun_score"]      if pd.notna(row["gun_score"])      else None,
                    "union_score":       row["union_score"]    if pd.notna(row["union_score"])    else None,
                    "environment_score": row["environment_score"] if pd.notna(row["environment_score"]) else None,
                    "match_score":       top_score,
                    "match_method":      method,
                })
        else: #human review
            def _pick(matches, idx):
                return matches[idx] if len(matches) > idx else (None, None, None)

            c1 = _pick(matches, 0)
            c2 = _pick(matches, 1)
            c3 = _pick(matches, 2)
            name_rows = df_scores[df_scores["standardized_name"] == name]
            for _, row in name_rows.iterrows():
                review_rows.append({
                    "standardized_name": name,
                    "year":              int(row["year"]),
                    "candidate_1_id":    c1[0], "candidate_1_name": c1[1], "candidate_1_score": c1[2],
                    "candidate_2_id":    c2[0], "candidate_2_name": c2[1], "candidate_2_score": c2[2],
                    "candidate_3_id":    c3[0], "candidate_3_name": c3[1], "candidate_3_score": c3[2],
                    "confirmed_cand_id": None,
                    "review_status":     "pending",
                    "abortion_score":    row["abortion_score"] if pd.notna(row["abortion_score"]) else None,
                    "gun_score":         row["gun_score"]      if pd.notna(row["gun_score"])      else None,
                    "union_score":       row["union_score"]    if pd.notna(row["union_score"])    else None,
                    "environment_score": row["environment_score"] if pd.notna(row["environment_score"]) else None,
                })

    log.info(f"Auto-confirmed: {len(confirmed_rows):,} rows | "
             f"Review queue:  {len(review_rows):,} rows | "
             f"Unmatched:     {len(unmatched):,} names")

    if unmatched:
        log.warning(f"Unmatched names (no FEC candidate found within threshold):")
        for n in unmatched:
            log.warning(f"  {n}")

    if confirmed_rows:
        sql = f"""
            INSERT INTO {SCHEMA}.{TBL_CANDIDATE_SCORE_MAP}
              (standardized_name, cand_id, year,
               abortion_score, gun_score, union_score, environment_score,
               match_score, match_method)
            VALUES %s
            ON CONFLICT (standardized_name, cand_id, year) DO UPDATE SET
              abortion_score    = EXCLUDED.abortion_score,
              gun_score         = EXCLUDED.gun_score,
              union_score       = EXCLUDED.union_score,
              environment_score = EXCLUDED.environment_score,
              match_score       = EXCLUDED.match_score,
              match_method      = EXCLUDED.match_method
        """

        seen = {}
        for r in confirmed_rows:
            key = (r["standardized_name"], r["cand_id"], r["year"])
            if key not in seen or r["match_score"] > seen[key]["match_score"]:
                seen[key] = r
        deduped = list(seen.values())
        if len(deduped) < len(confirmed_rows):
            log.info(f"Deduped {len(confirmed_rows) - len(deduped):,} duplicate "
                     f"confirmed rows before insert")

        rows_tuples = [
            (r["standardized_name"], r["cand_id"], r["year"],
             r["abortion_score"], r["gun_score"], r["union_score"], r["environment_score"],
             r["match_score"], r["match_method"])
            for r in deduped
        ]
        execute_values(conn, sql, rows_tuples)
        log.info(f"Wrote {len(rows_tuples):,} rows to {TBL_CANDIDATE_SCORE_MAP}")

    if review_rows:
        sql = f"""
            INSERT INTO {SCHEMA}.{TBL_HUMAN_REVIEW}
              (standardized_name, year,
               candidate_1_name, candidate_1_id, candidate_1_score,
               candidate_2_name, candidate_2_id, candidate_2_score,
               candidate_3_name, candidate_3_id, candidate_3_score,
               abortion_score, gun_score, union_score, environment_score)
            VALUES %s
            ON CONFLICT (standardized_name, year) DO NOTHING
        """
        rows_tuples = [
            (r["standardized_name"], r["year"],
             r["candidate_1_name"], r["candidate_1_id"], r["candidate_1_score"],
             r["candidate_2_name"], r["candidate_2_id"], r["candidate_2_score"],
             r["candidate_3_name"], r["candidate_3_id"], r["candidate_3_score"],
             r["abortion_score"], r["gun_score"], r["union_score"], r["environment_score"])
            for r in review_rows
        ]
        execute_values(conn, sql, rows_tuples)
        log.info(f"Wrote {len(rows_tuples):,} rows to {TBL_HUMAN_REVIEW}")

    conn.close()
    log.info("Stage 0 complete.")
    return len(confirmed_rows), len(review_rows), len(unmatched)


def merge_human_reviews():
    """
    Fold completed human reviews (review_status='confirmed') into
    ref_candidate_score_map. Safe to run repeatedly.
    """
    log.info("Merging human reviews into candidate score map...")
    conn = get_conn()

    sql_fetch = f"""
        SELECT standardized_name, year, confirmed_cand_id,
               abortion_score, gun_score, union_score, environment_score
        FROM {SCHEMA}.{TBL_HUMAN_REVIEW}
        WHERE review_status = 'confirmed'
          AND confirmed_cand_id IS NOT NULL
    """
    with cursor(conn) as cur:
        cur.execute(sql_fetch)
        rows = cur.fetchall()

    if not rows:
        log.info("No confirmed reviews to merge.")
        conn.close()
        return

    sql_insert = f"""
        INSERT INTO {SCHEMA}.{TBL_CANDIDATE_SCORE_MAP}
          (standardized_name, cand_id, year,
           abortion_score, gun_score, union_score, environment_score,
           match_score, match_method)
        VALUES %s
        ON CONFLICT (standardized_name, cand_id, year) DO UPDATE SET
          match_method = 'human_review'
    """
    tuples = [
        (r["standardized_name"], r["confirmed_cand_id"], r["year"],
         r["abortion_score"], r["gun_score"], r["union_score"], r["environment_score"],
         100, "human_review")
        for r in rows
    ]
    execute_values(conn, sql_insert, tuples)
    log.info(f"Merged {len(tuples):,} human-reviewed matches.")
    conn.close()



if __name__ == "__main__":
    setup_logging()
    parser = argparse.ArgumentParser(description="Stage 0: Build candidate score map")
    parser.add_argument("--csv", default="candidate_scores_2014-2024.csv",
                        help="Path to the candidate scores CSV")
    parser.add_argument("--merge-reviews", action="store_true",
                        help="Merge completed human reviews into the score map")
    args = parser.parse_args()

    if args.merge_reviews:
        merge_human_reviews()
    else:
        build_candidate_map(args.csv)