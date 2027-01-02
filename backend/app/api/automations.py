from fastapi import APIRouter, HTTPException, Depends, UploadFile, File
from typing import List
import os
import shutil
import uuid

from app.schemas.automation import AutomationCreate, AutomationUpdate, AutomationResponse
from app.repositories.automation_repository import AutomationRepository
from app.core.dependencies import get_current_user

router = APIRouter(prefix="/api/automations", tags=["Automations"])

ALLOWED_IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}
MAX_UPLOAD_BYTES = 10 * 1024 * 1024


@router.post("/upload")
async def upload_image(
    file: UploadFile = File(...),
    user_id: str = Depends(get_current_user),
):
    ext = (file.filename or "").rsplit(".", 1)[-1].lower()
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Unsupported image format. Use PNG, JPG, or WEBP.")

    file.file.seek(0, os.SEEK_END)
    size = file.file.tell()
    file.file.seek(0)
    if size > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="Image exceeds 10MB limit.")

    filename = f"{uuid.uuid4()}.{ext}"
    os.makedirs("app/uploads", exist_ok=True)
    path = f"app/uploads/{filename}"
    with open(path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)

    backend_url = os.getenv("BACKEND_URL", "http://localhost:8000").rstrip("/")
    return {"url": f"{backend_url}/uploads/{filename}"}


@router.post("/", response_model=AutomationResponse)
async def create_automation(automation: AutomationCreate, user_id: str = Depends(get_current_user)):
    result = AutomationRepository.create_automation(user_id, automation)
    if not result:
        raise HTTPException(status_code=500, detail="Failed to create automation")
    return result


@router.get("/", response_model=List[AutomationResponse])
async def get_automations(user_id: str = Depends(get_current_user)):
    return AutomationRepository.get_automations_by_user(user_id)


@router.get("/{automation_id}", response_model=AutomationResponse)
async def get_automation(automation_id: str, user_id: str = Depends(get_current_user)):
    result = AutomationRepository.get_automation_by_id(automation_id)
    if not result or result.get("user_id") != user_id:
        raise HTTPException(status_code=404, detail="Automation not found")
    return result


@router.put("/{automation_id}", response_model=AutomationResponse)
async def update_automation(
    automation_id: str,
    automation: AutomationUpdate,
    user_id: str = Depends(get_current_user),
):
    existing = AutomationRepository.get_automation_by_id(automation_id)
    if not existing or existing.get("user_id") != user_id:
        raise HTTPException(status_code=404, detail="Automation not found")

    result = AutomationRepository.update_automation(automation_id, automation)
    if not result:
        raise HTTPException(status_code=404, detail="Automation not found or failed to update")
    return result


@router.delete("/{automation_id}")
async def delete_automation(automation_id: str, user_id: str = Depends(get_current_user)):
    existing = AutomationRepository.get_automation_by_id(automation_id)
    if not existing or existing.get("user_id") != user_id:
        raise HTTPException(status_code=404, detail="Automation not found")

    try:
        success = AutomationRepository.delete_automation(automation_id)
        if not success:
            raise HTTPException(status_code=404, detail="Automation not found")
        return {"status": "success"}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
