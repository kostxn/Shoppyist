"""
pipeline/stage2_pac_markov.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Stage 2: Score traditional PACs via Markov chain absorption on stg_fec_pas2

Per year window (Y, Y+1 — except FINAL_YEAR which is Y only):
  1. Pull all PAC→candidate and PAC→PAC edges from stg_fec_pas2
  2. Load Super PAC scores from pac_scores (written by Stage 1) and treat
     scored Super PACs as additional absorbing terminal nodes alongside
     candidates. PAC→Super PAC spend that was previously silently dropped
     now contributes to percent_tracked.
  3. Identify dangling nodes (no path to any scored terminal) via reverse BFS
  4. Build Q (PAC×PAC) and R (PAC×terminal) weighted by % of total spend
  5. Solve N = (I - Q)^-1 via sparse linear system
  6. B = N × R  (absorption probabilities into each terminal node)
  7. Per-issue score: NaN-masked weighted average over scored terminals only.
     Terminals with no score for a given issue are excluded from both
     numerator and denominator for that issue — they do NOT pull scores
     toward zero.
  8. percent_tracked = row_sum(B) × 100
  9. Write to pac_scores (pac_type = 'pac')
  10. Run money conservation check after each year

Changes from original:
  1. NaN C-matrix bug fixed: per-issue masked average replaces B×C matrix
     multiply. Unscored terminals no longer bias scores toward zero.
  2. Super PAC absorbing nodes: scored Super PACs (from Stage 1 pac_scores)
     are added as terminal absorbing states. PAC→Super PAC edges that
     previously leaked into the untracked denominator now contribute to
     tracked spend and scores, fixing the Gap A percent_tracked undercount.
     Super PAC scores are used as-is from Stage 1 (IE-derived).
  3. Reverse BFS replaces recursive can_reach_candidate. O(V+E) single pass
     instead of O(V*(V+E)). No recursion depth risk.
  4. MIN_PERCENT_TRACKED / MIN_TRACKED_DOLLARS threshold constants added
     (read by Stage 4 for inclusion decisions).
  5. Deterministic candidate score deduplication: ORDER BY match_score DESC.
  6. Money conservation check runs after each year.
"""

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from collections import defaultdict

import numpy as np
import pandas as pd
from scipy.sparse import csr_matrix, eye as speye
from scipy.sparse.linalg import spsolve

from config import (
    SCHEMA, ISSUES, SCORE_YEARS, FINAL_YEAR,
    SUPER_PAC_CMTE_TP, TBL_CANDIDATE_SCORE_MAP,
    TBL_PAC_SCORES, TBL_DANGLING_NODES, TBL_PIPELINE_LOG
)
from utils.db import get_conn, cursor, execute_values
from utils.logging_setup import get_logger

log = get_logger(__name__)

# ── Threshold constants ───────────────────────────────────────────────────────
MIN_PERCENT_TRACKED  = 5.0
MIN_TRACKED_DOLLARS  = 5_000.0


# ── DDL ───────────────────────────────────────────────────────────────────────

DDL_DANGLING = f"""
CREATE TABLE IF NOT EXISTS {SCHEMA}.{TBL_DANGLING_NODES} (
    id              SERIAL PRIMARY KEY,
    cmte_id         TEXT        NOT NULL,
    cmte_name       TEXT,
    score_year      INTEGER     NOT NULL,
    total_spend     NUMERIC,
    tracked_spend   NUMERIC,
    dangling_reason TEXT,
    loop_members    TEXT[],
    logged_at       TIMESTAMP   DEFAULT NOW(),
    UNIQUE (cmte_id, score_year)
);
"""


# ── Data loaders ─────────────────────────────────────────────────────────────

def _load_super_pac_ids(conn) -> set:
    with cursor(conn) as cur:
        cur.execute(f"""
            SELECT DISTINCT cmte_id FROM {SCHEMA}.stg_fec_committee
            WHERE cmte_tp = %s
        """, (SUPER_PAC_CMTE_TP,))
        return {r["cmte_id"] for r in cur.fetchall()}


def _load_committee_names(conn) -> dict:
    with cursor(conn) as cur:
        cur.execute(f"SELECT cmte_id, cmte_nm FROM {SCHEMA}.stg_fec_committee")
        return {r["cmte_id"]: r["cmte_nm"] for r in cur.fetchall()}


def _load_candidate_scores(conn, year: int) -> pd.DataFrame:
    """
    Deterministic dedup: highest match_score wins when a cand_id appears
    under multiple standardized_names in the same year.
    """
    with cursor(conn) as cur:
        cur.execute(f"""
            SELECT DISTINCT ON (cand_id)
                cand_id, abortion_score, gun_score, union_score, environment_score
            FROM {SCHEMA}.{TBL_CANDIDATE_SCORE_MAP}
            WHERE year = %s
            ORDER BY cand_id, match_score DESC
        """, (year,))
        rows = cur.fetchall()

    if not rows:
        log.warning(f"  No candidate scores for year {year}")
        return pd.DataFrame()

    df = pd.DataFrame(rows).set_index("cand_id")
    for col in ISSUES:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def _load_super_pac_scores(conn, year: int) -> pd.DataFrame:
    """
    Load scored Super PACs from pac_scores (written by Stage 1).
    Only include Super PACs that meet the threshold — below-threshold Super PACs
    are not reliable enough to use as terminal absorbing states.
    Returns DataFrame indexed by cmte_id with issue score columns.
    """
    with cursor(conn) as cur:
        cur.execute(f"""
            SELECT cmte_id, abortion_score, gun_score, union_score, environment_score
            FROM {SCHEMA}.{TBL_PAC_SCORES}
            WHERE pac_type   = 'super_pac'
              AND score_year  = %s
              AND NOT is_dangling
              AND percent_tracked >= %s
              AND tracked_spend   >= %s
        """, (year, MIN_PERCENT_TRACKED, MIN_TRACKED_DOLLARS))
        rows = cur.fetchall()

    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows).set_index("cmte_id")
    for col in ISSUES:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def _year_filter_clause(year: int) -> tuple[str, list]:
    if year >= FINAL_YEAR:
        return "SUBSTRING(transaction_dt FROM 5 FOR 4) = %s", [str(year)]
    else:
        return (
            "SUBSTRING(transaction_dt FROM 5 FOR 4) IN (%s, %s)",
            [str(year), str(year + 1)],
        )


def _load_pas2_edges(
    conn, year: int, super_pac_ids: set, scored_cand_ids: set, scored_spac_ids: set
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """
    Returns four DataFrames for the year window:
      edges_to_cand   — PAC→candidate direct donations (cand_id in scored set)
      edges_to_spac   — PAC→Super PAC donations (other_id in scored Super PAC set)
      edges_to_pac    — PAC→PAC donations (other_id starts 'C', not a Super PAC)
      total_spend_df  — total outflow per cmte_id (full denominator)

    Excludes Super PACs from the donor side (they run in Stage 1).
    Negative / zero amounts excluded.
    Super PAC→Super PAC and Super PAC→PAC edges excluded from donor side.
    """
    where_clause, params = _year_filter_clause(year)

    sql_total = f"""
        SELECT cmte_id, SUM(CAST(transaction_amt AS NUMERIC)) AS total_out
        FROM {SCHEMA}.stg_fec_pas2
        WHERE {where_clause}
          AND CAST(transaction_amt AS NUMERIC) > 0
          AND TRIM(COALESCE(transaction_amt, '')) != ''
        GROUP BY cmte_id
    """
    with cursor(conn) as cur:
        cur.execute(sql_total, params)
        total_df = pd.DataFrame(cur.fetchall())

    if total_df.empty:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    total_df["total_out"] = pd.to_numeric(total_df["total_out"], errors="coerce").fillna(0)
    total_map = dict(zip(total_df["cmte_id"], total_df["total_out"]))

    sql_txns = f"""
        SELECT
            cmte_id,
            NULLIF(TRIM(cand_id), '')    AS cand_id,
            NULLIF(TRIM(other_id), '')   AS other_id,
            CAST(transaction_amt AS NUMERIC) AS amt
        FROM {SCHEMA}.stg_fec_pas2
        WHERE {where_clause}
          AND CAST(transaction_amt AS NUMERIC) > 0
          AND TRIM(COALESCE(transaction_amt, '')) != ''
    """
    with cursor(conn) as cur:
        cur.execute(sql_txns, params)
        txns = pd.DataFrame(cur.fetchall())

    if txns.empty:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), total_df

    txns["amt"] = txns["amt"].apply(float)

    txns = txns[~txns["cmte_id"].isin(super_pac_ids)].copy()

    txns["total_out"] = txns["cmte_id"].map(total_map).fillna(0).astype(float)
    txns["weight"]    = np.where(
        txns["total_out"] > 0,
        txns["amt"] / txns["total_out"],
        0.0,
    )

    edges_to_cand = txns[
        txns["cand_id"].notna() & txns["cand_id"].isin(scored_cand_ids)
    ].copy()

    edges_to_spac = txns[
        txns["cand_id"].isna() &
        txns["other_id"].notna() &
        txns["other_id"].isin(scored_spac_ids)
    ].copy()

    edges_to_pac = txns[
        txns["cand_id"].isna() &
        txns["other_id"].notna() &
        txns["other_id"].str.startswith("C", na=False) &
        ~txns["other_id"].isin(super_pac_ids)
    ].copy()

    return edges_to_cand, edges_to_spac, edges_to_pac, total_df



def _find_dangling_nodes(
    all_pac_ids: list[str],
    edges_to_cand_df: pd.DataFrame,
    edges_to_spac_df: pd.DataFrame,
    edges_to_pac_df: pd.DataFrame,
) -> tuple[set, dict]:
    """
    Identify PACs with no reachable path to any scored terminal node
    (candidate or Super PAC).

    Algorithm — reverse BFS from the scored-terminal-adjacent set:
      1. Collect all PACs that directly reach a terminal
         (direct candidate donors + direct Super PAC donors).
      2. Build reverse adjacency: for every PAC→PAC edge (A→B), add B→A.
      3. BFS from the seed set through the reverse graph.
         Every visited node can reach a terminal.
      4. Unvisited nodes are dangling.

    This is O(V+E) — a single pass — versus the original O(V*(V+E)) recursive
    approach. No recursion depth risk on large graphs.

    Returns:
      dangling_set  — set of cmte_ids with no terminal path
      loop_members  — {cmte_id: [other cmte_ids in same isolated component]}
    """
    seed = set()
    if not edges_to_cand_df.empty:
        seed.update(edges_to_cand_df["cmte_id"].unique())
    if not edges_to_spac_df.empty:
        seed.update(edges_to_spac_df["cmte_id"].unique())

    reverse_adj: dict[str, set] = defaultdict(set)
    if not edges_to_pac_df.empty:
        for _, row in edges_to_pac_df.iterrows():
            reverse_adj[row["other_id"]].add(row["cmte_id"])

    reachable = set(seed)
    queue     = list(seed)
    while queue:
        node = queue.pop()
        for upstream in reverse_adj.get(node, set()):
            if upstream not in reachable:
                reachable.add(upstream)
                queue.append(upstream)

    all_pac_set  = set(all_pac_ids)
    dangling_set = all_pac_set - reachable

    forward_adj: dict[str, set] = defaultdict(set)
    if not edges_to_pac_df.empty:
        for _, row in edges_to_pac_df.iterrows():
            if row["cmte_id"] in dangling_set:
                forward_adj[row["cmte_id"]].add(row["other_id"])

    loop_members: dict[str, list] = {}
    for pac_id in dangling_set:
        visited = set()
        stack   = [pac_id]
        while stack:
            node = stack.pop()
            if node in visited:
                continue
            visited.add(node)
            stack.extend(forward_adj.get(node, set()) - visited)
        loop_members[pac_id] = sorted(visited - {pac_id})

    return dangling_set, loop_members



def _solve_markov(
    pac_ids: list[str],
    terminal_ids: list[str],
    terminal_scores_df: pd.DataFrame,
    edges_to_terminal_df: pd.DataFrame,
    edges_to_pac_df: pd.DataFrame,
) -> tuple[np.ndarray, np.ndarray]:
    """
    Build and solve the Markov absorption system with a unified terminal set
    (candidates + scored Super PACs).

    terminal_scores_df is indexed by terminal_id with ISSUES columns.
    NaN scores are handled per-issue after solving — they are NOT substituted
    with 0.0 in the score matrix, which would bias results toward zero.

    Returns:
      B  — (n_pacs × n_terminals) absorption probability matrix
      S  — (n_pacs × n_issues) issue scores, NaN where no scored terminal
           for that issue is reachable
    """
    n = len(pac_ids)
    m = len(terminal_ids)
    if n == 0 or m == 0:
        return np.zeros((n, m)), np.full((n, len(ISSUES)), np.nan)

    pac_idx      = {p: i for i, p in enumerate(pac_ids)}
    terminal_idx = {t: i for i, t in enumerate(terminal_ids)}

    if not edges_to_pac_df.empty:
        grp   = edges_to_pac_df.groupby(["cmte_id", "other_id"])["weight"].sum().reset_index()
        valid = grp[grp["cmte_id"].isin(pac_idx) & grp["other_id"].isin(pac_idx)]
        rows_q = [pac_idx[r] for r in valid["cmte_id"]]
        cols_q = [pac_idx[r] for r in valid["other_id"]]
        data_q = valid["weight"].tolist()
    else:
        rows_q, cols_q, data_q = [], [], []

    Q = csr_matrix((data_q, (rows_q, cols_q)), shape=(n, n))

    # Combine candidate edges and Super PAC edges into one terminal edge set.
    terminal_edge_frames = []
    if not edges_to_terminal_df.empty:
        terminal_edge_frames.append(
            edges_to_terminal_df[["cmte_id", "terminal_id", "weight"]]
        )

    if terminal_edge_frames:
        all_tedges = pd.concat(terminal_edge_frames, ignore_index=True)
        grp   = all_tedges.groupby(["cmte_id", "terminal_id"])["weight"].sum().reset_index()
        valid = grp[grp["cmte_id"].isin(pac_idx) & grp["terminal_id"].isin(terminal_idx)]
        rows_r = [pac_idx[r] for r in valid["cmte_id"]]
        cols_r = [terminal_idx[t] for t in valid["terminal_id"]]
        data_r = valid["weight"].tolist()
    else:
        rows_r, cols_r, data_r = [], [], []

    R = csr_matrix((data_r, (rows_r, cols_r)), shape=(n, m))

    # ── Solve (I - Q) B = R ───────────────────────────────────────────────────
    I_Q     = (speye(n, format="csc") - Q.tocsc())
    R_dense = R.toarray()
    B       = np.zeros((n, m))
    for j in range(m):
        rhs = R_dense[:, j]
        if rhs.any():
            B[:, j] = spsolve(I_Q, rhs)

    B = np.clip(B, 0.0, 1.0)


    S = np.full((n, len(ISSUES)), np.nan)

    for j, issue in enumerate(ISSUES):
        issue_scores_raw = terminal_scores_df[issue].reindex(terminal_ids)
        valid_mask       = issue_scores_raw.notna().values        # shape (m,)
        valid_scores     = issue_scores_raw.fillna(0.0).values    # safe to fill — masked below

        if not valid_mask.any():
            continue  
        B_valid      = B[:, valid_mask]          # (n, n_valid)
        scores_valid = valid_scores[valid_mask]  # (n_valid,)

        row_mass = B_valid.sum(axis=1)           # (n,)

        for i in range(n):
            if row_mass[i] > 0:
                S[i, j] = float(np.dot(B_valid[i], scores_valid) / row_mass[i])
                S[i, j] = min(max(S[i, j], 0.0), 100.0)

    return B, S



def _score_pac_year(year: int, conn) -> tuple[list[dict], list[dict]]:
    super_pac_ids    = _load_super_pac_ids(conn)
    cmte_names       = _load_committee_names(conn)
    cand_scores_df   = _load_candidate_scores(conn, year)
    spac_scores_df   = _load_super_pac_scores(conn, year)

    if cand_scores_df.empty and spac_scores_df.empty:
        log.warning(f"  Year {year}: no terminal scores available — skipping")
        return [], []

    scored_cand_ids = set(cand_scores_df.index) if not cand_scores_df.empty else set()
    scored_spac_ids = set(spac_scores_df.index) if not spac_scores_df.empty else set()

    log.info(
        f"  Year {year}: {len(scored_cand_ids):,} scored candidates | "
        f"{len(scored_spac_ids):,} scored Super PACs as terminals"
    )

    edges_to_cand, edges_to_spac, edges_to_pac, total_df = _load_pas2_edges(
        conn, year, super_pac_ids, scored_cand_ids, scored_spac_ids
    )

    if total_df.empty:
        log.warning(f"  Year {year}: no pas2 data")
        return [], []

    total_map  = dict(zip(total_df["cmte_id"], total_df["total_out"]))
    all_pac_ids = list(total_df["cmte_id"].unique())

    log.info(
        f"  Year {year}: {len(all_pac_ids):,} PACs | "
        f"{len(edges_to_cand):,} cand-edges | "
        f"{len(edges_to_spac):,} spac-edges | "
        f"{len(edges_to_pac):,} pac-edges"
    )

    dangling_set, loop_members = _find_dangling_nodes(
        all_pac_ids, edges_to_cand, edges_to_spac, edges_to_pac
    )

    dangling_rows = [
        {
            "cmte_id":         pac_id,
            "cmte_name":       cmte_names.get(pac_id),
            "score_year":      year,
            "total_spend":     float(total_map.get(pac_id, 0)),
            "tracked_spend":   0.0,
            "dangling_reason": "no_path_to_scored_terminal",
            "loop_members":    loop_members.get(pac_id, []),
        }
        for pac_id in dangling_set
    ]

    log.info(
        f"  Year {year}: {len(dangling_set):,} dangling PACs "
        f"({100*len(dangling_set)/max(len(all_pac_ids),1):.1f}%)"
    )

    solvable_pac_ids = [p for p in all_pac_ids if p not in dangling_set]
    if not solvable_pac_ids:
        log.warning(f"  Year {year}: no solvable PACs after dangling removal")
        return [], dangling_rows

 
    terminal_frames = []
    if not cand_scores_df.empty:
        terminal_frames.append(cand_scores_df[ISSUES])
    if not spac_scores_df.empty:
        terminal_frames.append(spac_scores_df[ISSUES])

    terminal_scores_df = pd.concat(terminal_frames) if terminal_frames else pd.DataFrame()
    terminal_ids       = list(terminal_scores_df.index)

    terminal_edge_parts = []
    if not edges_to_cand.empty:
        ec = edges_to_cand[edges_to_cand["cmte_id"].isin(solvable_pac_ids)].copy()
        ec = ec.rename(columns={"cand_id": "terminal_id"})
        terminal_edge_parts.append(ec[["cmte_id", "terminal_id", "weight"]])

    if not edges_to_spac.empty:
        es = edges_to_spac[edges_to_spac["cmte_id"].isin(solvable_pac_ids)].copy()
        es = es.rename(columns={"other_id": "terminal_id"})
        terminal_edge_parts.append(es[["cmte_id", "terminal_id", "weight"]])

    terminal_edges_df = (
        pd.concat(terminal_edge_parts, ignore_index=True)
        if terminal_edge_parts else pd.DataFrame(columns=["cmte_id", "terminal_id", "weight"])
    )

    ep = edges_to_pac[edges_to_pac["cmte_id"].isin(solvable_pac_ids)].copy()

    B, S = _solve_markov(
        solvable_pac_ids, terminal_ids,
        terminal_scores_df, terminal_edges_df, ep,
    )

    percent_tracked = np.sum(B, axis=1) * 100

    score_rows = []
    for i, pac_id in enumerate(solvable_pac_ids):
        total_spend   = float(total_map.get(pac_id, 0))
        pct_tracked   = float(percent_tracked[i])
        tracked_spend = total_spend * pct_tracked / 100 if total_spend > 0 else 0.0

        issue_scores = {}
        for j, issue in enumerate(ISSUES):
            val = S[i, j]
            if pct_tracked > 0 and not np.isnan(val):
                issue_scores[issue] = round(min(max(float(val), 0.0), 100.0), 4)
            else:
                issue_scores[issue] = None

        score_rows.append({
            "cmte_id":              pac_id,
            "cmte_name":            cmte_names.get(pac_id),
            "pac_type":             "pac",
            "score_year":           year,
            **issue_scores,
            "percent_tracked":      pct_tracked,
            "total_spend":          total_spend,
            "tracked_spend":        tracked_spend,
            "support_total_usd":    None,
            "oppose_total_usd":     None,
            "support_oppose_ratio": None,
            "is_dangling":          False,
        })

    # Dangling stubs in pac_scores
    for d in dangling_rows:
        score_rows.append({
            "cmte_id":              d["cmte_id"],
            "cmte_name":            d["cmte_name"],
            "pac_type":             "pac",
            "score_year":           year,
            **{issue: None for issue in ISSUES},
            "percent_tracked":      0.0,
            "total_spend":          d["total_spend"],
            "tracked_spend":        0.0,
            "support_total_usd":    None,
            "oppose_total_usd":     None,
            "support_oppose_ratio": None,
            "is_dangling":          True,
        })

    return score_rows, dangling_rows



def _write_dangling(conn, rows: list[dict]):
    if not rows:
        return
    sql = f"""
        INSERT INTO {SCHEMA}.{TBL_DANGLING_NODES}
          (cmte_id, cmte_name, score_year, total_spend, tracked_spend,
           dangling_reason, loop_members)
        VALUES %s
        ON CONFLICT (cmte_id, score_year) DO UPDATE SET
          total_spend     = EXCLUDED.total_spend,
          dangling_reason = EXCLUDED.dangling_reason,
          loop_members    = EXCLUDED.loop_members,
          logged_at       = NOW()
    """
    execute_values(conn, sql, [
        (r["cmte_id"], r["cmte_name"], r["score_year"],
         r["total_spend"], r["tracked_spend"],
         r["dangling_reason"], r["loop_members"])
        for r in rows
    ])
    log.info(f"  Wrote {len(rows):,} dangling node records")


def _write_scores(conn, rows: list[dict]):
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
          is_dangling           = EXCLUDED.is_dangling,
          scored_at             = NOW()
    """
    execute_values(conn, sql, [
        (r["cmte_id"], r["cmte_name"], r["pac_type"], r["score_year"],
         r["abortion_score"], r["gun_score"], r["union_score"], r["environment_score"],
         r["percent_tracked"], r["total_spend"], r["tracked_spend"],
         r["support_total_usd"], r["oppose_total_usd"], r["support_oppose_ratio"],
         r["is_dangling"])
        for r in rows
    ])
    log.info(f"  Wrote {len(rows):,} PAC score rows")


def _log_run(conn, year: int, n_scored: int, n_dangling: int, total: int):
    dangling_pct = round(100 * n_dangling / max(total, 1), 2)
    with cursor(conn) as cur:
        cur.execute(f"""
            INSERT INTO {SCHEMA}.{TBL_PIPELINE_LOG}
              (stage, score_year, pacs_scored, pacs_dangling, dangling_pct, notes)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, ("stage2_pac_markov", year, n_scored, n_dangling, dangling_pct,
              f"dangling_pct={dangling_pct}%"))



def run(years: list[int] = None):
    years = years or SCORE_YEARS
    conn  = get_conn()

    with cursor(conn) as cur:
        cur.execute(DDL_DANGLING)
        from pipeline.stage1_superpac_scores import DDL_PAC_SCORES, DDL_LOG
        cur.execute(DDL_PAC_SCORES)
        cur.execute(DDL_LOG)

    from pipeline.conservation import check_stage2

    for year in years:
        log.info(f"── PAC Markov scoring: year {year} ──")
        score_rows, dangling_rows = _score_pac_year(year, conn)

        _write_dangling(conn, dangling_rows)
        _write_scores(conn, score_rows)

        n_scored   = len([r for r in score_rows if not r["is_dangling"]])
        n_dangling = len(dangling_rows)
        total      = len(score_rows)
        _log_run(conn, year, n_scored, n_dangling, total)
        check_stage2(conn, year)

    conn.close()
    log.info("Stage 2 complete.")


if __name__ == "__main__":
    from utils.logging_setup import setup_logging
    import argparse
    setup_logging()
    parser = argparse.ArgumentParser()
    parser.add_argument("--years", nargs="+", type=int, default=None)
    args = parser.parse_args()
    run(years=args.years)