"""
Build company issue scores for one election cycle only.

Unlike build_company_scores.py, this script does not apply cycle decay or blend
multiple cycles. A dollar in the selected year is weighted only by candidate
power:

    weighted_amount = amount * candidate_power

Usage:
    python3 scripts/build_company_scores_by_year.py --year 2018
    python3 scripts/build_company_scores_by_year.py --years 2010 2012 2014 2016 2018 2020 2022 2024
    python3 scripts/build_company_scores_by_year.py --year 2020 --out data/clean/company_scores_2020.csv
"""

from __future__ import annotations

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
SCORES_BY_YEAR_DIR = os.path.join(CLEAN, "company_scores_by_year")
SCORECARDS_DIR = os.path.join(CLEAN, "scorecards")
DEFAULT_DBNAME = os.environ.get(
    "DATABASE_URL",
    "shoppyist",
)

ISSUES = {
    "labor": "Pro-Union Score",
    "environment": "Pro-Env Score",
    "abortion": "Pro-Choice Score",
    "gun_control": "Pro-Gun Control Score",
}

COMPOSITE_SCORE_COL = "Political Axis Score"
COMPOSITE_LABEL_COL = "Political Axis Label"
OLD_STYLE_SCORE_COLUMNS = [
    "Company",
    "Ticker",
    "total_donations",
    "c_amt",
    "p_amt",
    "c_count",
    "p_count",
    "source",
    "abortion_score",
    "gun_score",
    "union_score",
    "env_score",
    "abortion_lean",
    "gun_lean",
    "union_lean",
    "env_lean",
]
KEEP_DIAGNOSTIC_COLUMNS = [
    "score_year",
    "pro_life_score",
    "pro_gun_score",
    "political_axis_score",
    "political_axis_label",
    "total_positive_donation_rows",
    "candidate_match_rate",
    "scored_dollar_coverage",
    "score_confidence",
    "score_is_reliable",
    "individual_scored_dollars",
    "pac_scored_dollars",
    "pac_share_of_scored_dollars",
    "labor_scored_coverage_rate",
    "environment_scored_coverage_rate",
    "abortion_scored_coverage_rate",
    "gun_control_scored_coverage_rate",
]


def log_filter(step: str, n_before: int, n_after: int) -> None:
    dropped = n_before - n_after
    pct = dropped / n_before * 100 if n_before else 0.0
    print(f"[{step}] {n_before} rows -> {n_after} rows (dropped {dropped}, {pct:.1f}%)")


def load_companies(path: str) -> list[str]:
    with open(path) as f:
        return [line.strip() for line in f if line.strip()]


def safe_divide(numerator: float, denominator: float):
    if denominator == 0 or pd.isna(denominator):
        return pd.NA
    return numerator / denominator


def axis_label(score):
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


def lean_from_score(score):
    if pd.isna(score):
        return pd.NA
    return (score - 50) / 50


def output_source(individual_dollars: float, pac_dollars: float) -> str:
    has_individual = individual_dollars > 0
    has_pac = pac_dollars > 0
    if has_individual and has_pac:
        return "both"
    if has_individual:
        return "direct_only"
    if has_pac:
        return "pac_only"
    return "none"


def load_score_inputs(donation_path: str, pac_path: str | None) -> pd.DataFrame:
    donations = pd.read_csv(donation_path, dtype=str, low_memory=False)
    if "contribution_source" not in donations.columns:
        donations["contribution_source"] = "individual"
    donations["contribution_source"] = donations["contribution_source"].fillna("individual")
    print(f"[load] {len(donations):,} rows from {os.path.basename(donation_path)}")

    frames = [donations]
    if pac_path and os.path.exists(pac_path):
        pac = pd.read_csv(pac_path, dtype=str, low_memory=False)
        if not pac.empty:
            if "contribution_source" not in pac.columns:
                pac["contribution_source"] = "pac"
            pac["contribution_source"] = pac["contribution_source"].fillna("pac")
            frames.append(pac)
        print(f"[load] {len(pac):,} rows from {os.path.basename(pac_path)}")
    else:
        print("[load] PAC input not found; scoring individual donations only")

    combined = pd.concat(frames, ignore_index=True, sort=False)
    print(f"[load] {len(combined):,} combined scoring rows")
    return combined


def load_score_inputs_from_postgres(year: int, dbname: str) -> pd.DataFrame:
    query = """
        WITH base AS (
          SELECT
            matched_company,
            amount,
            cycle,
            contribution_source,
            cand_id
          FROM shoppyist.joined_donation_inputs_pg
          WHERE cycle = %(year)s

          UNION ALL

          SELECT
            matched_company,
            amount,
            cycle,
            contribution_source,
            cand_id
          FROM shoppyist.joined_pac_inputs_pg
          WHERE cycle = %(year)s
        )
        SELECT
          base.matched_company,
          base.amount,
          base.cycle,
          base.contribution_source,
          base.cand_id,
          COALESCE(scorecards.abortion_score, fallback.abortion) AS abortion,
          COALESCE(scorecards.environment_score, fallback.environment) AS environment,
          COALESCE(scorecards.gun_control_score, fallback.gun_control) AS gun_control,
          COALESCE(scorecards.labor_score, fallback.labor) AS labor,
          fallback.imputed,
          CASE
            WHEN scorecards.abortion_score IS NOT NULL THEN 'scorecard'
            WHEN fallback.abortion IS NOT NULL THEN 'candidate_issue_scores'
            ELSE NULL
          END AS abortion_score_source,
          CASE
            WHEN scorecards.environment_score IS NOT NULL THEN 'scorecard'
            WHEN fallback.environment IS NOT NULL THEN 'candidate_issue_scores'
            ELSE NULL
          END AS environment_score_source,
          CASE
            WHEN scorecards.gun_control_score IS NOT NULL THEN 'scorecard'
            WHEN fallback.gun_control IS NOT NULL THEN 'candidate_issue_scores'
            ELSE NULL
          END AS gun_control_score_source,
          CASE
            WHEN scorecards.labor_score IS NOT NULL THEN 'scorecard'
            WHEN fallback.labor IS NOT NULL THEN 'candidate_issue_scores'
            ELSE NULL
          END AS labor_score_source,
          (
            scorecards.abortion_score IS NULL
            AND fallback.abortion IS NOT NULL
            AND COALESCE(fallback.imputed, false)
          ) AS abortion_imputed,
          (
            scorecards.environment_score IS NULL
            AND fallback.environment IS NOT NULL
            AND COALESCE(fallback.imputed, false)
          ) AS environment_imputed,
          (
            scorecards.gun_control_score IS NULL
            AND fallback.gun_control IS NOT NULL
            AND COALESCE(fallback.imputed, false)
          ) AS gun_control_imputed,
          (
            scorecards.labor_score IS NULL
            AND fallback.labor IS NOT NULL
            AND COALESCE(fallback.imputed, false)
          ) AS labor_imputed
        FROM base
        LEFT JOIN shoppyist.scorecard_scores_joined scorecards
          ON scorecards.cand_id = base.cand_id
         AND scorecards.cycle = base.cycle
        LEFT JOIN shoppyist.candidate_issue_scores fallback
          ON fallback.cand_id = base.cand_id
    """
    with psycopg2.connect(dbname) as conn:
        rows = pd.read_sql_query(query, conn, params={"year": year})
    print(f"[load] {len(rows):,} combined Postgres scoring rows for {year}")
    return rows


def attach_fresh_issue_scores(rows: pd.DataFrame, issue_scores_path: str) -> pd.DataFrame:
    issue_cols = list(ISSUES.keys())
    if not os.path.exists(issue_scores_path) or "cand_id" not in rows.columns:
        return rows

    fresh = pd.read_csv(issue_scores_path, dtype=str)
    fresh_issue_cols = [c for c in issue_cols if c in fresh.columns]
    if not fresh_issue_cols:
        return rows

    for col in fresh_issue_cols:
        fresh[col] = pd.to_numeric(fresh[col], errors="coerce")
    rows = rows.drop(columns=[c for c in fresh_issue_cols if c in rows.columns])

    merge_cols = ["cand_id"] + fresh_issue_cols
    if "imputed" in fresh.columns:
        merge_cols.append("imputed")
    rows = rows.merge(fresh[merge_cols], on="cand_id", how="left")
    for col in fresh_issue_cols:
        rows[col] = pd.to_numeric(rows[col], errors="coerce")
    return rows


def log_score_sources(donations: pd.DataFrame) -> None:
    scorecard_counts = {
        issue: int(donations.get(f"{issue}_score_source", pd.Series(dtype=str)).eq("scorecard").sum())
        for issue in ISSUES
    }
    fallback_counts = {
        issue: int(
            donations.get(f"{issue}_score_source", pd.Series(dtype=str))
            .eq("candidate_issue_scores")
            .sum()
        )
        for issue in ISSUES
    }
    print(f"[score source] scorecard rows by issue: {scorecard_counts}")
    print(f"[score source] fallback rows by issue: {fallback_counts}")


def build_year_scores(
    year: int,
    companies_path: str,
    donation_path: str,
    pac_path: str | None,
    issue_scores_path: str,
    source: str = "postgres",
    dbname: str = DEFAULT_DBNAME,
) -> pd.DataFrame:
    companies = load_companies(companies_path)
    if source == "postgres":
        donations = load_score_inputs_from_postgres(year, dbname)
    else:
        donations = load_score_inputs(donation_path, pac_path)

    numeric_cols = ["amount", "cycle", "candidate_power", *ISSUES.keys()]
    for col in numeric_cols:
        if col in donations.columns:
            donations[col] = pd.to_numeric(donations[col], errors="coerce")

    n_before = len(donations)
    donations = donations[donations["cycle"].eq(year)].copy()
    log_filter(f"cycle == {year}", n_before, len(donations))

    n_before = len(donations)
    donations = donations[
        donations["matched_company"].notna()
        & donations["matched_company"].isin(companies)
    ].copy()
    log_filter("company_in_scope", n_before, len(donations))

    n_before = len(donations)
    donations = donations[
        donations["amount"].notna() & donations["amount"].gt(0)
    ].copy()
    log_filter("amount>0", n_before, len(donations))

    source_counts = donations["contribution_source"].value_counts(dropna=False)
    for contribution_source in ["individual", "pac"]:
        print(f"  {contribution_source} positive rows: {source_counts.get(contribution_source, 0):,}")

    if "candidate_power" not in donations.columns:
        donations["candidate_power"] = 1.0
    donations["candidate_power"] = donations["candidate_power"].fillna(1.0)
    donations["weighted_amount"] = donations["amount"] * donations["candidate_power"]

    if source == "csv":
        donations = attach_fresh_issue_scores(donations, issue_scores_path)
    log_score_sources(donations)
    has_imputed_col = "imputed" in donations.columns

    rows = []
    for company in companies:
        company_rows = donations[donations["matched_company"].eq(company)]
        total_rows = len(company_rows)
        total_dollars = company_rows["amount"].sum() if total_rows else 0.0
        individual_rows = company_rows[company_rows["contribution_source"].eq("individual")]
        pac_rows = company_rows[company_rows["contribution_source"].eq("pac")]
        candidate_match_rate = (
            company_rows["cand_id"].notna().mean() if total_rows and "cand_id" in company_rows else pd.NA
        )

        out = {
            "Company": company,
            "Ticker": pd.NA,
            "score_year": year,
            "total_donations": total_dollars,
            "c_amt": individual_rows["amount"].sum() if len(individual_rows) else 0.0,
            "p_amt": pac_rows["amount"].sum() if len(pac_rows) else 0.0,
            "c_count": len(individual_rows),
            "p_count": len(pac_rows),
            "total_positive_donation_rows": total_rows,
            "total_positive_donation_dollars": total_dollars,
            "total_positive_individual_rows": len(individual_rows),
            "total_positive_individual_dollars": individual_rows["amount"].sum() if len(individual_rows) else 0.0,
            "total_positive_pac_rows": len(pac_rows),
            "total_positive_pac_dollars": pac_rows["amount"].sum() if len(pac_rows) else 0.0,
            "candidate_match_rate": candidate_match_rate,
        }
        out["source"] = output_source(out["c_amt"], out["p_amt"])

        for issue, score_col in ISSUES.items():
            scored = company_rows[
                company_rows[issue].notna() & company_rows["weighted_amount"].gt(0)
            ]
            dollars = scored["weighted_amount"].sum() if len(scored) else 0.0
            raw_score = safe_divide((scored["weighted_amount"] * scored[issue]).sum(), dollars)
            out[score_col] = float(raw_score) * 100 if pd.notna(raw_score) else pd.NA
            out[f"{issue}_scored_rows"] = len(scored)
            out[f"{issue}_scored_dollars"] = dollars
            out[f"{issue}_scored_coverage_rate"] = safe_divide(len(scored), total_rows)

            if has_imputed_col and len(scored) > 0:
                issue_imputed_col = f"{issue}_imputed"
                imputed_mask = (
                    scored[issue_imputed_col].astype(bool)
                    if issue_imputed_col in scored.columns
                    else scored["imputed"].astype(str).str.lower().eq("true")
                )
                imputed_dollars = scored.loc[
                    imputed_mask,
                    "weighted_amount",
                ].sum()
                out[f"{issue}_imputed_rate"] = safe_divide(imputed_dollars, dollars)
            else:
                out[f"{issue}_imputed_rate"] = pd.NA

        scored_any = company_rows[[*ISSUES.keys()]].notna().any(axis=1) if total_rows else pd.Series(dtype=bool)
        scored_dollars = company_rows.loc[scored_any, "amount"].sum() if total_rows else 0.0
        weighted_scored_dollars = company_rows.loc[scored_any, "weighted_amount"].sum() if total_rows else 0.0
        individual_scored = scored_any & company_rows["contribution_source"].eq("individual") if total_rows else pd.Series(dtype=bool)
        pac_scored = scored_any & company_rows["contribution_source"].eq("pac") if total_rows else pd.Series(dtype=bool)
        individual_scored_weighted = company_rows.loc[individual_scored, "weighted_amount"].sum() if total_rows else 0.0
        pac_scored_weighted = company_rows.loc[pac_scored, "weighted_amount"].sum() if total_rows else 0.0
        coverage = safe_divide(scored_dollars, total_dollars)

        out["scored_dollar_coverage"] = coverage
        out["individual_scored_rows"] = int(individual_scored.sum()) if total_rows else 0
        out["individual_scored_dollars"] = company_rows.loc[individual_scored, "amount"].sum() if total_rows else 0.0
        out["individual_weighted_scored_dollars"] = individual_scored_weighted
        out["pac_scored_rows"] = int(pac_scored.sum()) if total_rows else 0
        out["pac_scored_dollars"] = company_rows.loc[pac_scored, "amount"].sum() if total_rows else 0.0
        out["pac_weighted_scored_dollars"] = pac_scored_weighted
        out["pac_share_of_scored_dollars"] = safe_divide(pac_scored_weighted, weighted_scored_dollars)

        confidence = score_confidence(
            float(coverage) if pd.notna(coverage) else float("nan"),
            total_rows,
        )
        out["score_confidence"] = confidence
        out["score_is_reliable"] = confidence == "high"

        out["Pro-Life Score"] = (
            100 - out["Pro-Choice Score"] if pd.notna(out["Pro-Choice Score"]) else pd.NA
        )
        out["Pro-Gun Score"] = (
            100 - out["Pro-Gun Control Score"] if pd.notna(out["Pro-Gun Control Score"]) else pd.NA
        )
        out["abortion_score"] = out["Pro-Choice Score"]
        out["gun_score"] = out["Pro-Gun Control Score"]
        out["union_score"] = out["Pro-Union Score"]
        out["env_score"] = out["Pro-Env Score"]
        out["abortion_lean"] = lean_from_score(out["abortion_score"])
        out["gun_lean"] = lean_from_score(out["gun_score"])
        out["union_lean"] = lean_from_score(out["union_score"])
        out["env_lean"] = lean_from_score(out["env_score"])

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
        out["pro_life_score"] = out["Pro-Life Score"]
        out["pro_gun_score"] = out["Pro-Gun Score"]
        out["political_axis_score"] = out[COMPOSITE_SCORE_COL]
        out["political_axis_label"] = out[COMPOSITE_LABEL_COL]
        rows.append(out)

    score_cols = [
        "Pro-Union Score", "Pro-Env Score", "Pro-Choice Score",
        "Pro-Life Score", "Pro-Gun Score", "Pro-Gun Control Score",
        COMPOSITE_SCORE_COL, COMPOSITE_LABEL_COL,
    ]
    diag_cols = []
    for issue in ISSUES:
        diag_cols += [
            f"{issue}_scored_rows", f"{issue}_scored_dollars",
            f"{issue}_scored_coverage_rate", f"{issue}_imputed_rate",
        ]

    out_df = pd.DataFrame(rows)
    keep = [
        *OLD_STYLE_SCORE_COLUMNS,
        *KEEP_DIAGNOSTIC_COLUMNS,
    ]
    return out_df[[c for c in keep if c in out_df.columns]]


def default_out_path(year: int) -> str:
    return os.path.join(SCORES_BY_YEAR_DIR, f"company_scores_{year}.csv")


def summarize_coverage(year: int, scores: pd.DataFrame) -> dict:
    scored_any = scores[
        [
            "union_score",
            "env_score",
            "abortion_score",
            "gun_score",
        ]
    ].notna().any(axis=1)
    composite_scored = scores["political_axis_score"].notna()
    return {
        "cycle": year,
        "companies_total": len(scores),
        "companies_with_any_issue_score": int(scored_any.sum()),
        "companies_with_composite_score": int(composite_scored.sum()),
        "high_confidence": int(scores["score_confidence"].eq("high").sum()),
        "medium_confidence": int(scores["score_confidence"].eq("medium").sum()),
        "low_confidence": int(scores["score_confidence"].eq("low").sum()),
    }


def write_coverage_summary(rows: list[dict], path: str) -> None:
    summary = pd.DataFrame(rows)
    summary.to_csv(path, index=False)
    print(f"Coverage summary -> {path}")
    for row in rows:
        print(
            "  {cycle}: {companies_with_any_issue_score:,} companies with any issue score; "
            "{companies_with_composite_score:,} composite scores "
            "(high={high_confidence:,}, medium={medium_confidence:,}, low={low_confidence:,})".format(
                **row
            )
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--year", type=int, default=None, help="Single FEC cycle to score, e.g. 2018")
    parser.add_argument("--years", type=int, nargs="+", default=None, help="FEC cycles to score")
    parser.add_argument("--companies", default=COMPANIES_FILE, help="Path to companies list txt file")
    parser.add_argument("--donations", default=JOINED_DONATIONS, help="Path to joined donations CSV")
    parser.add_argument("--pac-input", default=JOINED_PAC, help="Path to joined PAC inputs CSV")
    parser.add_argument("--issue-scores", default=ISSUE_SCORES_CSV, help="Path to candidate issue scores CSV")
    parser.add_argument("--source", choices=["postgres", "csv"], default="postgres", help="Scoring input source")
    parser.add_argument("--dbname", default=DEFAULT_DBNAME, help="Postgres database URL")
    parser.add_argument("--out-dir", default=SCORES_BY_YEAR_DIR, help="Directory for default yearly score CSVs")
    parser.add_argument("--out", default=None, help="Output CSV path")
    parser.add_argument(
        "--summary-out",
        default=None,
        help="Coverage summary CSV path when scoring one or more years",
    )
    args = parser.parse_args()

    years = args.years or ([args.year] if args.year is not None else None)
    if not years:
        parser.error("one of --year or --years is required")
    if args.out and len(years) > 1:
        parser.error("--out can only be used with a single --year")

    coverage_rows = []
    for year in years:
        out_path = args.out or os.path.join(args.out_dir, f"company_scores_{year}.csv")
        os.makedirs(os.path.dirname(out_path), exist_ok=True)

        scores = build_year_scores(
            year=year,
            companies_path=args.companies,
            donation_path=args.donations,
            pac_path=args.pac_input,
            issue_scores_path=args.issue_scores,
            source=args.source,
            dbname=args.dbname,
        )
        scores.to_csv(out_path, index=False)
        print(f"Wrote {len(scores):,} company score rows -> {out_path}")

        scored_companies = scores["union_score"].notna().sum()
        print(f"  Companies with at least one labor score: {scored_companies:,} / {len(scores):,}")
        if "score_confidence" in scores.columns:
            conf = scores["score_confidence"].value_counts()
            for level in ["high", "medium", "low"]:
                print(f"  {level} confidence: {conf.get(level, 0)}")
        coverage_rows.append(summarize_coverage(year, scores))

    summary_out = args.summary_out or os.path.join(args.out_dir, "coverage_summary.csv")
    write_coverage_summary(coverage_rows, summary_out)


if __name__ == "__main__":
    main()
