"""Exchange versioned project snapshots using the Desktop account session."""

import asyncio
import logging
import os
from datetime import timezone
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, StringConstraints
from sqlalchemy import case, delete, event, inspect, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from backend.core.orchestrator import ACTIVE_STATUSES, USER_RESUME_STATUSES
from backend.database.db import async_session_factory
from backend.database.models import AgentMessage, DesktopAuthSession, Project, ProjectMedia, SpecItem, User, project_revision, utc_now
from backend.settings import FROZEN

logger = logging.getLogger(__name__)
SYNC_INTERVAL = 10


class SpecFragment(BaseModel):
    title: Annotated[str, StringConstraints(max_length=500)]
    content: str
    position: int


class ProjectSnapshot(BaseModel):
    sync_id: UUID
    revision: int = Field(gt=0, lt=9_223_372_036_854_775_807)
    name: Annotated[str, StringConstraints(min_length=1, max_length=255)]
    description: str | None
    status: Annotated[str, StringConstraints(min_length=1, max_length=50)]
    git_repo_url: Annotated[str, StringConstraints(max_length=500, pattern=r"^[^\x00-\x1f\x7f]+$")] | None
    delivery_mode: Literal["desktop", "mobile"]
    commit_mode: Literal["sequential", "single_preset", "exact_count"] | None = None
    target_commit_count: int | None = Field(default=None, strict=True, ge=1, le=50)
    auto_push_mode: Literal["after_each", "manual_finish"] | None = None
    separate_review: bool | None = None
    spec_content: str | None
    plan_content: str | None
    plan_digest: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] | None
    approved_plan_digest: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] | None
    deleted_at: AwareDatetime | None
    fragments: list[SpecFragment]


PROJECT_FIELDS = set(ProjectSnapshot.model_fields) - {"sync_id", "revision", "fragments"}


@event.listens_for(Session, "before_flush")
def version_project_changes(session, _flush_context, _instances):
    changed = {
        row.id: row for row in session.dirty
        if isinstance(row, Project) and any(
            inspect(row).attrs[field].history.has_changes() for field in PROJECT_FIELDS
        )
    }
    fragment_projects = {
        row.project_id for row in session.new.union(session.dirty).union(session.deleted)
        if isinstance(row, SpecItem) and row.project_id is not None
    }
    if changed or fragment_projects or any(isinstance(row, Project) for row in session.new):
        session.info["project_sync_pending"] = True
    now = project_revision()
    for project in changed.values():
        project.revision = max(now, project.revision + 1)
    for project_id in fragment_projects - changed.keys():
        project = session.identity_map.get(session.identity_key(Project, project_id))
        if project is not None:
            project.revision = max(now, project.revision + 1)
        else:
            session.execute(update(Project).where(Project.id == project_id).values(
                revision=case((Project.revision >= now, Project.revision + 1), else_=now),
            ))


@event.listens_for(Session, "after_commit")
def schedule_project_exchange(session):
    if session.info.pop("project_sync_pending", False):
        request_project_sync()


def text_fragments():
    return ~select(ProjectMedia.id).where(ProjectMedia.spec_item_id == SpecItem.id).exists()


async def snapshots(session, owner_id):
    projects = {}
    fragments = {}
    rows = await session.execute(
        select(Project, SpecItem).outerjoin(
            SpecItem, (Project.id == SpecItem.project_id) & Project.deleted_at.is_(None) & text_fragments()
        ).where(Project.owner_id == owner_id).order_by(Project.id, SpecItem.position, SpecItem.id)
    )
    for project, item in rows:
        projects[project.id] = project
        if item is not None:
            fragments.setdefault(item.project_id, []).append(
                SpecFragment(title=item.title, content=item.content, position=item.position)
            )

    result = []
    for project in projects.values():
        fields = {field: getattr(project, field) for field in PROJECT_FIELDS}
        if project.deleted_at and project.deleted_at.tzinfo is None:
            fields["deleted_at"] = project.deleted_at.replace(tzinfo=timezone.utc)
        result.append(ProjectSnapshot(sync_id=project.sync_id, revision=project.revision,
                                      fragments=fragments.get(project.id, []), **fields))
    return result


async def apply_snapshots(session, owner_id, incoming, *, notices=None):
    if not incoming:
        return {}
    versions = {
        sync_id: (revision, deleted_at, status)
        for sync_id, revision, deleted_at, status in await session.execute(
            select(Project.sync_id, Project.revision, Project.deleted_at, Project.status).where(Project.owner_id == owner_id)
        )
    }
    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else postgres_insert
    changed = {}
    for snapshot in sorted(incoming, key=lambda item: item.sync_id):
        sync_id = str(snapshot.sync_id)
        revision, deleted_at, previous_status = versions.get(sync_id, (0, None, None))
        if deleted_at is not None or (snapshot.deleted_at is None and revision >= snapshot.revision):
            continue
        values = snapshot.model_dump(exclude={"sync_id", "fragments"})
        # Older clients can omit project settings. Preserve local values in that case.
        for field in ("commit_mode", "target_commit_count", "auto_push_mode", "separate_review"):
            if values[field] is None:
                del values[field]
        statement = insert(Project).values(sync_id=sync_id, owner_id=owner_id, **values)
        if snapshot.status in ACTIVE_STATUSES | {"planning"}:
            # An active snapshot carries no evidence of a user resume.
            values["status"] = case(
                (Project.status.in_(USER_RESUME_STATUSES), Project.status),
                else_=snapshot.status,
            )
        row = (await session.execute(statement.on_conflict_do_update(
            index_elements=[Project.sync_id],
            set_={**values, "updated_at": utc_now()},
            where=(
                (Project.owner_id == owner_id) & Project.deleted_at.is_(None)
                & ((Project.revision < snapshot.revision) | (snapshot.deleted_at is not None))
            ),
        ).returning(Project.id, Project.status))).one_or_none()
        if row is None:
            continue
        project_id, status = row
        if status != snapshot.status:
            snapshot = snapshot.model_copy(update={"status": status})
        changed[project_id] = snapshot
        if snapshot.deleted_at is not None:
            continue
        if snapshot.status in USER_RESUME_STATUSES | {"interrupted"} and previous_status != snapshot.status:
            notice = AgentMessage(
                project_id=project_id, sender_name="Loomis", target_name="@All", channel="team_chat",
                content="Разработка приостановлена: синхронизирован статус с другого устройства. [project_sync]",
            )
            session.add(notice)
            if notices is not None:
                notices[project_id] = notice
        versions[sync_id] = (snapshot.revision, snapshot.deleted_at, snapshot.status)
        existing = list(await session.scalars(select(SpecItem)
                         .where(SpecItem.project_id == project_id, text_fragments())
                         .order_by(SpecItem.position, SpecItem.id)))
        if [(item.title, item.content, item.position) for item in existing] != [
            (item.title, item.content, item.position) for item in snapshot.fragments
        ]:
            await session.execute(delete(SpecItem).where(SpecItem.project_id == project_id, text_fragments()))
            # Core writes preserve the received revision.
            if snapshot.fragments:
                await session.execute(SpecItem.__table__.insert(), [
                    dict(item.model_dump(), project_id=project_id) for item in snapshot.fragments
                ])
    return changed


async def notify_changes(changed, notices):
    from backend.api.ws import manager
    from backend.core.orchestrator import message_event, orchestrator

    for project_id, snapshot in changed.items():
        if snapshot.deleted_at is not None:
            await orchestrator.stop(project_id)
            await manager.close_project(project_id)
        else:
            if notice := notices.get(project_id):
                runtime = orchestrator.runtimes.get(project_id)
                if runtime is not None and snapshot.status in USER_RESUME_STATUSES:
                    project, _ = await orchestrator.load(project_id)
                    if project.status in USER_RESUME_STATUSES:
                        await orchestrator.cancel_project_work(runtime)
                await manager.broadcast(project_id, message_event(notice, None))
            await manager.publish_status(project_id, snapshot.status)


def desktop_sync_enabled():
    return FROZEN or os.environ.get("LOOMIS_DESKTOP_CHILD") == "1"


_sync_requested = asyncio.Event()


def request_project_sync():
    if desktop_sync_enabled():
        _sync_requested.set()


async def sync_desktop_projects(owner_id, token):
    from backend.services.desktop_auth import central_request

    async with async_session_factory() as session:
        outgoing = await snapshots(session, owner_id)
    response = await central_request(
        "POST", "/desktop/projects", token=token,
        body=ProjectExchange(projects=outgoing).model_dump_json().encode(),
    )
    if response.status_code in {401, 403}:
        return
    response.raise_for_status()
    incoming = ProjectExchange.model_validate_json(response.content)
    notices = {}
    async with async_session_factory() as session:
        changed = await apply_snapshots(session, owner_id, incoming.projects, notices=notices)
        await session.commit()
    await notify_changes(changed, notices)


class ProjectExchange(BaseModel):
    projects: list[ProjectSnapshot]


async def run_project_sync():
    from backend.services.model_library_sync import sync_desktop_library

    while True:
        _sync_requested.clear()
        try:
            async with async_session_factory() as session:
                rows = (await session.execute(
                    select(DesktopAuthSession.user_id, DesktopAuthSession.token)
                    .join(User, User.id == DesktopAuthSession.user_id)
                    .where(User.central_account_id.is_not(None), DesktopAuthSession.expires_at > utc_now())
                    .order_by(DesktopAuthSession.expires_at.desc())
                )).all()
            tokens = {}
            for owner_id, token in rows:
                tokens.setdefault(owner_id, token)
            for owner_id, token in tokens.items():
                for sync in (sync_desktop_projects, sync_desktop_library):
                    try:
                        await sync(owner_id, token)
                    except Exception as exc:
                        logger.debug("%s for account %s failed (%s)", sync.__name__, owner_id, type(exc).__name__)
        except Exception:
            logger.exception("Could not read Desktop project sync sessions")
        await asyncio.sleep(2)
        try:
            await asyncio.wait_for(_sync_requested.wait(), timeout=SYNC_INTERVAL)
        except TimeoutError:
            pass
