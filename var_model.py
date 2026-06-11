# var_model.py
import pandas as pd
import numpy as np
from statsmodels.tsa.vector_ar.var_model import VAR
from statsmodels.tsa.stattools import adfuller
from sklearn.metrics import mean_squared_error
import warnings
warnings.filterwarnings('ignore')

# ─────────────────────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────────────────────

ISSUES  = ['avg_abortion', 'avg_gun', 'avg_union', 'avg_environment']
RV_COLS = [f'RV_{i}' for i in ISSUES]

# How many lags to consider (VAR will select best via AIC up to this max)
MAX_LAGS = 8

# Minimum weeks of history a company needs to be included
MIN_WEEKS = 26

# ─────────────────────────────────────────────────────────────
# STATIONARITY HELPERS
# ─────────────────────────────────────────────────────────────

def check_stationarity(series, name=""):
    """
    Augmented Dickey-Fuller test.
    Returns True if series is stationary (p < 0.05).
    """
    clean = series.dropna()
    if len(clean) < 20:
        return True  # too short to test, assume stationary
    if clean.nunique() <= 1:
        return True  # constant series — already stationary, skip ADF
    result = adfuller(clean, autolag='AIC')
    return result[1] < 0.05  # p-value


def make_stationary(df, rv_cols):
    """
    VAR requires stationary inputs.
    If a series fails ADF test, first-difference it.
    Returns the (possibly differenced) df and a dict of which cols were differenced.
    """
    differenced = {}
    df_out = df.copy()
    for col in rv_cols:
        if not check_stationarity(df_out[col], col):
            df_out[col] = df_out[col].diff(1)
            differenced[col] = True
        else:
            differenced[col] = False
    return df_out, differenced


# ─────────────────────────────────────────────────────────────
# SINGLE-COMPANY VAR
# ─────────────────────────────────────────────────────────────

def fit_var_for_company(rv_series_df, max_lags=MAX_LAGS):
    """
    Fits a VAR model on a single company's RV time series.
    
    rv_series_df: DataFrame with columns [RV_avg_abortion, RV_avg_gun,
                  RV_avg_union, RV_avg_environment], indexed by year_week,
                  already sorted and gap-filled.
    
    Returns fitted VAR result or None if fitting fails.
    """
    # Need enough data to fit
    """
    Fits a VAR model on a single company's RV time series.
    """
    if len(rv_series_df) < MIN_WEEKS:
        return None, None

    df = rv_series_df.copy()

    # ── Clip extreme RV values before fitting ─────────────────
    # Gap-fill zeros create artificial spikes; winsorize at 99th percentile
    for col in RV_COLS:
        p99 = df[col].quantile(0.99)
        if p99 > 0:
            df[col] = df[col].clip(upper=p99)

    # ── Drop all-zero columns — VAR can't handle them ─────────
    nonzero_cols = [c for c in RV_COLS if df[c].std() > 0]
    if len(nonzero_cols) < 2:
        return None, None   # need at least 2 variables for VAR

    df, differenced = make_stationary(df[nonzero_cols], nonzero_cols)
    df = df.dropna()

    if len(df) < max_lags + 10:
        return None, None

    try:
        model  = VAR(df[nonzero_cols])
        result = model.fit(maxlags=max_lags, ic='aic', verbose=False)
        # Attach which cols were actually used so forecast knows
        result._active_cols = nonzero_cols
        return result, differenced
    except Exception as e:
        return None, None


def forecast_var(fitted_result, history_df, differenced, steps=1):
    """
    1-step-ahead forecast from a fitted VAR, with sanity checks.
    """
    active_cols = getattr(fitted_result, '_active_cols', RV_COLS)
    lag_order   = fitted_result.k_ar

    # Clip history the same way training data was clipped
    history_clipped = history_df.copy()
    for col in active_cols:
        if col in history_clipped.columns:
            p99 = history_clipped[col].quantile(0.99)
            if p99 > 0:
                history_clipped[col] = history_clipped[col].clip(upper=p99)

    last_obs = history_clipped[active_cols].dropna().values[-lag_order:]

    if len(last_obs) < lag_order:
        return None

    try:
        forecast = fitted_result.forecast(last_obs, steps=steps)

        result = {}
        for j, col in enumerate(active_cols):
            val = forecast[steps - 1, j]
            if differenced.get(col, False):
                last_level = history_clipped[col].dropna().iloc[-1]
                val = last_level + val
            # Sanity cap: forecast can't exceed 3x the training max
            train_max = history_clipped[col].max()
            val = np.clip(val, 0.0, max(train_max * 3, 1.0))
            result[col] = val

        # Fill in any cols that were dropped (all-zero) with 0
        for col in RV_COLS:
            if col not in result:
                result[col] = 0.0

        return result
    except Exception:
        return None


# ─────────────────────────────────────────────────────────────
# CHRONOLOGICAL WALK-FORWARD EVALUATION
# ─────────────────────────────────────────────────────────────

def evaluate_var_models(df_panel, baseline_metrics=None):
    """
    
    Same chronological forward-chaining loop as XGBoost.
    For each test year:
      - For each company with enough history, fit VAR on all prior weeks
      - Forecast one week ahead for every week in the test year
      - Compare to actual next-week RV (target_{issue})

    df_panel: output of build_issue_volatility_targets(), must contain
              RV_* cols, target_* cols, matched_name, year_week.
    """
    
    df = df_panel.copy()
    df['year'] = df['year_week'].dt.year
    unique_years = sorted(df['year'].unique())
    test_years   = unique_years[2:]

    overall_metrics = {issue: [] for issue in ISSUES}
    per_year_rmse   = {issue: {} for issue in ISSUES}

    print(f"\nVAR Walk-Forward Validation | Test years: {test_years}")

    for test_year in test_years:
        print(f"\n--- Test Year: {test_year} ---")

        train_df = df[df['year'] <  test_year]
        test_df  = df[df['year'] == test_year]

        companies_in_test = test_df['matched_name'].unique()

        # Accumulators for this fold
        fold_preds  = {issue: [] for issue in ISSUES}
        fold_actuals = {issue: [] for issue in ISSUES}

        n_fitted    = 0
        n_skipped   = 0

        for company in companies_in_test:
            # Full history up to (but not including) test year
            # ── Only use weeks where company was actually active ──
            company_train = (
                train_df[
                    (train_df['matched_name'] == company) &
                    (train_df['total_donations'] > 0)        # ← active weeks only
                ]
                .sort_values('year_week')
                .set_index('year_week')
            )
            company_test = (
                test_df[
                    (test_df['matched_name'] == company) &
                    (test_df['total_donations'] > 0)          # ← active weeks only
                ]
                .sort_values('year_week')
            )

            if len(company_train) < MIN_WEEKS:
                n_skipped += 1
                continue

            # Fit VAR on this company's full training history
            fitted, differenced = fit_var_for_company(company_train[RV_COLS])

            if fitted is None:
                n_skipped += 1
                continue

            n_fitted += 1

            # For each test week, forecast 1 step ahead using all data
            # available up to that point (expanding window within test year)
            for _, test_row in company_test.iterrows():
                test_week = test_row['year_week']

                # History = all training data + test weeks before this one
                history_so_far = pd.concat([
                    company_train[RV_COLS],
                    test_df[
                        (test_df['matched_name'] == company) &
                        (test_df['year_week']    <  test_week)
                    ].set_index('year_week')[RV_COLS]
                ])

                forecast = forecast_var(fitted, history_so_far, differenced, steps=1)

                if forecast is None:
                    continue

                for issue in ISSUES:
                    rv_col     = f'RV_{issue}'
                    target_col = f'target_{issue}'
                    if target_col in test_row and not pd.isna(test_row[target_col]):
                        fold_preds[issue].append(forecast[rv_col])
                        fold_actuals[issue].append(test_row[target_col])

        print(f"  Companies fitted: {n_fitted} | skipped: {n_skipped}")

        for issue in ISSUES:
            if not fold_actuals[issue]:
                continue
            y_true = np.array(fold_actuals[issue])
            y_pred = np.array(fold_preds[issue])
            rmse   = np.sqrt(mean_squared_error(y_true, y_pred))
            overall_metrics[issue].append(rmse)
            per_year_rmse[issue][test_year] = rmse
            clean = issue.replace('avg_', '').capitalize()
            print(f"  {clean:<12} VAR RMSE: {rmse:.4f}")

    # ── FINAL SUMMARY ─────────────────────────────────────────
    print("\n============= FINAL VAR SUMMARY =============")
    for issue in ISSUES:
        clean    = issue.replace('avg_', '').capitalize()
        avg_rmse = np.mean(overall_metrics[issue]) if overall_metrics[issue] else float('nan')
        line     = f"  {clean:<12} avg RMSE: {avg_rmse:.4f}"
        if baseline_metrics and issue in baseline_metrics:
            lift = (baseline_metrics[issue] - avg_rmse) / baseline_metrics[issue] * 100
            line += f"  |  Baseline: {baseline_metrics[issue]:.4f}  |  Lift: {lift:+.1f}%"
        print(line)

    return overall_metrics, per_year_rmse


# ─────────────────────────────────────────────────────────────
# MAIN — runs standalone or importable from xgboost_model.py
# ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    # Import data pipeline from your existing script
    from xgboost_model import (
        fetch_weighted_issue_scores,
        build_issue_volatility_targets,
    )

    # ── 1. Load data (reuses your existing Postgres pipeline) ─
    raw_panel = fetch_weighted_issue_scores()
    processed = build_issue_volatility_targets(raw_panel, lookup_window=8)

    # ── 2. Naive baseline for lift comparison ─────────────────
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

    # ── 3. Run VAR evaluation ─────────────────────────────────
    overall_metrics, per_year = evaluate_var_models(
        processed, baseline_metrics=baseline_avg
    )