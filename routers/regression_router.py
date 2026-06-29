"""
FridgeIQ — AutoML Regression Router
===================================
Endpoints for uploading csv datasets, performing EDA, training multiple
regression models, retrieving feature schemas, and predicting outcomes.
"""

import os
import uuid
import shutil
import pickle
import pandas as pd
from fastapi import APIRouter, UploadFile, File, HTTPException
from pydantic import BaseModel
from typing import Dict, Any

from backend.regression.automl import (
    clean_and_parse_dataset,
    perform_eda,
    run_automl_training,
    run_predictions
)

router = APIRouter(prefix="/api", tags=["Regression"])

# Set up paths relative to backend directory
BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UPLOAD_DIR = os.path.join(BACKEND_DIR, "uploads")
MODEL_DIR = os.path.join(BACKEND_DIR, "models")

os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(MODEL_DIR, exist_ok=True)

class TrainRequest(BaseModel):
    file_id: str
    target_col: str

class PredictionRequest(BaseModel):
    inputs: Dict[str, Any]

@router.post("/upload")
async def upload_file(file: UploadFile = File(...)):
    """
    Uploads a CSV dataset, validates it, and performs automatic column detection and EDA.
    """
    if not file.filename.endswith('.csv'):
        raise HTTPException(status_code=400, detail="Invalid file format. Only CSV files are supported.")
        
    file_id = str(uuid.uuid4())
    file_path = os.path.join(UPLOAD_DIR, f"{file_id}.csv")
    
    try:
        # Save file to uploads folder
        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
            
        # Parse CSV to check validity and perform EDA
        df = pd.read_csv(file_path)
        if df.empty:
            os.remove(file_path)
            raise HTTPException(status_code=400, detail="The uploaded CSV file is empty.")
            
        # Clean columns, remove duplicates, and parse datetime columns
        df = clean_and_parse_dataset(df)
        df.to_csv(file_path, index=False)
        
        eda_results = perform_eda(df)
        
        return {
            "success": True,
            "file_id": file_id,
            "filename": file.filename,
            "eda": eda_results
        }
    except pd.errors.ParserError:
        if os.path.exists(file_path):
            os.remove(file_path)
        raise HTTPException(status_code=400, detail="Invalid CSV format. Please upload a well-formed CSV file.")
    except Exception as e:
        if os.path.exists(file_path):
            os.remove(file_path)
        raise HTTPException(status_code=500, detail=f"An error occurred while parsing the file: {str(e)}")

@router.post("/train")
async def train_model(payload: TrainRequest):
    """
    Starts the PyCaret AutoML regression pipeline on the uploaded dataset.
    """
    file_path = os.path.join(UPLOAD_DIR, f"{payload.file_id}.csv")
    
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="Dataset not found. Please upload the dataset again.")
        
    try:
        df = pd.read_csv(file_path)
        df = clean_and_parse_dataset(df)
        
        target_col = payload.target_col.strip()
        if target_col not in df.columns:
            raise HTTPException(status_code=400, detail=f"Target column '{target_col}' not found in the dataset.")
            
        # Run training
        training_results = run_automl_training(df, target_col, MODEL_DIR)
        
        return training_results
        
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"AutoML training failed: {str(e)}")

@router.get("/model-info")
async def get_model_info():
    """
    Returns features schema and details of the current trained model.
    """
    schema_path = os.path.join(MODEL_DIR, "model_schema.pkl")
    
    if not os.path.exists(schema_path):
        return {
            "trained": False,
            "message": "No model has been trained yet."
        }
        
    try:
        with open(schema_path, "rb") as f:
            schema = pickle.load(f)
            
        return {
            "trained": True,
            "best_model_name": schema["best_model_name"],
            "target_col": schema["target_col"],
            "feature_schema": schema["feature_schema"]
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not load model info: {str(e)}")

@router.post("/predict")
async def predict(payload: PredictionRequest):
    """
    Accepts feature values, feeds them into the pickled regressor model, and returns predictions.
    """
    try:
        predicted_value = run_predictions(payload.inputs, MODEL_DIR)
        return {
            "success": True,
            "prediction": round(predicted_value, 4)
        }
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Prediction failed: {str(e)}")
