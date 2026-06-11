# lgbm_delta_model.py

import pandas as pd
import numpy as np
import lightgbm as lgb
from sklearn.metrics import mean_squared_error
import warnings
warnings.filterwarnings('ignore')

# ─────────────────────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────────────────────

ISSUES  = ['avg_abortion', 'avg_gun', 'avg_union', 'avg_environment']
RV_COLS = [f'RV_{i}' for i in ISSUES]

EXCLUSIONS = {
    'avg_abortion': {2019, 2015},
    'avg_gun':      {2019, 2021},
}

LGBM_PARAMS = {
    'objective':         'regression',
    'metric':            'rmse',
    'n_estimators':      1000,
    'learning_rate':     0.03,
    'max_depth':         -1,
    'num_leaves':        63,
    'min_child_samples': 20,
    'subsample':         0.8,
    'subsample_freq':    1,
    'colsample_bytree':  0.8,
    'reg_alpha':         0.1,
    'reg_lambda':        1.0,
    'random_state':      42,
    'n_jobs':            -1,
    'verbose':           -1,
}


FEATURE_COLS_BASE = [
    'is_election_year', 'is_presidential_year', 'weeks_to_nov_election',
    'is_primary_window', 'is_lame_duck',
    'week_of_year', 'month', 'quarter',
    'RV_total', 'RV_max_issue', 'RV_breadth',
    'RV_abortion_x_gun', 'RV_env_x_union',
    'n_active_issues', 'company_id',
    'log_donations', 'donations_lag1', 'donations_delta1',
    'sic_code',
]

def get_feature_cols_for_issue(issue, df_cols):
    rv_col     = f'RV_{issue}'
    candidates = FEATURE_COLS_BASE + [
        f'{rv_col}_lag1', f'{rv_col}_lag2', f'{rv_col}_lag4',
        f'{rv_col}_delta1', f'{rv_col}_delta4',
        f'{rv_col}_zscore',
        f'{issue}_level', f'{issue}_level_lag4',
        f'{issue}_company_activity_rate',
        *[f'RV_{other}_lag1' for other in ISSUES if other != issue],
    ]
    return [c for c in candidates if c in df_cols]


# ─────────────────────────────────────────────────────────────
# BUILD DELTA TARGETS
# ─────────────────────────────────────────────────────────────

def build_delta_targets(df):
    """
    Adds delta target columns:
        delta_target_{issue} = target_{issue} - RV_{issue}
    i.e. next-week RV minus current-week RV.

    The naive baseline for delta prediction is always 0 (no change),
    so baseline RMSE = std dev of the delta series itself.
    """
    df = df.copy()
    for issue in ISSUES:
        target_col = f'target_{issue}'
        rv_col     = f'RV_{issue}'
        if target_col in df.columns and rv_col in df.columns:
            df[f'delta_target_{issue}'] = df[target_col] - df[rv_col]
    return df


# ─────────────────────────────────────────────────────────────
# BASELINE: always predict delta = 0
# ─────────────────────────────────────────────────────────────

def compute_delta_baseline_metrics(df):
    """
    Baseline for delta task: predict zero change every week.
    RMSE = std dev of the actual deltas (since mean delta ≈ 0).
    Applies EXCLUSIONS identically to model evaluation.

    Prints year-by-year RMSE in the same format as the LGBM evaluation
    loop so results are directly comparable side by side.

    Returns
    -------
    avg_metrics  : dict {issue: avg_rmse}   — for use in LGBM lift calc
    year_metrics : dict {issue: {year: rmse}} — for year-by-year comparison
    """
    df = df.copy()
    df['year'] = df['year_week'].dt.year
    unique_years = sorted(df['year'].unique())

    baseline_metrics_raw = {issue: []        for issue in ISSUES}
    year_metrics         = {issue: {}        for issue in ISSUES}

    print("\nDelta Baseline (zero-change) | "
          f"Test years: {unique_years[2:]}")

    for test_year in unique_years[2:]:
        test_data  = df[df['year'] == test_year]
        test_rows  = len(test_data)
        print(f"\n--- Test Year: {test_year} | Test: {test_rows:,} ---")

        for issue in ISSUES:
            excluded_years = EXCLUSIONS.get(issue, set())
            if test_year in excluded_years:
                clean = issue.replace('avg_', '').capitalize()
                print(f"  {clean:<12} skipped (excluded year)")
                continue

            delta_col = f'delta_target_{issue}'
            if delta_col not in df.columns:
                continue

            y_true = test_data[delta_col].dropna().values
            y_pred = np.zeros(len(y_true))
            rmse   = np.sqrt(np.mean((y_true - y_pred) ** 2))

            baseline_metrics_raw[issue].append(rmse)
            year_metrics[issue][test_year] = rmse

            clean = issue.replace('avg_', '').capitalize()
            print(f"  {clean:<12} Baseline RMSE: {rmse:.4f}")

    # ── Final summary ──────────────────────────────────────────
    avg_metrics = {k: np.mean(v) for k, v in baseline_metrics_raw.items()}

    print("\n============= FINAL DELTA BASELINE SUMMARY =============")
    for issue in ISSUES:
        clean = issue.replace('avg_', '').capitalize()
        print(f"  {clean:<12} avg RMSE: {avg_metrics[issue]:.4f}")

    return avg_metrics, year_metrics


# ─────────────────────────────────────────────────────────────
# TRAINING + EVALUATION
# ─────────────────────────────────────────────────────────────

def evaluate_lgbm_delta_models(df, baseline_metrics=None, baseline_year_metrics=None):
    """
    Chronological walk-forward validation predicting the DELTA
    (next-week RV minus current-week RV) rather than the level.

    After prediction, companies are ranked by |residual| each week
    so the largest unexpected movers can be surfaced directly.

    baseline_metrics      : dict {issue: avg_rmse}      from compute_delta_baseline_metrics()
    baseline_year_metrics : dict {issue: {year: rmse}}  from compute_delta_baseline_metrics()
                            used to print year-by-year baseline vs LGBM side by side
    """
    df = df.copy()
    df['year'] = df['year_week'].dt.year
    unique_years = sorted(df['year'].unique())

    overall_metrics          = {issue: [] for issue in ISSUES}
    overall_dir_acc          = {issue: [] for issue in ISSUES}
    overall_p90              = {issue: [] for issue in ISSUES}
    overall_p95              = {issue: [] for issue in ISSUES}
    feature_importance_store = {issue: {} for issue in ISSUES}

    # Collect all residuals across folds for deviation analysis
    all_residuals = []

    print(f"\nLightGBM DELTA Validation | Test years: {unique_years[2:]}")

    for i in range(2, len(unique_years)):
        test_year  = unique_years[i]
        train_data = df[df['year'] <  test_year]
        test_data  = df[df['year'] == test_year]

        print(f"\n--- Test Year: {test_year} | "
              f"Train: {len(train_data):,} | Test: {len(test_data):,} ---")

        for issue in ISSUES:
            delta_col    = f'delta_target_{issue}'
            feature_cols = get_feature_cols_for_issue(issue, df.columns)

            excluded_years = EXCLUSIONS.get(issue, set())
            train_mask     = ~train_data['year'].isin(excluded_years)
            test_mask      = ~test_data['year'].isin(excluded_years)

            if test_mask.sum() == 0:
                print(f"  {issue} {test_year}: skipped (excluded year)")
                continue

            X_train = train_data.loc[train_mask, feature_cols]
            y_train = train_data.loc[train_mask, delta_col].fillna(0)
            X_test  = test_data.loc[test_mask,  feature_cols]
            y_test  = test_data.loc[test_mask,  delta_col].fillna(0)

            model = lgb.LGBMRegressor(**LGBM_PARAMS)
            model.fit(
                X_train, y_train,
                eval_set=[(X_test, y_test)],
                callbacks=[
                    lgb.early_stopping(50, verbose=False),
                    lgb.log_evaluation(period=-1),
                ],
            )

            y_pred   = model.predict(X_test)
            residual = y_test.values - y_pred
            rmse     = np.sqrt(mean_squared_error(y_test, y_pred))
            overall_metrics[issue].append(rmse)

            nonzero     = y_test.values != 0
            dir_acc     = np.mean(
                np.sign(y_pred[nonzero]) == np.sign(y_test.values[nonzero])
            ) if nonzero.sum() > 0 else float('nan')

            abs_res      = np.abs(residual)
            p50, p90, p95 = (np.percentile(abs_res, q)
                             for q in (50, 90, 95))

            overall_dir_acc[issue].append(dir_acc)
            overall_p90[issue].append(p90)
            overall_p95[issue].append(p95)

            # ── Store residuals for deviation ranking ──────────
            test_rows = test_data.loc[test_mask].copy()
            test_rows[f'pred_delta_{issue}']  = y_pred
            test_rows[f'actual_delta_{issue}'] = y_test.values
            test_rows[f'residual_{issue}']     = residual
            test_rows[f'abs_residual_{issue}'] = np.abs(residual)
            test_rows['issue'] = issue
            test_rows['test_year'] = test_year
            all_residuals.append(
                test_rows[['company_id', 'year_week', 'issue', 'test_year',
                            f'pred_delta_{issue}', f'actual_delta_{issue}',
                            f'residual_{issue}', f'abs_residual_{issue}']]
            )

            # Store feature importances for final fold only
            if i == len(unique_years) - 1:
                feature_importance_store[issue] = dict(
                    zip(feature_cols, model.feature_importances_)
                )

            clean       = issue.replace('avg_', '').capitalize()
            baseline_yr = (
                baseline_year_metrics.get(issue, {}).get(test_year)
                if baseline_year_metrics else None
            )
            if baseline_yr is not None:
                yr_lift = (baseline_yr - rmse) / baseline_yr * 100
                print(f"  {clean:<12} RMSE: {rmse:.4f}"
                      f"  |  Base: {baseline_yr:.4f}"
                      f"  |  Lift: {yr_lift:+.1f}%"
                      f"  |  DirAcc: {dir_acc:.1%}"
                      f"  |  p50: {p50:.3f}  p90: {p90:.3f}  p95: {p95:.3f}")
            else:
                print(f"  {clean:<12} RMSE: {rmse:.4f}"
                      f"  |  DirAcc: {dir_acc:.1%}"
                      f"  |  p50: {p50:.3f}  p90: {p90:.3f}  p95: {p95:.3f}")

    # ── FINAL SUMMARY ─────────────────────────────────────────
    print("\n============= FINAL DELTA MODEL SUMMARY =============")
    for issue in ISSUES:
        clean    = issue.replace('avg_', '').capitalize()
        avg_rmse = np.mean(overall_metrics[issue]) if overall_metrics[issue] else float('nan')
        avg_dir  = np.mean(overall_dir_acc[issue]) if overall_dir_acc[issue] else float('nan')
        avg_p90  = np.mean(overall_p90[issue])     if overall_p90[issue]     else float('nan')
        avg_p95  = np.mean(overall_p95[issue])     if overall_p95[issue]     else float('nan')

        line = f"  {clean:<12} avg RMSE: {avg_rmse:.4f}"

        if baseline_metrics and issue in baseline_metrics:
            lift = (baseline_metrics[issue] - avg_rmse) / baseline_metrics[issue] * 100
            line += f"  |  Baseline: {baseline_metrics[issue]:.4f}  |  Lift: {lift:+.1f}%"

        line += (f"  |  DirAcc: {avg_dir:.1%}"
                 f"  |  avg p90: {avg_p90:.3f}"
                 f"  |  avg p95: {avg_p95:.3f}")
        print(line)

    # ── RESIDUAL DISTRIBUTION SUMMARY (from stored residuals) ──
    if all_residuals:
        print("\n============= RESIDUAL DISTRIBUTION BY YEAR =============")
        combined = pd.concat(all_residuals, ignore_index=True)
        for issue in ISSUES:
            clean   = issue.replace('avg_', '').capitalize()
            abs_col = f'abs_residual_{issue}'
            res_col = f'residual_{issue}'
            act_col = f'actual_delta_{issue}'
            pred_col= f'pred_delta_{issue}'
            sub     = combined[combined['issue'] == issue].dropna(subset=[abs_col])
            if sub.empty:
                continue
            print(f"\n  {clean}:")
            print(f"  {'Year':<6}  {'p50':>6}  {'p90':>6}  {'p95':>6}  {'DirAcc':>8}")
            print(f"  {'----':<6}  {'---':>6}  {'---':>6}  {'---':>6}  {'------':>8}")
            for yr, grp in sub.groupby('test_year'):
                p50v = np.percentile(grp[abs_col], 50)
                p90v = np.percentile(grp[abs_col], 90)
                p95v = np.percentile(grp[abs_col], 95)
                nonzero = grp[act_col] != 0
                da = np.mean(
                    np.sign(grp.loc[nonzero, pred_col]) ==
                    np.sign(grp.loc[nonzero, act_col])
                ) if nonzero.sum() > 0 else float('nan')
                print(f"  {yr:<6}  {p50v:>6.3f}  {p90v:>6.3f}  {p95v:>6.3f}  {da:>8.1%}")

    print("\n============= TOP 10 FEATURES (Final Fold) =============")
    for issue in ISSUES:
        clean = issue.replace('avg_', '').capitalize()
        if not feature_importance_store[issue]:
            continue
        top10 = sorted(
            feature_importance_store[issue].items(),
            key=lambda x: x[1], reverse=True
        )[:10]
        print(f"\n  {clean}:")
        for feat, imp in top10:
            print(f"    {feat:<45} {imp:.4f}")

    # ── TOP DEVIATING COMPANIES ────────────────────────────────
    if all_residuals:
        residuals_df = pd.concat(all_residuals, ignore_index=True)
        print("\n============= TOP 20 UNEXPECTED MOVERS (by abs residual) =============")
        for issue in ISSUES:
            clean       = issue.replace('avg_', '').capitalize()
            abs_col     = f'abs_residual_{issue}'
            res_col     = f'residual_{issue}'
            actual_col  = f'actual_delta_{issue}'
            pred_col    = f'pred_delta_{issue}'
            issue_rows  = residuals_df[residuals_df['issue'] == issue].copy()
            if issue_rows.empty or abs_col not in issue_rows.columns:
                continue
            top_movers = (
                issue_rows
                .groupby('company_id')[abs_col]
                .mean()
                .sort_values(ascending=False)
                .head(20)
            )
            print(f"\n  {clean} — companies with largest avg unexpected delta:")
            for cid, val in top_movers.items():
                print(f"    company_id={cid:<8}  avg |residual|={val:.4f}")

    return overall_metrics, feature_importance_store, (residuals_df if all_residuals else None)


# ─────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    from xgboost_model import (
        fetch_weighted_issue_scores,
        build_issue_volatility_targets,
        build_xgb_features,
    )

    # ── 1. Load & process data ────────────────────────────────
    raw_panel = fetch_weighted_issue_scores()
    processed = build_issue_volatility_targets(raw_panel, lookup_window=8)

    # ── 2. Build delta targets ────────────────────────────────
    processed = build_delta_targets(processed)

    # ── 3. Zero-change baseline (prints year-by-year) ────────
    baseline_avg, baseline_by_year = compute_delta_baseline_metrics(processed)

    # ── 4. Build shared feature matrix ───────────────────────
    xgb_ready, label_encoder = build_xgb_features(processed)

    # ── 5. Train & evaluate delta model ──────────────────────
    print("\nRunning LightGBM Delta Model...")
    lgbm_metrics, importances, residuals_df = evaluate_lgbm_delta_models(
        xgb_ready,
        baseline_metrics=baseline_avg,
        baseline_year_metrics=baseline_by_year,
    )

    # ── 6. Optionally save residuals for downstream analysis ──
    if residuals_df is not None:
        residuals_df.to_csv('delta_residuals.csv', index=False)
        print("\nResiduals saved to delta_residuals.csv")  