# lgbm_model.py
import pandas as pd
import numpy as np
import lightgbm as lgb
from sklearn.metrics import mean_squared_error
from sklearn.preprocessing import LabelEncoder
import warnings
warnings.filterwarnings('ignore')

# ─────────────────────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────────────────────

ISSUES  = ['avg_abortion', 'avg_gun', 'avg_union', 'avg_environment']
RV_COLS = [f'RV_{i}' for i in ISSUES]

LGBM_PARAMS = {
    'objective':        'regression',
    'metric':           'rmse',
    'n_estimators':     1000,          # more trees than XGB — LightGBM is faster
    'learning_rate':    0.03,          # lower LR, more trees = better generalization
    'max_depth':        -1,            # no depth limit — LightGBM uses leaf-wise growth
    'num_leaves':       63,            # key LightGBM param: 2^max_depth - 1 = 63 for depth 6
    'min_child_samples': 20,           # equivalent to min_child_weight in XGB
    'subsample':        0.8,
    'subsample_freq':   1,
    'colsample_bytree': 0.8,
    'reg_alpha':        0.1,
    'reg_lambda':       1.0,
    'random_state':     42,
    'n_jobs':           -1,
    'verbose':          -1,
}

# ─────────────────────────────────────────────────────────────
# FEATURE COLUMNS  (identical to XGBoost for direct comparison)
# ─────────────────────────────────────────────────────────────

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
    rv_col = f'RV_{issue}'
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
# TRAINING + EVALUATION
# ─────────────────────────────────────────────────────────────

def evaluate_lgbm_models(df, baseline_metrics=None, xgb_metrics=None):
    """
    Identical chronological walk-forward loop as XGBoost.
    xgb_metrics: optional dict {issue: avg_rmse} from XGBoost run
                 to print direct head-to-head comparison.
    """
    df = df.copy()
    df['year'] = df['year_week'].dt.year
    unique_years = sorted(df['year'].unique())

    # Exclude known bad data (same as XGBoost)
    EXCLUSIONS = {
        'avg_abortion': {2019},
    }

    overall_metrics          = {issue: [] for issue in ISSUES}
    feature_importance_store = {issue: {} for issue in ISSUES}

    print(f"\nLightGBM Validation | Test years: {unique_years[2:]}")

    for i in range(2, len(unique_years)):
        test_year  = unique_years[i]
        train_data = df[df['year'] <  test_year]
        test_data  = df[df['year'] == test_year]

        print(f"\n--- Test Year: {test_year} | "
              f"Train: {len(train_data):,} | Test: {len(test_data):,} ---")

        for issue in ISSUES:
            target_col   = f'target_{issue}'
            feature_cols = get_feature_cols_for_issue(issue, df.columns)

            # Apply per-issue year exclusions
            excluded_years = EXCLUSIONS.get(issue, set())
            train_mask = ~train_data['year'].isin(excluded_years)
            test_mask  = ~test_data['year'].isin(excluded_years)

            if test_mask.sum() == 0:
                print(f"  {issue} {test_year}: skipped (excluded year)")
                continue

            X_train = train_data.loc[train_mask, feature_cols]
            y_train = train_data.loc[train_mask, target_col]
            X_test  = test_data.loc[test_mask, feature_cols]
            y_test  = test_data.loc[test_mask, target_col]

            model = lgb.LGBMRegressor(**LGBM_PARAMS)
            model.fit(
                X_train, y_train,
                eval_set=[(X_test, y_test)],
                callbacks=[lgb.early_stopping(50, verbose=False),
                           lgb.log_evaluation(period=-1)],
            )

            y_pred = model.predict(X_test)
            rmse   = np.sqrt(mean_squared_error(y_test, y_pred))
            overall_metrics[issue].append(rmse)

            if i == len(unique_years) - 1:
                feature_importance_store[issue] = dict(
                    zip(feature_cols, model.feature_importances_)
                )

            clean = issue.replace('avg_', '').capitalize()
            print(f"  {clean:<12} LGBM RMSE: {rmse:.4f}")

    # ── FINAL SUMMARY ─────────────────────────────────────────
    print("\n============= FINAL LGBM SUMMARY =============")
    for issue in ISSUES:
        clean    = issue.replace('avg_', '').capitalize()
        avg_rmse = np.mean(overall_metrics[issue]) if overall_metrics[issue] else float('nan')

        line = f"  {clean:<12} avg RMSE: {avg_rmse:.4f}"

        if baseline_metrics and issue in baseline_metrics:
            lift = (baseline_metrics[issue] - avg_rmse) / baseline_metrics[issue] * 100
            line += f"  |  Baseline: {baseline_metrics[issue]:.4f}  |  Lift: {lift:+.1f}%"

        if xgb_metrics and issue in xgb_metrics:
            xgb_avg = np.mean(xgb_metrics[issue])
            diff    = xgb_avg - avg_rmse
            line   += f"  |  XGB: {xgb_avg:.4f}  |  vs XGB: {diff:+.4f}"

        print(line)

    # ── TOP FEATURES (last fold) ───────────────────────────────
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
        for feat, score in top10:
            print(f"    {feat:<45} {score:.4f}")

    return overall_metrics, feature_importance_store


# ─────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    from xgboost_model import (
        fetch_weighted_issue_scores,
        build_issue_volatility_targets,
        build_xgb_features,
        evaluate_xgboost_models,
    )

    # ── 1. Load data ──────────────────────────────────────────
    raw_panel = fetch_weighted_issue_scores()
    processed = build_issue_volatility_targets(raw_panel, lookup_window=8)

    # ── 2. Baseline ───────────────────────────────────────────
    baseline_metrics_raw = {issue: [] for issue in ISSUES}
    processed['year'] = processed['year_week'].dt.year
    for test_year in sorted(processed['year'].unique())[2:]:
        test_data = processed[processed['year'] == test_year]
        for issue in ISSUES:
            y_true = test_data[f'target_{issue}'].values
            y_pred = test_data[f'RV_{issue}'].values
            baseline_metrics_raw[issue].append(
                np.sqrt(np.mean((y_true - y_pred) ** 2))
            )
    baseline_avg = {k: np.mean(v) for k, v in baseline_metrics_raw.items()}

    # ── 3. Build shared feature matrix ────────────────────────
    xgb_ready, label_encoder = build_xgb_features(processed)

    # ── 4. Run XGBoost first to get comparison metrics ────────
    print("Running XGBoost for comparison...")
    xgb_metrics, _ = evaluate_xgboost_models(
        xgb_ready, baseline_metrics=baseline_avg
    )

    # ── 5. Run LightGBM on same feature matrix ────────────────
    print("\nRunning LightGBM...")
    lgbm_metrics, importances = evaluate_lgbm_models(
        xgb_ready,
        baseline_metrics=baseline_avg,
        xgb_metrics=xgb_metrics,
    )