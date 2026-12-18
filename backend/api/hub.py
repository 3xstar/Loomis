"""REST endpoints for personal Model Hub conversations."""

import asyncio
from datetime import datetime, timezone
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, field_serializer

from backend.api.auth import CurrentUser
from backend.core import chat_files
from backend.core.hub_chat import HUB_CHAT_TIMEOUT, HubChatError, HubRequestConflict, hub_chat
from backend.core.media import MAX_MEDIA_BYTES


router = APIRouter(prefix="/api/hub/models", tags=["hub"])
files_router = APIRouter(tags=["hub"])


class AttachmentView(BaseModel):
    attachment_id: UUID
    filename: str
    mime_type: str
    kind: str
    size: int
    text: str | None
    transcript: str | None


class MessageView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    preset_id: int
    role: str
    content: str
    attachments_json: list[AttachmentView]
    token_usage: int | None
    latency_ms: int | None
    created_at: datetime

    @field_serializer("created_at", when_used="json")
    def serialize_created_at(self, value: datetime) -> str:
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()


class MessageCreate(BaseModel):
    request_id: UUID | None = None
    content: str = ""
    attachment_ids: list[UUID] = Field(default_factory=list)


@router.get("/{preset_id}/chat", response_model=list[MessageView])
async def chat_history(preset_id: int, user: CurrentUser):
    try:
        return await hub_chat.history(user.id, preset_id)
    except HubChatError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.post("/{preset_id}/media", response_model=AttachmentView, status_code=201)
async def upload_chat_media(preset_id: int, user: CurrentUser, file: UploadFile):
    try:
        return await hub_chat.upload(user.id, preset_id, file.filename or "upload", await file.read(MAX_MEDIA_BYTES + 1))
    except HubChatError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.post("/{preset_id}/chat", response_model=MessageView)
async def send_chat_message(preset_id: int, data: MessageCreate, user: CurrentUser):
    try:
        return await asyncio.wait_for(
            hub_chat.send(user.id, preset_id, data.content, data.attachment_ids, generate_files=True,
                          request_id=data.request_id),
            timeout=HUB_CHAT_TIMEOUT,
        )
    except HubRequestConflict as exc:
        raise HTTPException(409, str(exc), headers={"X-Loomis-Field": "hub_request"}) from exc
    except TimeoutError as exc:
        raise HTTPException(504, "Истекло время ожидания ответа модели.") from exc
    except HubChatError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.get("/{preset_id}/media/{attachment_id}")
async def read_chat_media(preset_id: int, attachment_id: UUID, user: CurrentUser):
    try:
        metadata, data = await hub_chat.read_media(user.id, preset_id, attachment_id)
    except HubChatError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    preview = metadata["kind"] in {"image", "audio"}
    return Response(
        data, media_type=metadata["mime_type"] if preview else "application/octet-stream",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                 "Content-Disposition": "inline" if preview else "attachment"},
    )


@router.delete("/{preset_id}/chat", status_code=204)
async def reset_chat(preset_id: int, user: CurrentUser):
    try:
        await hub_chat.reset(user.id, preset_id)
    except HubChatError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@files_router.get("/api/chat-files/{file_id}")
async def download_chat_file(file_id: UUID, user: CurrentUser):
    try:
        metadata, data = await asyncio.to_thread(chat_files.read_file, user.id, file_id)
    except (OSError, ValueError, KeyError) as exc:
        raise HTTPException(404, "Файл не найден или срок хранения истёк.") from exc
    return Response(data, media_type=metadata["mime_type"], headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(metadata["filename"], safe=""),
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    })
