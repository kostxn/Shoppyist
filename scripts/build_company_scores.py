"""
Build v1 company issue scores from joined individual and PAC donation inputs.

Outputs data/clean/company_scores.csv with one row per company in
data/companies.txt. Scores are 0-100 and compatible with the sandbox company
score column names.
"""

import argparse
import os

import pandas as pd
import psycopg2

DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")
CLEAN = os.path.join(DATA_DIR, "clean")
COMPANIES_FILE = os.path.join(DATA_DIR, "companies.txt")
JOINED_DONATIONS = os.path.join(CLEAN, "joined_donation_inputs.csv")
JOINED_PAC = os.path.join(CLEAN, "joined_pac_inputs.csv")
ISSUE_SCORES_CSV = os.path.join(CLEAN, "candidate_issue_scores.csv")
OUT_CSV = os.path.join(CLEAN, "company_scores.csv")
OUT_DRIVERS = os.path.join(CLEAN, "company_score_drivers.csv")
ENTITY_FLAGS_FILE = os.path.join(DATA_DIR, "company_entity_flags.csv")
DEFAULT_DBNAME = os.environ.get(
    "DATABASE_URL",
    "shoppyist",
)
SCORE_CYCLES = [2010, 2012, 2014, 2016, 2018, 2020, 2022, 2024]
LATEST_CYCLE = max(SCORE_CYCLES)
COVERAGE_FLOOR = 0.20
MIN_SCORED_DOLLARS = 50_000

ISSUES = {
    "labor": "Pro-Union Score",
    "environment": "Pro-Env Score",
    "abortion": "Pro-Choice Score",
    "gun_control": "Pro-Gun Control Score",
}

COMPOSITE_SCORE_COL = "Political Axis Score"
COMPOSITE_LABEL_COL = "Political Axis Label"


def log_filter(step: str, n_before: int, n_after: int) -> None:
    dropped = n_before - n_after
    pct = dropped / n_before * 100 if n_before else 0.0
    print(f"[{step}] {n_before} rows -> {n_after} rows (dropped {dropped}, {pct:.1f}%)")


def load_companies() -> list[str]:
    with open(COMPANIES_FILE) as f:
        return [line.strip() for line in f if line.strip()]


def load_entity_flags(path: str) -> dict[str, dict]:
    if not os.path.exists(path):
        return {}
    df = pd.read_csv(path, dtype=str)
    return {row["company"]: row.to_dict() for _, row in df.iterrows()}


def safe_divide(numerator: float, denominator: float):
    if denominator == 0 or pd.isna(denominator):
        return pd.NA
    return numerator / denominator


def axis_label(score):
    # THRESHOLDS ARE PLACEHOLDER. Tune in Phase 3 after seeing the 1000-company
    # distribution. Do not edit these numbers without referencing
    # data/clean/score_distribution_report.txt.
    if pd.isna(score):
        return pd.NA
    if score < 35:
        return "Right"
    if score < 45:
        return "Center-right"
    if score <= 55:
        return "Center"
    if score <= 65:
        return "Center-left"
    return "Left"


def score_confidence(coverage: float, total_rows: int) -> str:
    if pd.isna(coverage):
        return "low"
    if coverage >= 0.50 and total_rows >= 20:
        return "high"
    if coverage >= 0.20 and total_rows >= 10:
        return "medium"
    return "low"


def cycle_decay(cycle):
    if pd.isna(cycle):
        return pd.NA
    cycle = int(cycle)
    if cycle == 2024:
        return 1.0
    if cycle == 2022:
        return 0.5
    if cycle == 2020:
        return 0.25
    return 0.5 ** ((LATEST_CYCLE - cycle) / 2)


def load_score_inputs() -> pd.DataFrame:
    donations = pd.read_csv(JOINED_DONATIONS, dtype=str, low_memory=False)
    if "contribution_source" not in donations.columns:
        donations["contribution_source"] = "individual"
    donations["contribution_source"] = donations["contribution_source"].fillna("individual")
    if "is_pac_contribution" not in donations.columns:
        donations["is_pac_contribution"] = False
    donations["is_pac_contribution"] = donations["is_pac_contribution"].fillna(False)
    print(f"[load] {len(donations)} rows from joined_donation_inputs.csv")

    frames = [donations]
    if os.path.exists(JOINED_PAC):
        pac = pd.read_csv(JOINED_PAC, dtype=str, low_memory=False)
        if not pac.empty:
            if "contribution_source" not in pac.columns:
                pac["contribution_source"] = "pac"
            pac["contribution_source"] = pac["contribution_source"].fillna("pac")
            if "is_pac_contribution" not in pac.columns:
                pac["is_pac_contribution"] = True
            pac["is_pac_contribution"] = pac["is_pac_contribution"].fillna(True)
            frames.append(pac)
        print(f"[load] {len(pac)} rows from joined_pac_inputs.csv")
    else:
        print("[load] joined_pac_inputs.csv not found; scoring individual donations only")

    combined = pd.concat(frames, ignore_index=True, sort=False)
    print(f"[load] {len(combined)} combined scoring rows")
    return combined


def build_scores() -> pd.DataFrame:
    companies = load_companies()
    entity_flags = load_entity_flags(ENTITY_FLAGS_FILE)
    donations = load_score_inputs()

    numeric_cols = ["amount", "cycle", "candidate_power", *ISSUES.keys()]
    for col in numeric_cols:
        if col in donations.columns:
            donations[col] = pd.to_numeric(donations[col], errors="coerce")

    # Restrict to the contribution cycles included in this score version.
    n_before = len(donations)
    donations = donations[donations["cycle"].isin(SCORE_CYCLES)].copy()
    log_filter(f"cycle in {'/'.join(str(cycle) for cycle in SCORE_CYCLES)}", n_before, len(donations))

    # Drop rows without a matched company in scope
    n_before = len(donations)
    donations = donations[
        donations["matched_company"].notna()
        & donations["matched_company"].isin(companies)
    ].copy()
    log_filter("company_in_scope", n_before, len(donations))

    # Drop rows with missing or non-positive amounts
    n_before = len(donations)
    donations = donations[
        donations["amount"].notna() & donations["amount"].gt(0)
    ].copy()
    log_filter("amount>0", n_before, len(donations))
    source_counts = donations["contribution_source"].value_counts(dropna=False)
    for source in ["individual", "pac"]:
        print(f"  {source} positive rows: {source_counts.get(source, 0):,}")

    if "candidate_power" not in donations.columns:
        donations["candidate_power"] = 1.0
    donations["candidate_power"] = donations["candidate_power"].fillna(1.0)
    donations["cycle_decay"] = donations["cycle"].map(cycle_decay)
    donations["weighted_amount"] = (
        donations["amount"] * donations["cycle_decay"] * donations["candidate_power"]
    )

    # Re-join fresh issue scores so stale pre-joined columns are overridden.
    # Voteview imputation was already applied in fetch_issue_scores.py; no further
    # party-average imputation is done here — see plan section 2.4.
    issue_cols = list(ISSUES.keys())
    if os.path.exists(ISSUE_SCORES_CSV) and "cand_id" in donations.columns:
        fresh = pd.read_csv(ISSUE_SCORES_CSV, dtype=str)
        fresh_issue_cols = [c for c in issue_cols if c in fresh.columns]
        for col in fresh_issue_cols:
            fresh[col] = pd.to_numeric(fresh[col], errors="coerce")
        donations.drop(columns=[c for c in fresh_issue_cols if c in donations.columns], inplace=True)
        # Bring in imputed flag alongside scores so we can compute imputed_rate
        merge_cols = ["cand_id"] + fresh_issue_cols
        if "imputed" in fresh.columns:
            merge_cols.append("imputed")
        donations = donations.merge(fresh[merge_cols], on="cand_id", how="left")
        for col in fresh_issue_cols:
            donations[col] = pd.to_numeric(donations[col], errors="coerce")

    has_imputed_col = "imputed" in donations.columns

    rows = []
    driver_rows = []
    for company in companies:
        company_rows = donations[donations["matched_company"].eq(company)]
        total_rows = len(company_rows)
        total_dollars = company_rows["amount"].sum() if total_rows else 0.0
        individual_rows = company_rows[company_rows["contribution_source"].eq("individual")]
        pac_rows = company_rows[company_rows["contribution_source"].eq("pac")]
        total_weighted = company_rows["weighted_amount"].dropna().sum() if total_rows else 0.0
        if "is_pac_contribution" in company_rows.columns:
            is_pac = company_rows["is_pac_contribution"].astype(str).str.lower().eq("true")
        elif "contribution_source" in company_rows.columns:
            is_pac = company_rows["contribution_source"].eq("pac")
        else:
            is_pac = pd.Series(False, index=company_rows.index)
        candidate_match_rate = (
            company_rows["cand_id"].notna().mean() if total_rows and "cand_id" in company_rows else pd.NA
        )

        out = {
            "Company": company,
            "donation_cycles": ",".join(str(cycle) for cycle in SCORE_CYCLES),
            "total_positive_donation_rows": total_rows,
            "total_positive_donation_dollars": total_dollars,
            "total_positive_individual_rows": len(individual_rows),
            "total_positive_individual_dollars": individual_rows["amount"].sum() if len(individual_rows) else 0.0,
            "total_positive_pac_rows": len(pac_rows),
            "total_positive_pac_dollars": pac_rows["amount"].sum() if len(pac_rows) else 0.0,
            "p_amt": company_rows.loc[is_pac, "amount"].sum() if total_rows else 0.0,
            "candidate_match_rate": candidate_match_rate,
        }

        # Decayed, candidate-power-weighted issue alignment across included cycles.
        # Input scores are on 0-1 scale; multiply by 100 here (once) to produce 0-100 output.
        # score_i = sum(weighted_amount * issue_score_i) / sum(weighted_amount)
        #           over rows where issue_score_i is not null AND weighted_amount > 0.
        for issue, score_col in ISSUES.items():
            scored = company_rows[
                company_rows[issue].notna() & company_rows["weighted_amount"].gt(0)
            ]
            dollars = scored["weighted_amount"].sum() if len(scored) else 0.0
            raw_score = safe_divide((scored["weighted_amount"] * scored[issue]).sum(), dollars)
            score = float(raw_score) * 100 if pd.notna(raw_score) else pd.NA
            out[score_col] = score
            out[f"{issue}_scored_rows"] = len(scored)
            out[f"{issue}_scored_dollars"] = dollars
            out[f"{issue}_scored_weighted_dollars"] = dollars
            out[f"{issue}_scored_coverage_rate"] = safe_divide(len(scored), total_rows)
            out[f"{issue}_dollar_coverage"] = (
                safe_divide(dollars, total_weighted) if total_weighted > 0 else pd.NA
            )

            # Share of scored dollars where the candidate's score was Voteview-imputed
            if has_imputed_col and len(scored) > 0:
                imputed_dollars = scored.loc[
                    scored["imputed"].astype(str).str.lower().eq("true"), "amount"
                ].sum()
                out[f"{issue}_imputed_rate"] = safe_divide(imputed_dollars, dollars)
            else:
                out[f"{issue}_imputed_rate"] = pd.NA

        # Coverage: share of dollars flowing to candidates with any issue score
        scored_any = company_rows[[*ISSUES.keys()]].notna().any(axis=1)
        scored_dollars = company_rows.loc[scored_any, "amount"].sum() if total_rows else 0.0
        weighted_scored_dollars = (
            company_rows.loc[scored_any, "weighted_amount"].sum() if total_rows else 0.0
        )
        individual_scored = (
            scored_any & company_rows["contribution_source"].eq("individual")
        )
        pac_scored = scored_any & company_rows["contribution_source"].eq("pac")
        individual_scored_weighted = (
            company_rows.loc[individual_scored, "weighted_amount"].sum() if total_rows else 0.0
        )
        pac_scored_weighted = (
            company_rows.loc[pac_scored, "weighted_amount"].sum() if total_rows else 0.0
        )
        coverage = safe_divide(scored_dollars, total_dollars)
        out["scored_dollar_coverage"] = coverage
        out["individual_scored_rows"] = int(individual_scored.sum()) if total_rows else 0
        out["individual_scored_dollars"] = (
            company_rows.loc[individual_scored, "amount"].sum() if total_rows else 0.0
        )
        out["individual_weighted_scored_dollars"] = individual_scored_weighted
        out["pac_scored_rows"] = int(pac_scored.sum()) if total_rows else 0
        out["pac_scored_dollars"] = (
            company_rows.loc[pac_scored, "amount"].sum() if total_rows else 0.0
        )
        out["pac_weighted_scored_dollars"] = pac_scored_weighted
        out["pac_share_of_scored_dollars"] = safe_divide(
            pac_scored_weighted,
            weighted_scored_dollars,
        )

        confidence = score_confidence(
            float(coverage) if pd.notna(coverage) else float("nan"),
            total_rows,
        )
        out["score_confidence"] = confidence
        coverages = [
            out[f"{issue}_dollar_coverage"] for issue in ISSUES
            if pd.notna(out.get(f"{issue}_dollar_coverage"))
        ]
        scored_dollars_list = [
            out[f"{issue}_scored_weighted_dollars"] for issue in ISSUES
            if pd.notna(out.get(f"{issue}_scored_weighted_dollars"))
        ]
        if coverages and scored_dollars_list:
            median_cov = sorted(coverages)[len(coverages) // 2]
            median_dollars = sorted(scored_dollars_list)[len(scored_dollars_list) // 2]
            out["score_is_reliable"] = bool(
                median_cov >= COVERAGE_FLOOR
                and median_dollars >= MIN_SCORED_DOLLARS
            )
        else:
            out["score_is_reliable"] = False

        out["Pro-Life Score"] = (
            100 - out["Pro-Choice Score"] if pd.notna(out["Pro-Choice Score"]) else pd.NA
        )
        out["Pro-Gun Score"] = (
            100 - out["Pro-Gun Control Score"] if pd.notna(out["Pro-Gun Control Score"]) else pd.NA
        )

        # Coverage-weighted composite. Only emit when >= 2 issues have medium+ confidence,
        # otherwise the composite would mix well-covered and poorly-covered issues with
        # equal weight, producing misleading averages.
        issue_scores_and_weights = [
            (out["Pro-Union Score"], out["labor_scored_dollars"]),
            (out["Pro-Env Score"], out["environment_scored_dollars"]),
            (out["Pro-Choice Score"], out["abortion_scored_dollars"]),
            (out["Pro-Gun Control Score"], out["gun_control_scored_dollars"]),
        ]
        valid = [(s, w) for s, w in issue_scores_and_weights if pd.notna(s) and w > 0]
        medium_issues = sum(
            1 for issue in ISSUES
            if (
                pd.notna(out.get(f"{issue}_scored_dollars"))
                and out[f"{issue}_scored_dollars"] > 0
                and pd.notna(out.get(f"{issue}_scored_coverage_rate"))
                and float(out[f"{issue}_scored_coverage_rate"]) >= 0.20
                and out.get(f"{issue}_scored_rows", 0) >= 10
            )
        )
        if valid and medium_issues >= 2:
            total_w = sum(w for _, w in valid)
            composite = sum(s * w for s, w in valid) / total_w
        else:
            composite = pd.NA

        out[COMPOSITE_SCORE_COL] = composite
        out[COMPOSITE_LABEL_COL] = axis_label(composite)

        flag = entity_flags.get(company, {})
        out["entity_status"] = flag.get("status", "active")
        out["entity_successor"] = flag.get("successor") or pd.NA
        out["scoring_note"] = flag.get("scoring_note") or pd.NA
        out["score_suppressed"] = flag.get("status", "active") in ("defunct", "gse")

        if total_rows > 0 and "cand_id" in company_rows.columns:
            grp_cols = ["cand_id"]
            for col in ("cand_name", "cand_party"):
                if col in company_rows.columns:
                    grp_cols.append(col)

            agg_map = {"weighted_amount": "sum"}
            for issue in ISSUES:
                if issue in company_rows.columns:
                    agg_map[issue] = "mean"

            grp = (
                company_rows[company_rows["cand_id"].notna()]
                .groupby(grp_cols, dropna=False)
                .agg(agg_map)
                .reset_index()
                .rename(columns={"weighted_amount": "weighted_dollars"})
                .sort_values("weighted_dollars", ascending=False)
                .head(20)
            )
            if not grp.empty:
                grp.insert(0, "matched_company", company)
                driver_rows.append(grp)

        rows.append(out)

    if driver_rows:
        drivers_df = pd.concat(driver_rows, ignore_index=True)
        os.makedirs(os.path.dirname(OUT_DRIVERS), exist_ok=True)
        drivers_df.to_csv(OUT_DRIVERS, index=False)
        print(f"Wrote {len(drivers_df):,} candidate driver rows -> {OUT_DRIVERS}")

    score_cols = [
        "Pro-Union Score", "Pro-Env Score", "Pro-Choice Score",
        "Pro-Life Score", "Pro-Gun Score", "Pro-Gun Control Score",
        COMPOSITE_SCORE_COL, COMPOSITE_LABEL_COL,
    ]
    out_df = pd.DataFrame(rows)
    keep = [
        "Company", *score_cols,
        "donation_cycles", "total_positive_donation_rows", "total_positive_donation_dollars",
        "total_positive_individual_rows", "total_positive_individual_dollars",
        "total_positive_pac_rows", "total_positive_pac_dollars", "p_amt",
        "candidate_match_rate", "scored_dollar_coverage",
        "individual_scored_rows", "individual_scored_dollars",
        "individual_weighted_scored_dollars",
        "pac_scored_rows", "pac_scored_dollars", "pac_weighted_scored_dollars",
        "pac_share_of_scored_dollars",
        "score_confidence", "score_is_reliable",
        "entity_status", "entity_successor", "scoring_note", "score_suppressed",
    ]
    for issue in ISSUES:
        keep.extend([
            f"{issue}_scored_rows",
            f"{issue}_scored_dollars",
            f"{issue}_scored_weighted_dollars",
            f"{issue}_scored_coverage_rate",
            f"{issue}_dollar_coverage",
            f"{issue}_imputed_rate",
        ])
    return out_df[[c for c in keep if c in out_df.columns]]


def cycle_decay_sql() -> str:
    cases = [
        f"WHEN cycle = {cycle} THEN {cycle_decay(cycle)}"
        for cycle in SCORE_CYCLES
    ]
    return "CASE " + " ".join(cases) + " ELSE NULL END"


def build_scores_from_postgres(dbname: str) -> pd.DataFrame:
    companies = load_companies()
    entity_flags = load_entity_flags(ENTITY_FLAGS_FILE)
    cycles_sql = ", ".join(str(cycle) for cycle in SCORE_CYCLES)
    decay_sql = cycle_decay_sql()
    issue_cols = ", ".join(ISSUES.keys())

    aggregate_sql = f"""
WITH base AS (
  SELECT
    matched_company,
    amount::numeric AS amount,
    cycle::integer AS cycle,
    contribution_source,
    cand_id,
    {issue_cols},
    imputed
  FROM shoppyist.joined_donation_inputs_pg
  WHERE cycle IN ({cycles_sql})

  UNION ALL

  SELECT
    matched_company,
    amount::numeric AS amount,
    cycle::integer AS cycle,
    contribution_source,
    cand_id,
    {issue_cols},
    imputed
  FROM shoppyist.joined_pac_inputs_pg
  WHERE cycle IN ({cycles_sql})
),
weighted AS (
  SELECT
    *,
    amount * ({decay_sql}) AS weighted_amount
  FROM base
  WHERE matched_company IS NOT NULL
    AND amount IS NOT NULL
    AND amount > 0
),
company AS (
  SELECT
    matched_company,
    count(*) AS total_positive_donation_rows,
    sum(amount) AS total_positive_donation_dollars,
    count(*) FILTER (WHERE contribution_source = 'individual') AS total_positive_individual_rows,
    sum(amount) FILTER (WHERE contribution_source = 'individual') AS total_positive_individual_dollars,
    count(*) FILTER (WHERE contribution_source = 'pac') AS total_positive_pac_rows,
    sum(amount) FILTER (WHERE contribution_source = 'pac') AS total_positive_pac_dollars,
    avg(CASE WHEN cand_id IS NOT NULL THEN 1.0 ELSE 0.0 END) AS candidate_match_rate,
    sum(weighted_amount) AS total_weighted_dollars,
    count(*) FILTER (
      WHERE labor IS NOT NULL OR environment IS NOT NULL OR abortion IS NOT NULL OR gun_control IS NOT NULL
    ) AS scored_any_rows,
    sum(amount) FILTER (
      WHERE labor IS NOT NULL OR environment IS NOT NULL OR abortion IS NOT NULL OR gun_control IS NOT NULL
    ) AS scored_any_dollars,
    sum(weighted_amount) FILTER (
      WHERE labor IS NOT NULL OR environment IS NOT NULL OR abortion IS NOT NULL OR gun_control IS NOT NULL
    ) AS scored_any_weighted_dollars,
    count(*) FILTER (
      WHERE contribution_source = 'individual'
        AND (labor IS NOT NULL OR environment IS NOT NULL OR abortion IS NOT NULL OR gun_control IS NOT NULL)
    ) AS individual_scored_rows,
    sum(amount) FILTER (
      WHERE contribution_source = 'individual'
        AND (labor IS NOT NULL OR environment IS NOT NULL OR abortion IS NOT NULL OR gun_control IS NOT NULL)
    ) AS individual_scored_dollars,
    sum(weighted_amount) FILTER (
      WHERE contribution_source = 'individual'
        AND (labor IS NOT NULL OR environment IS NOT NULL OR abortion IS NOT NULL OR gun_control IS NOT NULL)
    ) AS individual_weighted_scored_dollars,
    count(*) FILTER (
      WHERE contribution_source = 'pac'
        AND (labor IS NOT NULL OR environment IS NOT NULL OR abortion IS NOT NULL OR gun_control IS NOT NULL)
    ) AS pac_scored_rows,
    sum(amount) FILTER (
      WHERE contribution_source = 'pac'
        AND (labor IS NOT NULL OR environment IS NOT NULL OR abortion IS NOT NULL OR gun_control IS NOT NULL)
    ) AS pac_scored_dollars,
    sum(weighted_amount) FILTER (
      WHERE contribution_source = 'pac'
        AND (labor IS NOT NULL OR environment IS NOT NULL OR abortion IS NOT NULL OR gun_control IS NOT NULL)
    ) AS pac_weighted_scored_dollars
  FROM weighted
  GROUP BY matched_company
),
issue_agg AS (
  SELECT
    matched_company,
    count(*) FILTER (WHERE labor IS NOT NULL AND weighted_amount > 0) AS labor_scored_rows,
    sum(weighted_amount) FILTER (WHERE labor IS NOT NULL AND weighted_amount > 0) AS labor_scored_dollars,
    sum(weighted_amount * labor) FILTER (WHERE labor IS NOT NULL AND weighted_amount > 0) AS labor_score_numerator,
    sum(amount) FILTER (WHERE labor IS NOT NULL AND weighted_amount > 0 AND COALESCE(imputed, false)) AS labor_imputed_dollars,
    count(*) FILTER (WHERE environment IS NOT NULL AND weighted_amount > 0) AS environment_scored_rows,
    sum(weighted_amount) FILTER (WHERE environment IS NOT NULL AND weighted_amount > 0) AS environment_scored_dollars,
    sum(weighted_amount * environment) FILTER (WHERE environment IS NOT NULL AND weighted_amount > 0) AS environment_score_numerator,
    sum(amount) FILTER (WHERE environment IS NOT NULL AND weighted_amount > 0 AND COALESCE(imputed, false)) AS environment_imputed_dollars,
    count(*) FILTER (WHERE abortion IS NOT NULL AND weighted_amount > 0) AS abortion_scored_rows,
    sum(weighted_amount) FILTER (WHERE abortion IS NOT NULL AND weighted_amount > 0) AS abortion_scored_dollars,
    sum(weighted_amount * abortion) FILTER (WHERE abortion IS NOT NULL AND weighted_amount > 0) AS abortion_score_numerator,
    sum(amount) FILTER (WHERE abortion IS NOT NULL AND weighted_amount > 0 AND COALESCE(imputed, false)) AS abortion_imputed_dollars,
    count(*) FILTER (WHERE gun_control IS NOT NULL AND weighted_amount > 0) AS gun_control_scored_rows,
    sum(weighted_amount) FILTER (WHERE gun_control IS NOT NULL AND weighted_amount > 0) AS gun_control_scored_dollars,
    sum(weighted_amount * gun_control) FILTER (WHERE gun_control IS NOT NULL AND weighted_amount > 0) AS gun_control_score_numerator,
    sum(amount) FILTER (WHERE gun_control IS NOT NULL AND weighted_amount > 0 AND COALESCE(imputed, false)) AS gun_control_imputed_dollars
  FROM weighted
  GROUP BY matched_company
)
SELECT *
FROM company
LEFT JOIN issue_agg USING (matched_company)
"""

    with psycopg2.connect(dbname) as conn:
        aggregate = pd.read_sql_query(aggregate_sql, conn)
        driver_sql = f"""
WITH base AS (
  SELECT matched_company, amount::numeric AS amount, cycle::integer AS cycle,
         cand_id, cand_name, cand_party, {issue_cols}
  FROM shoppyist.joined_donation_inputs_pg
  WHERE cycle IN ({cycles_sql})

  UNION ALL

  SELECT matched_company, amount::numeric AS amount, cycle::integer AS cycle,
         cand_id, cand_name, cand_party, {issue_cols}
  FROM shoppyist.joined_pac_inputs_pg
  WHERE cycle IN ({cycles_sql})
),
grouped AS (
  SELECT
    matched_company,
    cand_id,
    cand_name,
    cand_party,
    sum(amount * ({decay_sql})) AS weighted_dollars,
    avg(labor) AS labor,
    avg(environment) AS environment,
    avg(abortion) AS abortion,
    avg(gun_control) AS gun_control
  FROM base
  WHERE matched_company IS NOT NULL
    AND cand_id IS NOT NULL
    AND amount IS NOT NULL
    AND amount > 0
  GROUP BY matched_company, cand_id, cand_name, cand_party
),
ranked AS (
  SELECT
    *,
    row_number() OVER (
      PARTITION BY matched_company
      ORDER BY weighted_dollars DESC
    ) AS rank
  FROM grouped
)
SELECT
  matched_company,
  cand_id,
  cand_name,
  cand_party,
  weighted_dollars,
  labor,
  environment,
  abortion,
  gun_control
FROM ranked
WHERE rank <= 20
ORDER BY matched_company, weighted_dollars DESC
"""
        drivers_df = pd.read_sql_query(driver_sql, conn)
    print(f"[postgres] loaded {len(aggregate):,} aggregated company rows")
    os.makedirs(os.path.dirname(OUT_DRIVERS), exist_ok=True)
    drivers_df.to_csv(OUT_DRIVERS, index=False)
    print(f"Wrote {len(drivers_df):,} candidate driver rows -> {OUT_DRIVERS}")
    aggregate = aggregate.set_index("matched_company")

    rows = []
    for company in companies:
        source = aggregate.loc[company].to_dict() if company in aggregate.index else {}
        total_rows = int(source.get("total_positive_donation_rows") or 0)
        total_dollars = float(source.get("total_positive_donation_dollars") or 0.0)
        total_weighted = float(source.get("total_weighted_dollars") or 0.0)
        scored_any_dollars = float(source.get("scored_any_dollars") or 0.0)
        scored_any_weighted = float(source.get("scored_any_weighted_dollars") or 0.0)

        out = {
            "Company": company,
            "donation_cycles": ",".join(str(cycle) for cycle in SCORE_CYCLES),
            "total_positive_donation_rows": total_rows,
            "total_positive_donation_dollars": total_dollars,
            "total_positive_individual_rows": int(source.get("total_positive_individual_rows") or 0),
            "total_positive_individual_dollars": float(source.get("total_positive_individual_dollars") or 0.0),
            "total_positive_pac_rows": int(source.get("total_positive_pac_rows") or 0),
            "total_positive_pac_dollars": float(source.get("total_positive_pac_dollars") or 0.0),
            "p_amt": float(source.get("total_positive_pac_dollars") or 0.0),
            "candidate_match_rate": source.get("candidate_match_rate", pd.NA),
            "scored_dollar_coverage": safe_divide(scored_any_dollars, total_dollars),
            "individual_scored_rows": int(source.get("individual_scored_rows") or 0),
            "individual_scored_dollars": float(source.get("individual_scored_dollars") or 0.0),
            "individual_weighted_scored_dollars": float(source.get("individual_weighted_scored_dollars") or 0.0),
            "pac_scored_rows": int(source.get("pac_scored_rows") or 0),
            "pac_scored_dollars": float(source.get("pac_scored_dollars") or 0.0),
            "pac_weighted_scored_dollars": float(source.get("pac_weighted_scored_dollars") or 0.0),
            "pac_share_of_scored_dollars": safe_divide(
                float(source.get("pac_weighted_scored_dollars") or 0.0),
                scored_any_weighted,
            ),
        }

        for issue, score_col in ISSUES.items():
            dollars = float(source.get(f"{issue}_scored_dollars") or 0.0)
            numerator = float(source.get(f"{issue}_score_numerator") or 0.0)
            rows_count = int(source.get(f"{issue}_scored_rows") or 0)
            out[score_col] = safe_divide(numerator, dollars)
            if pd.notna(out[score_col]):
                out[score_col] = float(out[score_col]) * 100
            out[f"{issue}_scored_rows"] = rows_count
            out[f"{issue}_scored_dollars"] = dollars
            out[f"{issue}_scored_weighted_dollars"] = dollars
            out[f"{issue}_scored_coverage_rate"] = safe_divide(rows_count, total_rows)
            out[f"{issue}_dollar_coverage"] = safe_divide(dollars, total_weighted)
            out[f"{issue}_imputed_rate"] = safe_divide(
                float(source.get(f"{issue}_imputed_dollars") or 0.0),
                dollars,
            )

        coverage = out["scored_dollar_coverage"]
        out["score_confidence"] = score_confidence(
            float(coverage) if pd.notna(coverage) else float("nan"),
            total_rows,
        )
        coverages = [
            out[f"{issue}_dollar_coverage"] for issue in ISSUES
            if pd.notna(out.get(f"{issue}_dollar_coverage"))
        ]
        scored_dollars_list = [
            out[f"{issue}_scored_weighted_dollars"] for issue in ISSUES
            if pd.notna(out.get(f"{issue}_scored_weighted_dollars"))
        ]
        if coverages and scored_dollars_list:
            median_cov = sorted(coverages)[len(coverages) // 2]
            median_dollars = sorted(scored_dollars_list)[len(scored_dollars_list) // 2]
            out["score_is_reliable"] = bool(
                median_cov >= COVERAGE_FLOOR
                and median_dollars >= MIN_SCORED_DOLLARS
            )
        else:
            out["score_is_reliable"] = False

        out["Pro-Life Score"] = (
            100 - out["Pro-Choice Score"] if pd.notna(out["Pro-Choice Score"]) else pd.NA
        )
        out["Pro-Gun Score"] = (
            100 - out["Pro-Gun Control Score"] if pd.notna(out["Pro-Gun Control Score"]) else pd.NA
        )

        issue_scores_and_weights = [
            (out["Pro-Union Score"], out["labor_scored_dollars"]),
            (out["Pro-Env Score"], out["environment_scored_dollars"]),
            (out["Pro-Choice Score"], out["abortion_scored_dollars"]),
            (out["Pro-Gun Control Score"], out["gun_control_scored_dollars"]),
        ]
        valid = [(s, w) for s, w in issue_scores_and_weights if pd.notna(s) and w > 0]
        medium_issues = sum(
            1 for issue in ISSUES
            if (
                pd.notna(out.get(f"{issue}_scored_dollars"))
                and out[f"{issue}_scored_dollars"] > 0
                and pd.notna(out.get(f"{issue}_scored_coverage_rate"))
                and float(out[f"{issue}_scored_coverage_rate"]) >= 0.20
                and out.get(f"{issue}_scored_rows", 0) >= 10
            )
        )
        if valid and medium_issues >= 2:
            total_w = sum(w for _, w in valid)
            composite = sum(s * w for s, w in valid) / total_w
        else:
            composite = pd.NA
        out[COMPOSITE_SCORE_COL] = composite
        out[COMPOSITE_LABEL_COL] = axis_label(composite)

        flag = entity_flags.get(company, {})
        out["entity_status"] = flag.get("status", "active")
        out["entity_successor"] = flag.get("successor") or pd.NA
        out["scoring_note"] = flag.get("scoring_note") or pd.NA
        out["score_suppressed"] = flag.get("status", "active") in ("defunct", "gse")
        rows.append(out)

    out_df = pd.DataFrame(rows)
    score_cols = [
        "Pro-Union Score", "Pro-Env Score", "Pro-Choice Score",
        "Pro-Life Score", "Pro-Gun Score", "Pro-Gun Control Score",
        COMPOSITE_SCORE_COL, COMPOSITE_LABEL_COL,
    ]
    keep = [
        "Company", *score_cols,
        "donation_cycles", "total_positive_donation_rows", "total_positive_donation_dollars",
        "total_positive_individual_rows", "total_positive_individual_dollars",
        "total_positive_pac_rows", "total_positive_pac_dollars", "p_amt",
        "candidate_match_rate", "scored_dollar_coverage",
        "individual_scored_rows", "individual_scored_dollars",
        "individual_weighted_scored_dollars",
        "pac_scored_rows", "pac_scored_dollars", "pac_weighted_scored_dollars",
        "pac_share_of_scored_dollars",
        "score_confidence", "score_is_reliable",
        "entity_status", "entity_successor", "scoring_note", "score_suppressed",
    ]
    for issue in ISSUES:
        keep.extend([
            f"{issue}_scored_rows",
            f"{issue}_scored_dollars",
            f"{issue}_scored_weighted_dollars",
            f"{issue}_scored_coverage_rate",
            f"{issue}_dollar_coverage",
            f"{issue}_imputed_rate",
        ])
    return out_df[[c for c in keep if c in out_df.columns]]


def write_distribution_report(scores: pd.DataFrame, path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = ["Score Distribution Report\n", "=" * 40 + "\n\n"]

    def pcts(series):
        s = series.dropna()
        if s.empty:
            return "no data"
        return (
            f"min={s.min():.1f}  p25={s.quantile(0.25):.1f}  "
            f"p50={s.median():.1f}  p75={s.quantile(0.75):.1f}  max={s.max():.1f}"
        )

    lines.append("total_positive_donation_dollars\n")
    lines.append(f"  {pcts(scores['total_positive_donation_dollars'])}\n\n")

    if "scored_dollar_coverage" in scores.columns:
        lines.append("scored_dollar_coverage\n")
        lines.append(f"  {pcts(scores['scored_dollar_coverage'])}\n\n")

    if "score_confidence" in scores.columns:
        conf_counts = scores["score_confidence"].value_counts()
        lines.append("score_confidence distribution\n")
        for level in ["high", "medium", "low"]:
            lines.append(f"  {level}: {conf_counts.get(level, 0)}\n")
        lines.append("\n")

    nan_composite = scores[COMPOSITE_SCORE_COL].isna().sum()
    lines.append(f"Companies with NaN composite score: {nan_composite}\n")

    with open(path, "w") as fh:
        fh.writelines(lines)
    print(f"Score distribution report → {path}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--companies", default=None, help="Path to companies list txt file")
    parser.add_argument("--donations", default=None, help="Path to joined donations CSV")
    parser.add_argument("--pac-input", default=None, help="Path to joined PAC inputs CSV")
    parser.add_argument("--out", default=None, help="Output CSV path")
    parser.add_argument("--cycles", type=int, nargs="+", default=None, help="Scoring cycles to include")
    parser.add_argument("--source", choices=["csv", "postgres"], default="csv", help="Scoring input source")
    parser.add_argument("--dbname", default=DEFAULT_DBNAME, help="Postgres connection string")
    args = parser.parse_args()

    global COMPANIES_FILE, JOINED_DONATIONS, JOINED_PAC, OUT_CSV, SCORE_CYCLES, LATEST_CYCLE
    if args.companies:
        COMPANIES_FILE = args.companies
    if args.donations:
        JOINED_DONATIONS = args.donations
    if args.pac_input:
        JOINED_PAC = args.pac_input
    if args.out:
        OUT_CSV = args.out
    if args.cycles:
        SCORE_CYCLES = sorted(args.cycles)
        LATEST_CYCLE = max(SCORE_CYCLES)

    os.makedirs(os.path.dirname(OUT_CSV), exist_ok=True)
    if args.source == "postgres":
        scores = build_scores_from_postgres(args.dbname)
    else:
        scores = build_scores()
    scores.to_csv(OUT_CSV, index=False)
    print(f"Wrote {len(scores):,} company score rows → {OUT_CSV}")

    scored_companies = scores["Pro-Union Score"].notna().sum()
    print(f"  Companies with at least one labor score: {scored_companies:,} / {len(scores):,}")

    if "score_confidence" in scores.columns:
        conf = scores["score_confidence"].value_counts()
        for level in ["high", "medium", "low"]:
            print(f"  {level} confidence: {conf.get(level, 0)}")

    report_path = os.path.join(CLEAN, "score_distribution_report.txt")
    write_distribution_report(scores, report_path)

    if {"score_is_reliable", "scored_dollar_coverage"}.issubset(scores.columns):
        unreliable = scores[
            scores["score_is_reliable"].eq(False) & scores[COMPOSITE_SCORE_COL].notna()
        ]
        if not unreliable.empty:
            print(f"  LOW-CONFIDENCE scores ({len(unreliable)} companies — coverage or row threshold not met):")
            for _, row in unreliable.iterrows():
                cov = row.get("scored_dollar_coverage")
                cov_str = f"{cov:.1%}" if pd.notna(cov) else "n/a"
                print(f"    {row['Company']:<30}  coverage={cov_str}  confidence={row.get('score_confidence')}  label={row[COMPOSITE_LABEL_COL]}")


if __name__ == "__main__":
    main()
