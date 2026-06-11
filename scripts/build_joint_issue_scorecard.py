#!/usr/bin/env python3
"""Join per-issue congressional scorecards into one candidate-year table.

Input scorecards are the normalized long files in data/clean/scorecards.
Output is keyed by year, then cand_id, with missing issue scores left null.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd


BASE = Path(__file__).resolve().parent.parent
SCORECARDS_DIR = BASE / "data" / "clean" / "scorecards"
DEFAULT_OUT = SCORECARDS_DIR / "joint_issue_scorecard.csv"

ISSUE_INPUTS = {
    "abortion": SCORECARDS_DIR / "abortion_scores_long.csv",
    "environment": SCORECARDS_DIR / "environment_scores_long.csv",
    "gun_control": SCORECARDS_DIR / "nra_grades_scored.csv",
    "labor": SCORECARDS_DIR / "labor_scores_long.csv",
}
ISSUE_ORDER = ["abortion", "environment", "gun_control", "labor"]
REQUIRED_COLUMNS = {"cand_id", "cand_name", "issue", "cycle", "normalized_score"}


def read_issue_scorecard(issue: str, path: Path) -> pd.DataFrame:
    if not path.exists():
        raise FileNotFoundError(f"{issue} scorecard not found: {path}")

    frame = pd.read_csv(path, dtype={"cand_id": str})
    missing = REQUIRED_COLUMNS - set(frame.columns)
    if missing:
        raise ValueError(f"{path} is missing required columns: {sorted(missing)}")

    frame = frame.copy()
    frame["cand_id"] = frame["cand_id"].astype("string").str.strip().str.upper()
    frame["cand_name"] = frame["cand_name"].astype("string").str.strip()
    frame["issue"] = frame["issue"].astype("string").str.strip().str.lower()
    frame["year"] = pd.to_numeric(frame["cycle"], errors="coerce").astype("Int64")
    frame["normalized_score"] = pd.to_numeric(frame["normalized_score"], errors="coerce")

    valid = (
        frame["cand_id"].notna()
        & frame["year"].notna()
        & frame["normalized_score"].notna()
        & frame["issue"].eq(issue)
    )
    return frame.loc[valid, ["year", "cand_id", "cand_name", "issue", "normalized_score"]]


def build_joint_scorecard(issue_inputs: dict[str, Path]) -> pd.DataFrame:
    frames = [read_issue_scorecard(issue, path) for issue, path in issue_inputs.items()]
    long = pd.concat(frames, ignore_index=True)
    if long.empty:
        return pd.DataFrame(columns=["year", "cand_id", "cand_name", *[f"{i}_score" for i in ISSUE_ORDER]])

    duplicate_keys = long.duplicated(["year", "cand_id", "issue"], keep=False)
    if duplicate_keys.any():
        dupes = long.loc[duplicate_keys, ["year", "cand_id", "issue"]].drop_duplicates()
        sample = dupes.head(10).to_dict("records")
        raise ValueError(f"Duplicate year/cand_id/issue scorecard rows found: {sample}")

    scores = (
        long.pivot(index=["year", "cand_id"], columns="issue", values="normalized_score")
        .rename(columns={issue: f"{issue}_score" for issue in ISSUE_ORDER})
        .reset_index()
    )
    scores.columns.name = None

    names = (
        long.groupby(["year", "cand_id"], as_index=False)["cand_name"]
        .agg(lambda values: ";".join(sorted({v for v in values.dropna() if v})))
        .replace({"cand_name": {"": pd.NA}})
    )

    joint = names.merge(scores, on=["year", "cand_id"], how="outer")
    ordered_columns = ["year", "cand_id", "cand_name", *[f"{issue}_score" for issue in ISSUE_ORDER]]
    for column in ordered_columns:
        if column not in joint.columns:
            joint[column] = pd.NA
    return joint[ordered_columns].sort_values(["year", "cand_id"], kind="mergesort")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()

    joint = build_joint_scorecard(ISSUE_INPUTS)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    joint.to_csv(args.out, index=False)

    issue_counts = {
        issue: int(joint[f"{issue}_score"].notna().sum())
        for issue in ISSUE_ORDER
    }
    print(f"Wrote {len(joint):,} candidate-year rows to {args.out}")
    print(f"Non-null issue scores: {issue_counts}")


if __name__ == "__main__":
    main()
