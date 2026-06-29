"""
FridgeIQ — Food Router
=======================
Endpoints for food scanning, inventory management, rotten food alerts,
scraper recommendations, recipe generation, and dashboard statistics.
"""

import cv2
import numpy as np
import asyncio
from datetime import datetime
from typing import List
from fastapi import APIRouter, File, UploadFile, HTTPException, BackgroundTasks
from pydantic import BaseModel

from backend.database import get_db
from backend.config import DEFAULT_ITEMS
from backend.services.detection_service import detection_service
from backend.services.scraper_service import scraper_service
from backend.services.recipe_service import recipe_service

router = APIRouter(prefix="/api/food", tags=["Food"])

class RecipeRequest(BaseModel):
    dish_name: str

def sync_inventory_status(db):
    """
    Recalculates status and current_quantity for all default items
    based on the latest scan's fresh_count, and syncs them to the database.
    Manages low/out-of-stock and rotten alerts dynamically.
    """
    latest_scan = db.inventory.find_one(sort=[("scan_time", -1)])
    scan_detail = {}
    rotten_detail = {}
    if latest_scan:
        for item in latest_scan.get("items", []):
            scan_detail[item["name"]] = item.get("fresh_count", 0)
            rotten_detail[item["name"]] = item.get("rotten_count", 0)

    # Union default items from DEFAULT_ITEMS (config) and those currently in the db
    db_items = list(db.default_items.find())
    all_items = {}
    
    # 1. Load config defaults
    for k, v in DEFAULT_ITEMS.items():
        all_items[k] = v
        
    # 2. Merge with db-defined items
    for item in db_items:
        all_items[item["item_name"]] = item.get("default_quantity", 0)

    # Sync all default items
    for item_name, def_qty in all_items.items():
        item_name = item_name.lower().strip()
        
        # If the item wasn't in the latest scan, it is not in the fridge (fresh_count = 0)
        fresh_count = scan_detail.get(item_name, 0)
        rotten_count = rotten_detail.get(item_name, 0)

        if fresh_count == 0:
            status = "OUT_OF_STOCK"
        elif fresh_count < def_qty:
            status = "LOW_STOCK"
        else:
            status = "IN_STOCK"

        db.default_items.update_one(
            {"item_name": item_name},
            {"$set": {
                "item_name": item_name,
                "default_quantity": def_qty,
                "current_quantity": fresh_count,
                "status": status
            }},
            upsert=True
        )

        # 1. Dynamic Stock Alert Management
        if status == "LOW_STOCK":
            # Clean up duplicates case-insensitively for both name and type
            all_low_stock = list(db.alerts.find({"item_name": {"$regex": f"^{item_name}$", "$options": "i"}, "type": {"$regex": "^low_stock$", "$options": "i"}}))
            if len(all_low_stock) > 1:
                keep_id = all_low_stock[0]["_id"]
                db.alerts.delete_many({"item_name": {"$regex": f"^{item_name}$", "$options": "i"}, "type": {"$regex": "^low_stock$", "$options": "i"}, "_id": {"$ne": keep_id}})
            elif not all_low_stock:
                db.alerts.insert_one({
                    "item_name": item_name.lower().strip(),
                    "type": "LOW_STOCK",
                    "message": f"{item_name.capitalize()} stock is below target quantity",
                    "created_at": datetime.now().isoformat()
                })
            # Remove any OUT_OF_STOCK alert
            db.alerts.delete_many({"item_name": {"$regex": f"^{item_name}$", "$options": "i"}, "type": {"$regex": "^out_of_stock$", "$options": "i"}})
        elif status == "OUT_OF_STOCK":
            # Clean up duplicates case-insensitively for both name and type
            all_out_stock = list(db.alerts.find({"item_name": {"$regex": f"^{item_name}$", "$options": "i"}, "type": {"$regex": "^out_of_stock$", "$options": "i"}}))
            if len(all_out_stock) > 1:
                keep_id = all_out_stock[0]["_id"]
                db.alerts.delete_many({"item_name": {"$regex": f"^{item_name}$", "$options": "i"}, "type": {"$regex": "^out_of_stock$", "$options": "i"}, "_id": {"$ne": keep_id}})
            elif not all_out_stock:
                db.alerts.insert_one({
                    "item_name": item_name.lower().strip(),
                    "type": "OUT_OF_STOCK",
                    "message": f"{item_name.capitalize()} is out of stock",
                    "created_at": datetime.now().isoformat()
                })
            # Remove any LOW_STOCK alert
            db.alerts.delete_many({"item_name": {"$regex": f"^{item_name}$", "$options": "i"}, "type": {"$regex": "^low_stock$", "$options": "i"}})
        else:
            # IN_STOCK - clean up both low stock and out of stock alerts
            db.alerts.delete_many({"item_name": {"$regex": f"^{item_name}$", "$options": "i"}, "type": {"$in": ["LOW_STOCK", "low_stock", "OUT_OF_STOCK", "out_of_stock"]}})

        # 2. Dynamic Rotten Alert Management
        if rotten_count > 0:
            all_rotten = list(db.alerts.find({"item_name": {"$regex": f"^{item_name}$", "$options": "i"}, "type": {"$regex": "^rotten$", "$options": "i"}}))
            msg = f"{rotten_count} {item_name.capitalize()} appear{'s' if rotten_count == 1 else 's'} rotten"
            if len(all_rotten) > 1:
                keep_id = all_rotten[0]["_id"]
                db.alerts.delete_many({"item_name": {"$regex": f"^{item_name}$", "$options": "i"}, "type": {"$regex": "^rotten$", "$options": "i"}, "_id": {"$ne": keep_id}})
                db.alerts.update_one({"_id": keep_id}, {"$set": {"item_name": item_name, "type": "ROTTEN", "message": msg, "created_at": datetime.now().isoformat()}})
            elif not all_rotten:
                db.alerts.insert_one({
                    "item_name": item_name,
                    "type": "ROTTEN",
                    "message": msg,
                    "created_at": datetime.now().isoformat()
                })
            elif all_rotten[0].get("message") != msg or all_rotten[0].get("type") != "ROTTEN" or all_rotten[0].get("item_name") != item_name:
                db.alerts.update_one(
                    {"_id": all_rotten[0]["_id"]},
                    {"$set": {"item_name": item_name, "type": "ROTTEN", "message": msg, "created_at": datetime.now().isoformat()}}
                )
        else:
            # Clean up rotten alerts if there are no rotten items
            db.alerts.delete_many({"item_name": {"$regex": f"^{item_name}$", "$options": "i"}, "type": {"$regex": "^rotten$", "$options": "i"}})

@router.post("/scan-food")
async def scan_food(file: UploadFile = File(...)):
    """
    Receives a single image, runs YOLO object detection and MobileNetV3 crop classification,
    compares with default inventory, triggers background scraper for out-of-stock items,
    saves alerts, and returns scan summary along with a base64-annotated image.
    """
    try:
        content = await file.read()
        nparr = np.frombuffer(content, np.uint8)
        img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        if img is None:
            raise ValueError("Could not decode image")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid image file: {str(e)}")

    # Run inference (YOLO + Freshness CNN)
    try:
        scan_results, annotated_b64 = detection_service.run_inference(img)
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Detection pipeline failed: {str(e)}")

    db = get_db()

    # Save scan to inventory collection
    db.inventory.insert_one(dict(scan_results))

    # Inventory Comparison Logic & Automatic Scraper Trigger
    for item in scan_results["items"]:
        name = item["name"]
        fresh_count = item["fresh_count"]
        
        # Fetch matching default item
        default_item = db.default_items.find_one({"item_name": name})
        def_qty = default_item.get("default_quantity", 0) if default_item else DEFAULT_ITEMS.get(name, 0)
        
        # New Status Logic
        if fresh_count == 0:
            status = "OUT_OF_STOCK"
        elif fresh_count < def_qty:
            status = "LOW_STOCK"
        else:
            status = "IN_STOCK"

        # Trigger background scraper task if status is LOW_STOCK or OUT_OF_STOCK
        if status in ["LOW_STOCK", "OUT_OF_STOCK"]:
            print(f"[FoodRouter] Item '{name}' is low/out of stock. Triggering scraper...")
            asyncio.create_task(scraper_service.scrape_item(name))

    # Centralized sync of inventory statuses, quantities, and alerts
    sync_inventory_status(db)

    return {
        "success": True,
        "scan_time": scan_results["scan_time"],
        "items": scan_results["items"],
        "annotated_image": annotated_b64
    }

@router.post("/generate-recipe")
async def generate_recipe(payload: RecipeRequest):
    """
    Generates recipe instructions, list of available ingredients,
    and missing ingredients needed using Gemini API.
    """
    try:
        recipe = await recipe_service.generate_recipe(payload.dish_name)
        return recipe
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/dashboard-stats")
async def get_dashboard_stats():
    """
    Returns counts for Total items, Fresh items, Rotten items,
    and Out of stock items.
    """
    db = get_db()
    sync_inventory_status(db)
    latest_scan = db.inventory.find_one(sort=[("scan_time", -1)])
    
    total_items = 0
    fresh_items = 0
    rotten_items = 0

    if latest_scan:
        for item in latest_scan.get("items", []):
            total_items += item.get("count", 0)
            fresh_items += item.get("fresh_count", 0)
            rotten_items += item.get("rotten_count", 0)
    
    low_stock = db.default_items.count_documents({"status": "LOW_STOCK"})
    out_of_stock = db.default_items.count_documents({"status": "OUT_OF_STOCK"})

    return {
        "total_items": total_items,
        "fresh_items": fresh_items,
        "rotten_items": rotten_items,
        "low_stock_items": low_stock,
        "out_of_stock_items": out_of_stock
    }

@router.get("/inventory")
async def get_inventory():
    """
    Returns the comprehensive list of default_items enriched with
    current scan numbers.
    """
    db = get_db()
    sync_inventory_status(db)
    items = list(db.default_items.find({}, {"_id": 0}))

    # Get latest scan details for fresh/rotten counts
    latest_scan = db.inventory.find_one(sort=[("scan_time", -1)])
    scan_detail = {}
    if latest_scan:
        for item in latest_scan.get("items", []):
            scan_detail[item["name"]] = {
                "fresh_count": item.get("fresh_count", 0),
                "rotten_count": item.get("rotten_count", 0)
            }

    # Enrich each default item
    for item in items:
        name = item["item_name"]
        detail = scan_detail.get(name, {"fresh_count": 0, "rotten_count": 0})
        item["fresh_count"] = detail["fresh_count"]
        item["rotten_count"] = detail["rotten_count"]

    return items

@router.get("/alerts")
async def get_alerts():
    """Returns list of rotten food alerts, sorted by latest."""
    db = get_db()
    alerts = list(db.alerts.find({}, {"_id": 0}).sort("created_at", -1))
    return alerts

@router.get("/recommendations")
async def get_recommendations():
    """Returns shopping recommendations from the database scraper cache."""
    db = get_db()
    sync_inventory_status(db)
    
    # Find all items that are LOW_STOCK or OUT_OF_STOCK
    low_or_out_items = list(db.default_items.find({"status": {"$in": ["LOW_STOCK", "OUT_OF_STOCK"]}}))
    active_names = [item["item_name"] for item in low_or_out_items]
    
    # For any low/out of stock item, if there is no cache in db.scrape_results, trigger scraping!
    for name in active_names:
        cache = db.scrape_results.find_one({"item_name": name})
        if not cache:
            print(f"[Recommendations] No cache found for low/out-of-stock item '{name}'. Running live scrape...")
            await scraper_service.scrape_item(name)
            
    # Now return all recommendations that match low or out of stock items
    recommendations = list(db.scrape_results.find({"item_name": {"$in": active_names}}, {"_id": 0}))
    return recommendations

@router.get("/recommendations/{item_name}")
async def get_item_recommendations(item_name: str):
    """
    Returns shopping recommendations for a specific item.
    Triggers live scraper if cache is empty.
    """
    db = get_db()
    item_lower = item_name.lower().strip()
    res = db.scrape_results.find_one({"item_name": item_lower}, {"_id": 0})
    if not res:
        # Trigger scraper synchronously to return results immediately
        res = await scraper_service.scrape_item(item_lower)
        if "_id" in res:
            res.pop("_id")
    return res

class DefaultItemPayload(BaseModel):
    item_name: str
    default_quantity: int

@router.post("/default-item")
async def add_or_update_default_item(payload: DefaultItemPayload):
    db = get_db()
    name = payload.item_name.lower().strip()
    qty = payload.default_quantity
    
    if not name:
        raise HTTPException(status_code=400, detail="Item name cannot be empty")
    if qty < 0:
        raise HTTPException(status_code=400, detail="Default quantity cannot be negative")

    # Upsert in default_items
    db.default_items.update_one(
        {"item_name": name},
        {"$set": {
            "item_name": name,
            "default_quantity": qty
        }},
        upsert=True
    )
    
    # Sync statuses and alerts after modification
    sync_inventory_status(db)
    
    return {"success": True, "message": f"Successfully updated '{name}' with target quantity {qty}"}

@router.delete("/default-item/{item_name}")
async def delete_default_item(item_name: str):
    db = get_db()
    name = item_name.lower().strip()
    
    # Delete from default_items
    res = db.default_items.delete_one({"item_name": name})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail=f"Item '{name}' not found in default inventory")
        
    # Also delete associated alerts and scrape results
    db.alerts.delete_many({"item_name": {"$regex": f"^{name}$", "$options": "i"}})
    db.scrape_results.delete_many({"item_name": name})
    
    # Sync after deletion
    sync_inventory_status(db)
    
    return {"success": True, "message": f"Successfully deleted '{name}' from default inventory"}
