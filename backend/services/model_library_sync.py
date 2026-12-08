"""Synchronize the account library while preserving database-local model IDs."""

import hashlib
import json
from datetime import timezone
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select, update

from backend.database.db import async_session_factory
from backend.database.models import AgentConfig, ModelGroup, ModelLibraryRevision, Project, User, UserModelPreset, project_revision


class ModelData(BaseModel):
    name: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    adapter_type: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    agent_role_type: Literal["conversational", "image_gen"]
    config_json: dict
    supports_vision: bool
    supports_audio: bool


class GroupData(BaseModel):
    name: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    members: list[UUID] = Field(max_length=100)


class LibraryEntry(BaseModel):
    sync_id: UUID
    revision: int = Field(gt=0, lt=9_223_372_036_854_775_807)
    kind: Literal["model", "group"] = "model"
    model: ModelData | None = None
    group: GroupData | None = None


class LibraryExchange(BaseModel):
    entries: list[LibraryEntry]


def fingerprint(data):
    if data is None:
        return None
    payload = json.dumps(data.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def model_identity(row):
    created = row.created_at
    return (created.astimezone(timezone.utc) if created.tzinfo else created.replace(tzinfo=timezone.utc)).isoformat()


async def library_state(session, owner_id):
    records = {row.sync_id: row for row in await session.scalars(
        select(ModelLibraryRevision).where(ModelLibraryRevision.owner_id == owner_id)
    )}
    models = {row.id: row for row in await session.scalars(
        select(UserModelPreset).where(UserModelPreset.owner_id == owner_id)
    )}
    groups = {row.id: row for row in await session.scalars(
        select(ModelGroup).where(ModelGroup.owner_id == owner_id).execution_options(populate_existing=True)
    )}
    live = {"model": {}, "group": {}}
    for record in records.values():
        rows = models if record.kind == "model" else groups
        row = rows.get(record.local_id)
        if row is None or (record.kind == "model" and record.identity != model_identity(row)):
            if record.local_id is not None:
                record.local_id = None
                record.digest = None
                record.revision = max(project_revision(), record.revision + 1)
        else:
            live[record.kind][row.id] = record
    await session.flush()

    outgoing = {}

    def collect(kind, row, payload):
        digest = fingerprint(payload)
        record = live[kind].get(row.id)
        if record is None:
            record = ModelLibraryRevision(
                sync_id=str(uuid4()), owner_id=owner_id, kind=kind, local_id=row.id,
                identity=model_identity(row) if kind == "model" else None,
                digest=digest, revision=project_revision(),
            )
            session.add(record)
            records[record.sync_id] = live[kind][row.id] = record
        elif record.digest != digest:
            record.digest = digest
            record.revision = max(project_revision(), record.revision + 1)
        outgoing[record.sync_id] = LibraryEntry(
            sync_id=record.sync_id, revision=record.revision, kind=kind, **{kind: payload},
        )

    for row in models.values():
        collect("model", row, ModelData.model_validate(row, from_attributes=True))
    for row in groups.values():
        collect("group", row, GroupData(
            name=row.name, members=sorted(live["model"][model.id].sync_id for model in row.models if model.id in models),
        ))
    for sync_id, record in records.items():
        if record.local_id is None:
            outgoing[sync_id] = LibraryEntry(sync_id=sync_id, revision=record.revision, kind=record.kind)
    return records, models, groups, outgoing


async def lock_library(session, owner_id):
    # Serialize library exchanges for this account, including SQLite without row-level locks.
    if session.get_bind().dialect.name == "sqlite":
        await session.execute(update(User).where(User.id == owner_id).values(id=User.id))
    else:
        await session.execute(select(User.id).where(User.id == owner_id).with_for_update())


async def exchange_library(session, owner_id, incoming):
    await lock_library(session, owner_id)
    records, models, groups, outgoing = await library_state(session, owner_id)
    for entry in sorted(incoming, key=lambda item: item.kind == "group"):
        key = str(entry.sync_id)
        record = records.get(key)
        if record and (record.kind != entry.kind or record.local_id is None or record.revision >= entry.revision):
            continue
        payload = getattr(entry, entry.kind)
        rows = models if entry.kind == "model" else groups
        row = rows.get(record.local_id) if record else None
        if record is None:
            record = ModelLibraryRevision(sync_id=key, owner_id=owner_id, kind=entry.kind, revision=entry.revision)
            session.add(record)
            records[key] = record
        if payload is None:
            if row is not None:
                if entry.kind == "model":
                    await session.execute(update(AgentConfig).where(
                        AgentConfig.project_id.in_(select(Project.id).where(Project.owner_id == owner_id)),
                        AgentConfig.preset_id == row.id,
                    ).values(preset_id=None, preset_sync_id=None))
                await session.delete(row)
                rows.pop(row.id)
            record.local_id = record.identity = None
        elif entry.kind == "model":
            values = payload.model_dump()
            if row is None:
                row = UserModelPreset(owner_id=owner_id, **values)
                session.add(row)
                await session.flush([row])
                rows[row.id] = row
            else:
                for field, value in values.items():
                    setattr(row, field, value)
            record.local_id = row.id
            record.identity = model_identity(row)
        else:
            members = []
            for model_id in payload.members:
                model_record = records.get(str(model_id))
                if model_record and model_record.kind == "model" and model_record.local_id in models:
                    members.append(models[model_record.local_id])
            if row is None:
                row = ModelGroup(owner_id=owner_id, name=payload.name, models=members)
                session.add(row)
                await session.flush([row])
                rows[row.id] = row
            else:
                row.name = payload.name
                row.models = members
            record.local_id = row.id
            payload = GroupData(name=row.name, members=sorted({
                str(model_id) for model_id in payload.members
                if (member := records.get(str(model_id))) and member.kind == "model" and member.local_id in models
            }))
        record.digest = fingerprint(payload)
        record.revision = entry.revision
    if incoming:
        await session.flush()
        _, _, _, outgoing = await library_state(session, owner_id)
    for entry in incoming:
        record = records.get(str(entry.sync_id))
        if record is None or record.kind != "model":
            continue
        await session.execute(update(AgentConfig).where(
            AgentConfig.project_id.in_(select(Project.id).where(Project.owner_id == owner_id)),
            AgentConfig.preset_sync_id == record.sync_id,
        ).values(preset_id=record.local_id, preset_sync_id=record.sync_id if record.local_id else None))
    await session.commit()
    return LibraryExchange(entries=list(outgoing.values()))


async def sync_desktop_library(owner_id, token):
    from backend.services.desktop_auth import central_request

    async with async_session_factory() as session:
        exchange = await exchange_library(session, owner_id, [])
    response = await central_request("POST", "/desktop/model-library", token=token,
                                     body=exchange.model_dump_json().encode())
    if response.status_code in {401, 403}:
        return
    response.raise_for_status()
    incoming = LibraryExchange.model_validate_json(response.content)
    async with async_session_factory() as session:
        await exchange_library(session, owner_id, incoming.entries)
