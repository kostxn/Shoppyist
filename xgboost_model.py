# xgboost_model.py
import pandas as pd
import numpy as np
import xgboost as xgb
from sklearn.metrics import mean_squared_error
from sklearn.preprocessing import LabelEncoder
import psycopg2
from sqlalchemy import create_engine
import warnings
warnings.filterwarnings('ignore')

# ─────────────────────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────────────────────

DB_CONFIG = {
    'host':     'localhost',
    'port':     5432,
    'dbname':   'lobbyview',
    'user':     'postgres',
    'password': 'Madfrog798238*',
    'schema':   'shoppyist',
    'table':    'donation_modeling_features',
}

ISSUES  = ['avg_abortion', 'avg_gun', 'avg_union', 'avg_environment']
RV_COLS = [f'RV_{i}' for i in ISSUES]

ELECTION_YEARS     = {2000,2002,2004,2006,2008,2010,2012,2014,2016,2018,2020,2022,2024}
PRESIDENTIAL_YEARS = {2000,2004,2008,2012,2016,2020,2024}
PRIMARY_WINDOWS = {
    2016: (pd.Timestamp('2016-02-01'), pd.Timestamp('2016-07-31')),
    2018: (pd.Timestamp('2018-02-01'), pd.Timestamp('2018-09-30')),
    2020: (pd.Timestamp('2020-02-01'), pd.Timestamp('2020-08-31')),
    2022: (pd.Timestamp('2022-02-01'), pd.Timestamp('2022-09-30')),
    2024: (pd.Timestamp('2024-02-01'), pd.Timestamp('2024-09-30')),
}
LAME_DUCK_WINDOWS = {
    year: (pd.Timestamp(f'{year}-11-01'), pd.Timestamp(f'{year+1}-01-20'))
    for year in PRESIDENTIAL_YEARS
}

# ─────────────────────────────────────────────────────────────
# STEP 1: LOAD FROM POSTGRES & AGGREGATE TO WEEKLY PANEL
# ─────────────────────────────────────────────────────────────

def get_engine():
    url = (
        f"postgresql+psycopg2://{DB_CONFIG['user']}:{DB_CONFIG['password']}"
        f"@{DB_CONFIG['host']}:{DB_CONFIG['port']}/{DB_CONFIG['dbname']}"
    )
    return create_engine(url)


def fetch_weighted_issue_scores():
    """
    Pulls only the columns we need from the 26M-row table,
    aggregates to (matched_name x week) with donation-weighted issue scores.
    The heavy groupby is pushed to Postgres to avoid loading 26M rows into RAM.
    """
    print("Connecting to Postgres and aggregating weekly panel...")

    sql = f"""
        SELECT
            matched_name,
            DATE_TRUNC('week', transaction_dt)::date          AS year_week,
            SUM(transaction_amt)                               AS total_donations,
            COUNT(*)                                           AS n_transactions,
            -- Donation-amount-weighted average issue scores
            SUM(pac_abortion_score    * transaction_amt)
                / NULLIF(SUM(transaction_amt), 0)              AS avg_abortion,
            SUM(pac_gun_score         * transaction_amt)
                / NULLIF(SUM(transaction_amt), 0)              AS avg_gun,
            SUM(pac_union_score       * transaction_amt)
                / NULLIF(SUM(transaction_amt), 0)              AS avg_union,
            SUM(pac_environment_score * transaction_amt)
                / NULLIF(SUM(transaction_amt), 0)              AS avg_environment,
            -- Static company metadata (mode via first non-null)
            MAX(ticker)                                        AS ticker,
            MAX(sic_code)                                      AS sic_code,
            MAX(hq_state)                                      AS hq_state
        FROM {DB_CONFIG['schema']}.{DB_CONFIG['table']}
        WHERE matched_name   IS NOT NULL
          AND transaction_dt IS NOT NULL
          AND transaction_amt > 0
        GROUP BY matched_name, DATE_TRUNC('week', transaction_dt)
        ORDER BY matched_name, year_week
    """

    engine = get_engine()
    print("  Running aggregation query (may take 1-2 min on 26M rows)...")
    panel = pd.read_sql(sql, engine)
    engine.dispose()

    print(f"  Raw panel: {len(panel):,} rows from Postgres")

    # ── Convert types ──────────────────────────────────────────
    panel['year_week']       = pd.to_datetime(panel['year_week'])
    panel['total_donations'] = pd.to_numeric(panel['total_donations'], errors='coerce').fillna(0)

    for col in ISSUES:
        panel[col] = pd.to_numeric(panel[col], errors='coerce').fillna(0)

    # ── Fill gaps: every company needs a row for every week ────
    # (XGBoost lag features need a complete, gapless time index)
    print("  Filling weekly gaps per company...")
    all_weeks     = pd.date_range(panel['year_week'].min(),
                                  panel['year_week'].max(), freq='W-MON')
    all_companies = panel['matched_name'].unique()

    full_idx = pd.MultiIndex.from_product(
        [all_companies, all_weeks], names=['matched_name', 'year_week']
    )
    panel = (
        panel
        .set_index(['matched_name', 'year_week'])
        .reindex(full_idx)
        .reset_index()
    )

    # Forward-fill static metadata; zero-fill activity columns
    for meta in ['ticker', 'sic_code', 'hq_state']:
        if meta in panel.columns:
            panel[meta] = panel.groupby('matched_name')[meta].ffill().bfill()

    for col in ISSUES + ['total_donations', 'n_transactions']:
        panel[col] = panel[col].fillna(0)

    print(f"  Final panel after gap-fill: {len(panel):,} rows | "
          f"{panel['matched_name'].nunique():,} companies | "
          f"{panel['year_week'].nunique():,} weeks")
    return panel


# ─────────────────────────────────────────────────────────────
# STEP 2: ROLLING VOLATILITY + TARGETS
# ─────────────────────────────────────────────────────────────

def build_issue_volatility_targets(panel, lookup_window=8):
    """
    RV_{issue}     = rolling std of week-over-week score changes (lookback window)
    target_{issue} = next week's RV  ← what we predict
    """
    print(f"Computing rolling volatility (window={lookup_window} weeks)...")
    df = panel.copy().sort_values(['matched_name', 'year_week'])

    for issue in ISSUES:
        delta = df.groupby('matched_name')[issue].diff(1)
        df[f'RV_{issue}'] = (
            delta.groupby(df['matched_name'])
                 .transform(lambda x: x.rolling(window=lookup_window, min_periods=3).std())
                 .fillna(0)
        )

    # Target = next week's RV
    for issue in ISSUES:
        df[f'target_{issue}'] = df.groupby('matched_name')[f'RV_{issue}'].shift(-1)

    # Drop last week per company (no target)
    df = df.dropna(subset=[f'target_{issue}' for issue in ISSUES])
    print(f"After target construction: {len(df):,} rows")
    return df


# ─────────────────────────────────────────────────────────────
# STEP 3: FEATURE ENGINEERING
# ─────────────────────────────────────────────────────────────

def add_calendar_features(df):
    dt   = df['year_week']
    year = dt.dt.year

    df['is_election_year']      = year.isin(ELECTION_YEARS).astype(int)
    df['is_presidential_year']  = year.isin(PRESIDENTIAL_YEARS).astype(int)
    df['weeks_to_nov_election'] = (
        pd.to_datetime(year.astype(str) + '-11-01') - dt
    ).dt.days // 7
    df['weeks_to_nov_election'] = df['weeks_to_nov_election'].clip(0, 52)

    df['is_primary_window'] = 0
    df['is_lame_duck']      = 0
    for yr, (start, end) in PRIMARY_WINDOWS.items():
        mask = (dt >= start) & (dt <= end)
        df.loc[mask, 'is_primary_window'] = 1
    for yr, (start, end) in LAME_DUCK_WINDOWS.items():
        mask = (dt >= start) & (dt <= end)
        df.loc[mask, 'is_lame_duck'] = 1

    df['week_of_year'] = dt.dt.isocalendar().week.astype(int)
    df['month']        = dt.dt.month
    df['quarter']      = dt.dt.quarter
    return df


def add_volatility_features(df):
    grp = df.groupby('matched_name')

    for col in RV_COLS:
        for lag in [1, 2, 4]:
            df[f'{col}_lag{lag}'] = grp[col].shift(lag)

    for col in RV_COLS:
        df[f'{col}_delta1'] = grp[col].diff(1)
        df[f'{col}_delta4'] = grp[col].diff(4)

    for col in RV_COLS:
        company_mean = grp[col].transform('mean')
        company_std  = grp[col].transform('std').replace(0, np.nan)
        df[f'{col}_zscore'] = (df[col] - company_mean) / company_std

    df['RV_total']     = df[RV_COLS].sum(axis=1)
    df['RV_max_issue'] = df[RV_COLS].max(axis=1)
    df['RV_breadth']   = (df[RV_COLS] > 0).sum(axis=1)
    df['RV_abortion_x_gun'] = df['RV_avg_abortion'] * df['RV_avg_gun']
    df['RV_env_x_union']    = df['RV_avg_environment'] * df['RV_avg_union']

    for issue in ISSUES:
        df[f'{issue}_level']      = df[issue]
        df[f'{issue}_level_lag4'] = grp[issue].shift(4)

    df['n_active_issues'] = (df[ISSUES] > 0).sum(axis=1)

    if 'total_donations' in df.columns:
        df['log_donations']    = np.log1p(df['total_donations'])
        df['donations_lag1']   = grp['total_donations'].shift(1)
        df['donations_delta1'] = grp['total_donations'].diff(1)

    return df


def add_company_features(df):
    le = LabelEncoder()
    df['company_id'] = le.fit_transform(df['matched_name'].astype(str))

    grp = df.groupby('matched_name')
    for issue in ISSUES:
        df[f'{issue}_company_activity_rate'] = grp[issue].transform(
            lambda x: (x > 0).mean()
        )

    if 'sic_code' in df.columns:
        df['sic_code'] = pd.to_numeric(df['sic_code'], errors='coerce').fillna(-1).astype(int)

    return df, le


def build_xgb_features(df_grid):
    print("Building XGBoost feature matrix...")
    df = df_grid.copy()

    df = add_calendar_features(df)
    df = add_volatility_features(df)
    df, label_encoder = add_company_features(df)

    pre_drop = len(df)
    df = df.dropna().reset_index(drop=True)
    print(f"Rows after dropna: {len(df):,} (dropped {pre_drop - len(df):,})")
    print(f"Total features: {len(df.columns)}")
    return df, label_encoder


# ─────────────────────────────────────────────────────────────
# STEP 4: FEATURE COLUMN DEFINITIONS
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
# STEP 5: TRAIN + EVALUATE
# ─────────────────────────────────────────────────────────────

XGB_PARAMS = {
    'objective':        'reg:squarederror',
    'n_estimators':     500,
    'learning_rate':    0.05,
    'max_depth':        6,
    'subsample':        0.8,
    'colsample_bytree': 0.8,
    'min_child_weight': 10,
    'reg_alpha':        0.1,
    'reg_lambda':       1.0,
    'random_state':     42,
    'n_jobs':           -1,
}

def evaluate_xgboost_models(df, baseline_metrics=None):
    df = df.copy()
    df['year'] = df['year_week'].dt.year

    # Exclude 2019 abortion data — candidate scores not properly inputted that year
    EXCLUSIONS = {
        'avg_abortion': {2015, 2019},
        'avg_gun':      {2019, 2021}
    }

    unique_years = sorted(df['year'].unique())

    overall_metrics          = {issue: [] for issue in ISSUES}
    feature_importance_store = {issue: {} for issue in ISSUES}

    print(f"\nXGBoost Validation | Test years: {unique_years[2:]}")

    for i in range(2, len(unique_years)):
        test_year  = unique_years[i]
        train_data = df[df['year'] < test_year]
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

            model = xgb.XGBRegressor(**XGB_PARAMS)
            model.fit(X_train, y_train, eval_set=[(X_test, y_test)], verbose=False)

            y_pred = model.predict(X_test)
            rmse   = np.sqrt(mean_squared_error(y_test, y_pred))
            overall_metrics[issue].append(rmse)

            if i == len(unique_years) - 1:
                feature_importance_store[issue] = dict(
                    zip(feature_cols, model.feature_importances_)
                )

            clean = issue.replace('avg_', '').capitalize()
            print(f"  {clean:<12} RMSE: {rmse:.4f}")

    print("\n============= FINAL SUMMARY =============")
    for issue in ISSUES:
        clean    = issue.replace('avg_', '').capitalize()
        avg_rmse = np.mean(overall_metrics[issue]) if overall_metrics[issue] else float('nan')
        line     = f"  {clean:<12} avg RMSE: {avg_rmse:.4f}"
        if baseline_metrics and issue in baseline_metrics:
            lift = (baseline_metrics[issue] - avg_rmse) / baseline_metrics[issue] * 100
            line += f"  |  Baseline: {baseline_metrics[issue]:.4f}  |  Lift: {lift:+.1f}%"
        print(line)

    print("\n============= TOP 10 FEATURES (Final Fold) =============")
    for issue in ISSUES:
        clean = issue.replace('avg_', '').capitalize()
        if not feature_importance_store[issue]:
            continue
        top10 = sorted(
            feature_importance_store[issue].items(), key=lambda x: x[1], reverse=True
        )[:10]
        print(f"\n  {clean}:")
        for feat, score in top10:
            print(f"    {feat:<45} {score:.4f}")

    return overall_metrics, feature_importance_store


# ─────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    # 1. Pull & aggregate from Postgres
    raw_panel = fetch_weighted_issue_scores()

    # 2. Rolling volatility + targets
    processed = build_issue_volatility_targets(raw_panel, lookup_window=8)

    # 3. Naive baseline (current RV predicts next RV)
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

    # 4. Build features
    xgb_ready, label_encoder = build_xgb_features(processed)

    # 5. Train & evaluate
    overall_metrics, importances = evaluate_xgboost_models(
        xgb_ready, baseline_metrics=baseline_avg
    )