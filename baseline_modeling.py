import os
import numpy as np
import pandas as pd
import psycopg2

def get_db_connection():
    """Placeholder connection—updates with your actual credentials or config entry"""
    return psycopg2.connect(
        dbname="dbname", user="postgres", password="password", host="localhost", port = 5432
    )

def fetch_weighted_issue_scores():
    """
    Calculates the volume-weighted average issue score for each company (matched_name), per week.
    Handles the coalesce between candidate scores and PAC scores natively.
    """
    print("Executing database aggregation grouped by matched_name...")
    conn = get_db_connection()
    
    query = """
    SELECT 
        matched_name,
        DATE_TRUNC('week', transaction_dt)::DATE as year_week,
        
        -- Abortion Weighted Average
        SUM(transaction_amt * COALESCE(cand_abortion_score, pac_abortion_score)) / 
        NULLIF(SUM(CASE WHEN COALESCE(cand_abortion_score, pac_abortion_score) IS NOT NULL THEN transaction_amt ELSE 0 END), 0) as avg_abortion,
        
        -- Gun Control Weighted Average
        SUM(transaction_amt * COALESCE(cand_gun_score, pac_gun_score)) / 
        NULLIF(SUM(CASE WHEN COALESCE(cand_gun_score, pac_gun_score) IS NOT NULL THEN transaction_amt ELSE 0 END), 0) as avg_gun,
        
        -- Union Weighted Average
        SUM(transaction_amt * COALESCE(cand_union_score, pac_union_score)) / 
        NULLIF(SUM(CASE WHEN COALESCE(cand_union_score, pac_union_score) IS NOT NULL THEN transaction_amt ELSE 0 END), 0) as avg_union,
        
        -- Environment Weighted Average
        SUM(transaction_amt * COALESCE(cand_environment_score, pac_environment_score)) / 
        NULLIF(SUM(CASE WHEN COALESCE(cand_environment_score, pac_environment_score) IS NOT NULL THEN transaction_amt ELSE 0 END), 0) as avg_environment

    FROM shoppyist.donation_modeling_features
    WHERE matched_name IS NOT NULL AND TRIM(matched_name) != ''
    GROUP BY matched_name, DATE_TRUNC('week', transaction_dt)::DATE
    ORDER BY matched_name, year_week;
    """
    
    cursor = conn.cursor()
    cursor.execute(query)
    columns = [desc[0] for desc in cursor.description]
    data = cursor.fetchall()
    df = pd.DataFrame(data, columns=columns)
    
    cursor.close()
    conn.close()
    

    issues = ['avg_abortion', 'avg_gun', 'avg_union', 'avg_environment']
    for issue in issues:
        df[issue] = df[issue].astype(float)
        
    print(f"Aggregation complete. Panel shape pulled into memory: {df.shape}")
    return df

def build_issue_volatility_targets(df, lookup_window=8):
    print("\n--- RUNNING EMERGENCE DIAGNOSTICS ---")
    issues = ['avg_abortion', 'avg_gun', 'avg_union', 'avg_environment']
    
    print(f"Initial row count from database: {len(df)}")
    for issue in issues:
        print(f"  {issue:<16} -> Non-null rows found: {df[issue].notnull().sum()}")
        
    df['year_week'] = pd.to_datetime(df['year_week'])
    df = df.set_index('year_week')
    
    print("\nEngineering weekly volatility grids...")

    df_grid = (
        df.groupby('matched_name')[issues]
        .apply(lambda x: x.resample('W').mean().fillna(0))
        .reset_index()
    )

    df_grid = df_grid.rename(columns={'level_1': 'year_week'})
    df_grid['year_week'] = pd.to_datetime(df_grid['year_week'])

    for issue in issues:
        vol_col = f'RV_{issue}'
        target_col = f'target_{issue}'
        
        df_grid[vol_col] = df_grid.groupby('matched_name')[issue].transform(
            lambda x: x.rolling(window=lookup_window, min_periods=4).std()
        )
        
        df_grid[target_col] = df_grid.groupby('matched_name')[vol_col].shift(-1)
    
    df_grid = df_grid.dropna().reset_index(drop=True)
    
    print(f"Post-processing grid row count: {len(df_grid)}")
    print(f"Total non-zero volatility records: {(df_grid['RV_avg_environment'] > 0).sum()}\n")
    
    return df_grid

def evaluate_baseline_models(df):
    """
    Performs the chronological forward-chaining loop to evaluate the Simple Rolling SD 
    baseline model on all four issues independently.
    """
    df['year'] = df['year_week'].dt.year
    unique_years = sorted(df['year'].unique())
    
    if len(unique_years) < 3:
        print("Error: Dataset spans fewer than 3 years. Add more cycles for time-series testing.")
        return
        
    print(f"\nBeginning Time-Series Validation Across Years: {unique_years[2:]}")
    
    issues = ['avg_abortion', 'avg_gun', 'avg_union', 'avg_environment']
    overall_metrics = {issue: [] for issue in issues}
    
    for i in range(2, len(unique_years)):
        test_year = unique_years[i]
        test_data = df[df['year'] == test_year]
        
        print(f"\n--- Validation Fold (Test Year: {test_year}) ---")
        
        for issue in issues:
            vol_col = f'RV_{issue}'
            target_col = f'target_{issue}'
            
            y_pred_baseline = test_data[vol_col].values
            y_true = test_data[target_col].values
            
            rmse_base = np.sqrt(np.mean((y_true - y_pred_baseline)**2))
            overall_metrics[issue].append(rmse_base)
            
            clean_name = issue.replace('avg_', '').capitalize()
            print(f"  {clean_name:<12} Baseline RMSE: {rmse_base:.4f}")

    print("\n================ FINAL PERFORMANCE SUMMARY ================")
    for issue in issues:
        clean_name = issue.replace('avg_', '').capitalize()
        avg_rmse = np.mean(overall_metrics[issue])
        print(f"Overall {clean_name:<12} Baseline RMSE : {avg_rmse:.4f}")

if __name__ == "__main__":
    raw_panel = fetch_weighted_issue_scores()
    print("--- PIPELINE DIAGNOSTICS ---")
    print(f"Total rows fetched from SQL: {len(raw_panel)}")
    print(f"Rows with non-zero Abortion Scores: {(raw_panel['avg_abortion'] > 0).sum()}")
    print(f"Rows with non-zero Environment Scores: {(raw_panel['avg_environment'] > 0).sum()}")
    print(f"Unique companies in raw data: {raw_panel['matched_name'].nunique()}")

    processed_features = build_issue_volatility_targets(raw_panel, lookup_window=8)
    print(f"Total rows remaining AFTER .dropna() lag filter: {len(processed_features)}")
    
    processed_features = build_issue_volatility_targets(raw_panel, lookup_window=8)
    
    evaluate_baseline_models(processed_features)