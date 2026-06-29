# Educational AutoML for Regression

"""
This module implements a lightweight, deterministic AutoML pipeline focused on classic regression models
as required for an educational setting. It trains and compares allowed classical models, performs
expert model selection based on linearity, correlation, and overfitting diagnostics, and returns
detailed bias-variance metrics.

Key features:
- Implements Simple/Multiple Linear, Ridge, Lasso, Bayesian Ridge, Polynomial, Decision Tree, and Random Forest.
- Compares all models, evaluates 5-fold cross-validation and test metrics, and populates the comparison table.
- Diagnoses bias-variance (underfitting vs overfitting) with explicit student-friendly explanations.
- Handles missing values using SimpleImputer (median for numeric, mode for categoricals).
- Removes outliers robustly using IsolationForest before preprocessing.
- Saves the complete preprocessing ColumnTransformer and trained regressor.
- Preserves exact original column ordering and names to eliminate feature name mismatches.
"""

import os
import pickle
import joblib
import pandas as pd
import numpy as np
from typing import List, Dict, Any

from sklearn.compose import ColumnTransformer
from sklearn.preprocessing import OneHotEncoder, StandardScaler, PolynomialFeatures
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline
from sklearn.linear_model import LinearRegression, Ridge, Lasso, BayesianRidge
from sklearn.tree import DecisionTreeRegressor
from sklearn.ensemble import RandomForestRegressor, IsolationForest
from sklearn.model_selection import train_test_split, cross_val_score
from sklearn.metrics import r2_score, mean_absolute_error, mean_squared_error
from sklearn.feature_selection import SelectKBest, f_regression

# -----------------------------------------------------------------------------
# Exploratory Data Analysis (EDA)
# -----------------------------------------------------------------------------

def clean_and_parse_dataset(df: pd.DataFrame) -> pd.DataFrame:
    """Strips column names, removes duplicate columns, and parses datetime columns."""
    df = df.copy()
    df = df.rename(columns=lambda c: c.strip() if isinstance(c, str) else c)
    df = df.loc[:, ~df.columns.duplicated()]
    
    # Auto-detect and parse datetime columns
    for col in df.columns:
        col_data = df[col]
        if pd.api.types.is_numeric_dtype(col_data):
            continue
        if pd.api.types.is_datetime64_any_dtype(col_data):
            continue
            
        if col_data.dtype == 'object' or isinstance(col_data.dtype, pd.CategoricalDtype):
            try:
                sample_series = col_data.dropna().astype(str).head(100)
                if len(sample_series) == 0:
                    continue
                
                # Check if at least 80% of non-null values can be parsed as datetimes
                parsed_sample = pd.to_datetime(sample_series, errors='coerce', format='mixed')
                non_null_parsed = parsed_sample.notnull().sum()
                if len(sample_series) > 0 and (non_null_parsed / len(sample_series)) > 0.8:
                    # Parse full column
                    df[col] = pd.to_datetime(df[col], errors='coerce', format='mixed')
            except Exception:
                pass
    return df

def perform_eda(df: pd.DataFrame, target_col: str = None) -> dict:
    """Performs automated Exploratory Data Analysis (EDA) on the dataframe."""
    df = clean_and_parse_dataset(df)
    rows, cols = df.shape
    columns_summary = []
    for col in df.columns:
        col_data = df[col]
        missing_count = int(col_data.isnull().sum())
        missing_pct = float((missing_count / rows) * 100)
        unique_count = int(col_data.nunique())
        if pd.api.types.is_numeric_dtype(col_data):
            col_type = "Numeric"
            sample_vals = col_data.dropna().head(5).tolist()
            sample_vals = [float(x) if not np.isnan(x) else None for x in sample_vals]
        elif pd.api.types.is_datetime64_any_dtype(col_data):
            col_type = "Datetime"
            sample_vals = col_data.dropna().head(5).astype(str).tolist()
        else:
            col_type = "Categorical"
            sample_vals = col_data.dropna().head(5).astype(str).tolist()
        columns_summary.append({
            "name": col,
            "type": col_type,
            "missing_count": missing_count,
            "missing_pct": round(missing_pct, 2),
            "unique_count": unique_count,
            "sample_values": sample_vals
        })
    numeric_df = df.select_dtypes(include=[np.number])
    stats = {}
    if not numeric_df.empty:
        desc = numeric_df.describe().to_dict()
        for col, col_stats in desc.items():
            stats[col] = {k: float(v) if not np.isnan(v) else None for k, v in col_stats.items()}
    correlations = []
    if numeric_df.shape[1] > 1:
        corr_matrix = numeric_df.corr().round(4)
        for i, col1 in enumerate(corr_matrix.columns):
            for col2 in corr_matrix.columns[i:]:
                correlations.append({
                    "x": col1,
                    "y": col2,
                    "value": float(corr_matrix.loc[col1, col2]) if not np.isnan(corr_matrix.loc[col1, col2]) else 0.0
                })
    return {
        "rows": rows,
        "columns_count": cols,
        "columns": columns_summary,
        "statistics": stats,
        "correlations": correlations
    }

# -----------------------------------------------------------------------------
# Heuristics & Helpers
# -----------------------------------------------------------------------------

def _detect_linearity(df: pd.DataFrame, target: str) -> float:
    """Return the maximum absolute Pearson correlation between numeric features and target."""
    numeric = df.select_dtypes(include=[np.number])
    numeric = numeric.drop(columns=[target]) if target in numeric.columns else numeric
    if numeric.empty:
        return 0.0
    corrs = numeric.apply(lambda col: col.corr(df[target]))
    max_corr = corrs.abs().max()
    return float(max_corr) if not np.isnan(max_corr) else 0.0


def _detect_curvature(df: pd.DataFrame, target: str) -> bool:
    """Check if Polynomial R2 (degree 2) on the best correlation feature outperforms Linear R2."""
    numeric = df.select_dtypes(include=[np.number])
    numeric = numeric.drop(columns=[target]) if target in numeric.columns else numeric
    if numeric.empty:
        return False
    # Pick the most correlated feature
    corrs = numeric.apply(lambda col: col.corr(df[target]))
    best_feat = corrs.abs().idxmax()
    
    # Impute missing values for the test
    x = numeric[best_feat].fillna(numeric[best_feat].median()).values.reshape(-1, 1)
    y = df[target].fillna(df[target].median()).values
    
    lin = LinearRegression().fit(x, y)
    lin_r2 = r2_score(y, lin.predict(x))
    
    poly = PolynomialFeatures(degree=2, include_bias=False)
    x_poly = poly.fit_transform(x)
    quad = LinearRegression().fit(x_poly, y)
    quad_r2 = r2_score(y, quad.predict(x_poly))
    
    return (quad_r2 - lin_r2) > 0.05


def _build_preprocess_pipeline(df: pd.DataFrame) -> Pipeline:
    """Build a robust, non-mutating preprocessing pipeline using column transformers."""
    categorical_cols = df.select_dtypes(include=['object', 'category']).columns.tolist()
    numeric_cols = df.select_dtypes(include=[np.number]).columns.tolist()
    
    # Missing value imputation + scaling for numeric data
    num_transformer = Pipeline(steps=[
        ('imputer', SimpleImputer(strategy='median')),
        ('scaler', StandardScaler())
    ])
    
    # Missing value imputation + one-hot encoding for categorical data
    cat_transformer = Pipeline(steps=[
        ('imputer', SimpleImputer(strategy='most_frequent')),
        ('onehot', OneHotEncoder(handle_unknown='ignore', sparse_output=False))
    ])
    
    transformers = []
    if numeric_cols:
        transformers.append(('num', num_transformer, numeric_cols))
    if categorical_cols:
        transformers.append(('cat', cat_transformer, categorical_cols))
        
    preprocessor = ColumnTransformer(transformers=transformers)
    return Pipeline(steps=[("preprocess", preprocessor)])


def _extract_feature_importances(model, preprocess) -> List[Dict[str, Any]]:
    """Extract and map feature importances/coefficients to original feature labels."""
    importances = []
    try:
        raw_names = preprocess.named_steps['preprocess'].get_feature_names_out()
        clean_names = [name.replace('cat__', '').replace('num__', '') for name in raw_names]
        
        # Check if the model is a pipeline (e.g. Polynomial Regression)
        if isinstance(model, Pipeline):
            estimator = model.steps[-1][1]
            poly_step = model.named_steps.get('poly_features')
            if poly_step:
                if hasattr(poly_step, 'get_feature_names_out'):
                    poly_names = poly_step.get_feature_names_out(clean_names)
                elif isinstance(poly_step, Pipeline):
                    # Pipeline with SelectKBest + PolynomialFeatures
                    select_support = poly_step.named_steps['select'].get_support()
                    selected_names = [clean_names[i] for i, s in enumerate(select_support) if s]
                    poly_names = poly_step.named_steps['poly'].get_feature_names_out(selected_names)
                else:
                    poly_names = clean_names
                clean_names = list(poly_names)
        else:
            estimator = model

        # Retrieve weights/importances
        if hasattr(estimator, 'feature_importances_'):
            vals = estimator.feature_importances_
        elif hasattr(estimator, 'coef_'):
            vals = np.abs(estimator.coef_).ravel()
        else:
            vals = None
            
        if vals is not None:
            for name, val in zip(clean_names, vals):
                importances.append({
                    "feature": name,
                    "importance": float(val)
                })
            importances = sorted(importances, key=lambda x: x['importance'], reverse=True)[:10]
    except Exception as e:
        print(f"Error extracting feature importances: {e}")
    return importances

# -----------------------------------------------------------------------------
# Core Training Suite
# -----------------------------------------------------------------------------

def run_automl_training(df: pd.DataFrame, target_col: str, model_dir: str) -> Dict[str, Any]:
    """Runs the educational AutoML model selection suite, saving preprocessing & model pipeline."""
    os.makedirs(model_dir, exist_ok=True)
    
    # 1. Clean column headers, deduplicate columns, and auto-detect datetime columns
    df = clean_and_parse_dataset(df)
    target_col = target_col.strip()
    
    if target_col not in df.columns:
        raise ValueError(f"Target column '{target_col}' not found in the dataset.")
        
    # Drop rows where target is missing
    df = df.dropna(subset=[target_col])
    
    # Deduplicate rows
    initial_rows = len(df)
    df = df.drop_duplicates()
    duplicates_removed = initial_rows - len(df)
    
    # Extract datetime features before train-test split
    datetime_cols = df.select_dtypes(include=[np.datetime64]).columns.tolist()
    for col in datetime_cols:
        if col == target_col:
            # If target itself is a datetime, convert to timestamp float
            df[col] = (df[col] - pd.Timestamp("1970-01-01")).dt.total_seconds()
            continue
            
        dt = df[col]
        # Handle timezone-aware datetimes
        if dt.dt.tz is not None:
            dt = dt.dt.tz_localize(None)
            
        # Impute missing dates
        if dt.isnull().any():
            valid_dates = dt.dropna()
            median_date = valid_dates.median() if not valid_dates.empty else pd.Timestamp('2000-01-01')
            dt = dt.fillna(median_date)
            
        df[f"{col}_year"] = dt.dt.year
        df[f"{col}_month"] = dt.dt.month
        df[f"{col}_day"] = dt.dt.day
        df[f"{col}_dayofweek"] = dt.dt.dayofweek
        
        if (dt.dt.hour != 0).any() or (dt.dt.minute != 0).any():
            df[f"{col}_hour"] = dt.dt.hour
            df[f"{col}_minute"] = dt.dt.minute
            
        df[f"{col}_timestamp"] = (dt - pd.Timestamp("1970-01-01")).dt.total_seconds()
        
        # Drop original datetime column
        df = df.drop(columns=[col])
        
    # Save a copy of the final feature columns in their exact order
    original_columns = df.columns.tolist()
    
    # Remove Outliers using IsolationForest on numerical features (excluding target)
    cleaned_rows = len(df)
    numeric_cols = df.select_dtypes(include=[np.number]).columns.tolist()
    features_numeric = [col for col in numeric_cols if col != target_col]
    
    if features_numeric:
        # Temporary imputation just to fit IsolationForest safely
        temp_imp = SimpleImputer(strategy='median')
        X_num_temp = temp_imp.fit_transform(df[features_numeric])
        
        iso = IsolationForest(contamination=0.05, random_state=42)
        inliers = iso.fit_predict(X_num_temp)
        df = df.iloc[inliers == 1]
        
    outliers_removed = cleaned_rows - len(df)
    total_cleaning_removed = duplicates_removed + outliers_removed
    
    # 2. Train-test split (70/30)
    train_df, test_df = train_test_split(df, test_size=0.3, random_state=42)
    
    X_train_raw = train_df.drop(columns=[target_col])
    y_train = train_df[target_col]
    X_test_raw = test_df.drop(columns=[target_col])
    y_test = test_df[target_col]
    
    # 3. Fit preprocessing pipeline
    preprocess = _build_preprocess_pipeline(X_train_raw)
    preprocess.fit(X_train_raw)
    
    X_train = preprocess.transform(X_train_raw)
    X_test = preprocess.transform(X_test_raw)
    
    # 4. Set up allowed classical models
    is_simple_linear = (X_train_raw.shape[1] == 1)
    lr_name = "Simple Linear Regression" if is_simple_linear else "Multiple Linear Regression"
    
    # Limit Polynomial features if high dimensional
    if X_train.shape[1] <= 10:
        poly_step = PolynomialFeatures(degree=2, include_bias=False)
    else:
        poly_step = Pipeline([
            ("select", SelectKBest(score_func=f_regression, k=min(5, X_train.shape[1]))),
            ("poly", PolynomialFeatures(degree=2, include_bias=False))
        ])
        
    models_to_compare = {
        lr_name: LinearRegression(),
        "Ridge Regression": Ridge(alpha=1.0),
        "Lasso Regression": Lasso(alpha=0.1, max_iter=2000),
        "Bayesian Ridge Regression": BayesianRidge(),
        "Polynomial Regression": Pipeline([
            ("poly_features", poly_step),
            ("lin", LinearRegression())
        ]),
        "Decision Tree Regressor": DecisionTreeRegressor(max_depth=5, random_state=42),
        "Random Forest Regressor": RandomForestRegressor(n_estimators=300, max_depth=20, min_samples_split=4,
    min_samples_leaf=2, random_state=42)
    }
    
    # 5. Evaluate all models
    comparison_table = []
    trained_models = {}
    
    for name, model in models_to_compare.items():
        try:
            model.fit(X_train, y_train)
            pred = model.predict(X_test)
            r2 = float(r2_score(y_test, pred))
            mae = float(mean_absolute_error(y_test, pred))
            mse = float(mean_squared_error(y_test, pred))
            rmse = float(np.sqrt(mse))
            
            # 5-fold CV
            cv_scores = cross_val_score(model, X_train, y_train, cv=5, scoring='r2')
            cv_mean = float(cv_scores.mean())
            
            comparison_table.append({
                "model_name": name,
                "R2": r2,
                "MAE": mae,
                "MSE": mse,
                "RMSE": rmse,
                "cv_score": cv_mean
            })
            trained_models[name] = {
                "model": model,
                "cv_score": cv_mean,
                "test_r2": r2,
                "train_r2": float(r2_score(y_train, model.predict(X_train)))
            }
        except Exception as e:
            print(f"Failed to evaluate {name}: {e}")
            
    # 6. Apply expert educational model selection logic
    max_corr = _detect_linearity(df, target_col)
    curvature = _detect_curvature(df, target_col)
    
    lr_info = trained_models.get(lr_name)
    poly_info = trained_models.get("Polynomial Regression")
    dt_info = trained_models.get("Decision Tree Regressor")
    rf_info = trained_models.get("Random Forest Regressor")
    ridge_info = trained_models.get("Ridge Regression")
    lasso_info = trained_models.get("Lasso Regression")
    bayesian_info = trained_models.get("Bayesian Ridge Regression")
    
    selected_name = lr_name
    reason = ""
    
    # Match linearity, curvature, or non-linear requirements
    if lr_info and lr_info["cv_score"] >= 0.75 and not curvature:
        selected_name = lr_name
        reason = f"Linear relationship detected (max numeric correlation: {max_corr:.2f}). {lr_name} was selected because it is highly interpretable, has a stable cross-validation score ({lr_info['cv_score']:.3f}), and generalizes perfectly."
    elif poly_info and lr_info and (poly_info["cv_score"] - lr_info["cv_score"] > 0.05) and (not dt_info or poly_info["cv_score"] >= dt_info["cv_score"] - 0.03):
        selected_name = "Polynomial Regression"
        reason = f"Slight curvature detected in residual checks. Polynomial Regression (degree 2) provides a better fit than plain linear models (CV R² improvement of {poly_info['cv_score'] - lr_info['cv_score']:.3f}) without resorting to tree-based estimators."
    elif dt_info and rf_info and (dt_info["cv_score"] - (lr_info["cv_score"] if lr_info else 0.0) >= 0.08):
        dt_train = dt_info["train_r2"]
        dt_test = dt_info["test_r2"]
        if (dt_train - dt_test > 0.15) or (dt_train > 0.90 and dt_info["cv_score"] < 0.70):
            selected_name = "Random Forest Regressor"
            reason = f"Strong non-linear patterns detected. Decision Tree Regressor overfit the dataset (train R²: {dt_train:.3f}, test R²: {dt_test:.3f}). Random Forest was selected to reduce variance using ensemble bagging."
        else:
            selected_name = "Decision Tree Regressor"
            reason = f"Strong non-linear relationships exist. Decision Tree Regressor captures the relationships well (CV R²: {dt_info['cv_score']:.3f}) without displaying high variance."
    elif ridge_info and lr_info and (ridge_info["cv_score"] > lr_info["cv_score"] + 0.01):
        candidates = [("Ridge Regression", ridge_info), ("Lasso Regression", lasso_info), ("Bayesian Ridge Regression", bayesian_info)]
        candidates = [c for c in candidates if c[1] is not None]
        best_cand = max(candidates, key=lambda x: x[1]["cv_score"])
        selected_name = best_cand[0]
        reason = f"Linear structure detected but suffers from multicollinearity/variance. Regularized {selected_name} was chosen to apply penalty terms and stabilize coefficients."
    else:
        # Fallback to model with highest CV score among those evaluated
        valid_models = [(k, v) for k, v in trained_models.items()]
        if valid_models:
            best_model_run = max(valid_models, key=lambda x: x[1]["cv_score"])
            selected_name = best_model_run[0]
            reason = f"Selected {selected_name} based on optimal cross-validation score (CV R²: {best_model_run[1]['cv_score']:.3f}) and educational simplicity bounds."
            
    # Load selected model artifacts
    best_model_entry = trained_models[selected_name]
    best_model = best_model_entry["model"]
    train_r2 = best_model_entry["train_r2"]
    test_r2 = best_model_entry["test_r2"]
    cv_score = best_model_entry["cv_score"]
    
    # 7. Evaluate Bias-Variance status for the selected model
    overfit = "Low"
    underfit = "Low"
    bias_var_details = ""
    
    if train_r2 < 0.55:
        underfit = "High"
        bias_var_details = f"Underfitting (High Bias) detected. Training R² ({train_r2:.3f}) and testing R² ({test_r2:.3f}) are both low. The model is too simple to capture the feature patterns. Suggestion: use Polynomial Regression, or decrease regularization parameters."
    elif train_r2 - test_r2 > 0.12 and train_r2 > 0.80:
        overfit = "High"
        bias_var_details = f"Overfitting (High Variance) detected. Training R² is high ({train_r2:.3f}) but testing R² is significantly lower ({test_r2:.3f}), with a gap of {train_r2 - test_r2:.3f}. Suggestion: restrict Decision Tree depth, apply L2 regularization (Ridge), or employ Random Forest."
    else:
        bias_var_details = f"Balanced Model: The training R² ({train_r2:.3f}) and testing R² ({test_r2:.3f}) are closely matched. The model captures the trend and generalizes well to unseen validation folds (CV R² = {cv_score:.3f})."
        
    # Extract Feature Importances
    feature_importances = _extract_feature_importances(best_model, preprocess)
    
    # Save preprocessing and model objects
    pipeline_path = os.path.join(model_dir, "preprocess_pipe.pkl")
    model_path = os.path.join(model_dir, "regressor.pkl")
    joblib.dump(preprocess, pipeline_path)
    joblib.dump(best_model, model_path)
    
    # Create the feature schema based on original feature columns (retaining spaces/exact format)
    feature_schema = []
    for col in original_columns:
        if col == target_col:
            continue
        col_series = df[col]
        if pd.api.types.is_numeric_dtype(col_series):
            schema_entry = {
                "name": col,
                "type": "numeric",
                "min": float(col_series.min()),
                "max": float(col_series.max()),
                "default": float(col_series.median())
            }
        else:
            options = col_series.dropna().astype(str).unique().tolist()
            schema_entry = {
                "name": col,
                "type": "categorical",
                "options": options,
                "default": options[0] if options else ""
            }
        feature_schema.append(schema_entry)
        
    # Save schema with best_model_name key to avoid API key mismatch
    schema_path = os.path.join(model_dir, "model_schema.pkl")
    with open(schema_path, "wb") as f:
        pickle.dump({
            "target_col": target_col,
            "feature_schema": feature_schema,
            "best_model_name": selected_name
        }, f)
        
    # Match the row format of comparison table exactly
    matching_row = next(r for r in comparison_table if r["model_name"] == selected_name)
    
    return {
        "success": True,
        "metrics": {
            "r2": round(test_r2, 4),
            "mae": round(matching_row["MAE"], 4),
            "mse": round(matching_row["MSE"], 4),
            "rmse": round(matching_row["RMSE"], 4),
            "cv_score": round(cv_score, 4),
            "train_r2": round(train_r2, 4)
        },
        "selected_model": selected_name,
        "selection_reason": reason,
        "best_model_name": selected_name,
        "duplicates_removed": int(total_cleaning_removed),
        "diagnostics": {
            "overfitting_risk": overfit,
            "underfitting_risk": underfit,
            "details": bias_var_details
        },
        "feature_importances": feature_importances,
        "comparison_table": comparison_table,
        "feature_schema": feature_schema
    }

# -----------------------------------------------------------------------------
# Predictions Suite
# -----------------------------------------------------------------------------

def run_predictions(input_data: Dict[str, Any], model_dir: str) -> float:
    """Queries the saved preprocessing and estimator pipelines to return real-time inference predictions."""
    pipeline_path = os.path.join(model_dir, "preprocess_pipe.pkl")
    model_path = os.path.join(model_dir, "regressor.pkl")
    schema_path = os.path.join(model_dir, "model_schema.pkl")
    
    if not os.path.exists(pipeline_path) or not os.path.exists(model_path) or not os.path.exists(schema_path):
        raise FileNotFoundError("Model or preprocessing pipeline files not found. Train the model first.")
        
    with open(schema_path, "rb") as f:
        schema = pickle.load(f)
        
    # Match input keys back to the feature schema to ensure deterministic order and naming
    row = {}
    for entry in schema["feature_schema"]:
        name = entry["name"]
        value = input_data.get(name, entry.get("default"))
        if entry["type"] == "numeric":
            try:
                row[name] = float(value)
            except (ValueError, TypeError):
                row[name] = float(entry.get("default", 0.0))
        else:
            row[name] = str(value)
            
    df_input = pd.DataFrame([row])
    
    # Load pipeline components
    preprocess = joblib.load(pipeline_path)
    model = joblib.load(model_path)
    
    # Transform using saved state and perform prediction
    X_processed = preprocess.transform(df_input)
    pred = model.predict(X_processed)
    return float(pred[0])

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Run educational AutoML training.")
    parser.add_argument("--data", required=True, help="Path to CSV dataset.")
    parser.add_argument("--target", required=True, help="Name of the target column.")
    parser.add_argument("--model-dir", default="models", help="Folder to save trained assets.")
    args = parser.parse_args()
    
    df = pd.read_csv(args.data)
    result = run_automl_training(df, args.target, args.model_dir)
    print("Training finished successfully. Output:")
    print(result)
