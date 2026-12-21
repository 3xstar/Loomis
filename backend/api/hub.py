"""REST endpoints for personal Model Hub conversations."""

import asyncio
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, field_serializer

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import undefer

from backend.api.auth import CurrentUser, Session
from backend.database.models import HubChatDraft, HubChatReceipt, UserModelPreset, utc_now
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
async def chat_history(preset_id: int, user: CurrentUser, response: Response):
    from backend.api.projects import attachment_draft_enabled
    if attachment_draft_enabled():
        response.headers["X-Loomis-Local-Draft"] = "1"
    try:
        return await hub_chat.history(user.id, preset_id)
    except HubChatError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


async def draft_owner(session, user_id, preset_id):
    from backend.api.projects import check_attachment_draft_enabled
    check_attachment_draft_enabled()
    if not await session.scalar(select(UserModelPreset.id).where(
            UserModelPreset.id == preset_id, UserModelPreset.owner_id == user_id)):
        raise HTTPException(404)


@router.get("/{preset_id}/draft")
async def read_draft(preset_id: int, user: CurrentUser, session: Session, response: Response):
    await draft_owner(session, user.id, preset_id)
    response.headers["Cache-Control"] = "no-store"
    row = await session.get(HubChatDraft, (user.id, preset_id))
    if not row:
        return dict(version=0, text="", files=[], request_id=None)
    if row.request_id:
        receipt = await session.get(HubChatReceipt, (user.id, preset_id, row.request_id))
        if receipt and receipt.reply_id is not None:
            return dict(version=row.version, text="", files=[], request_id=None)
    if row.expires_at.replace(tzinfo=timezone.utc) <= utc_now():
        return dict(version=row.version, text="", files=[], request_id=None)
    return dict(version=row.version, text=row.text, files=row.files, request_id=row.request_id)


@router.get("/{preset_id}/draft/{version}/{index}")
async def draft_file(preset_id: int, version: int, index: int, user: CurrentUser, session: Session):
    await draft_owner(session, user.id, preset_id)
    row = await session.scalar(select(HubChatDraft).options(undefer(HubChatDraft.data)).where(
        HubChatDraft.user_id == user.id, HubChatDraft.preset_id == preset_id,
        HubChatDraft.version == version, HubChatDraft.expires_at > utc_now()))
    if not row or not 0 <= index < len(row.files):
        raise HTTPException(404)
    offset = sum(f["size"] for f in row.files[:index])
    return Response(row.data[offset:offset + row.files[index]["size"]], media_type="application/octet-stream",
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                             "Content-Disposition": "attachment"})


class DraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=0, lt=2**53)
    text: str = Field(max_length=32000)
    request_id: UUID | None = None
    ids: list[UUID | None] = Field(max_length=8)
    reuse_files: bool = False


@router.put("/{preset_id}/draft")
async def save_draft(preset_id: int, request: Request, user: CurrentUser, session: Session):
    await draft_owner(session, user.id, preset_id)
    async with request.form(max_files=8, max_fields=1) as form:
        try:
            data = DraftInput.model_validate_json(form.get("draft"))
        except (ValueError, TypeError):
            raise HTTPException(422, "Проверьте черновик.") from None
        files = form.getlist("file")
        if (len(files) != (0 if data.reuse_files else len(data.ids))
                or (data.request_id and None in data.ids)):
            raise HTTPException(422, "Проверьте вложения.")
        values = dict(version=data.version + 1, text=data.text,
                      request_id=str(data.request_id) if data.request_id else None,
                      expires_at=utc_now() + timedelta(days=7))
        if data.reuse_files:
            previous = await session.get(HubChatDraft, (user.id, preset_id))
            if (not previous or len(previous.files) != len(data.ids)
                    or previous.expires_at.replace(tzinfo=timezone.utc) <= utc_now()):
                raise HTTPException(409, "Вложения изменились.")
            metadata = previous.files
        else:
            chunks, metadata = [], []
            for file in files:
                if not getattr(file, "filename", None) or len(file.filename) > 500:
                    raise HTTPException(422, "Проверьте имя файла.")
                chunk = await file.read(MAX_MEDIA_BYTES + 1)
                if not 0 < len(chunk) <= MAX_MEDIA_BYTES:
                    raise HTTPException(422, "Проверьте размер файла.")
                chunks.append(chunk)
                metadata.append(dict(name=file.filename, size=len(chunk)))
            values["data"] = b"".join(chunks)
        values["files"] = [{**f, "id": str(i) if i else None} for f, i in zip(metadata, data.ids)]
    if not data.version:
        session.add(HubChatDraft(user_id=user.id, preset_id=preset_id, **values))
    else:
        result = await session.execute(update(HubChatDraft).where(
            HubChatDraft.user_id == user.id, HubChatDraft.preset_id == preset_id,
            HubChatDraft.version == data.version).values(**values))
        if result.rowcount != 1:
            raise HTTPException(409, "Черновик изменён в другом окне.")
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "Черновик изменён в другом окне.") from None
    return {"version": values["version"]}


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
