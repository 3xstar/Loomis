"""Exchange versioned project snapshots using the Desktop account session."""

import asyncio
import logging
import os
from datetime import timezone
from typing import Annotated, Literal
from uuid import UUID, uuid4, uuid5

from pydantic import AwareDatetime, BaseModel, Field, StringConstraints, model_validator
from sqlalchemy import case, delete, event, inspect, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from backend.core.orchestrator import ACTIVE_STATUSES, USER_RESUME_STATUSES
from backend.database.db import async_session_factory
from backend.database.models import (
    AgentConfig, AgentMessage, DesktopAuthSession, ModelLibraryRevision, Project, ProjectMedia,
    SpecItem, TaskLog, User, UserModelPreset, project_revision, utc_now,
)
from backend.services.team_recovery import TeamSlot
from backend.settings import FROZEN

logger = logging.getLogger(__name__)
SYNC_INTERVAL = 10


class SpecFragment(BaseModel):
    title: Annotated[str, StringConstraints(max_length=500)]
    content: str
    position: int


class AgentSnapshot(BaseModel):
    sync_id: UUID
    name: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    provider: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    model: Annotated[str, StringConstraints(min_length=1, max_length=255)]
    agent_role_type: Literal["conversational", "image_gen"]
    settings: dict
    enabled: bool
    preset_sync_id: UUID | None = None


AGENT_FIELDS = set(AgentSnapshot.model_fields) - {"sync_id", "preset_sync_id"}


class ProjectSnapshot(BaseModel):
    sync_id: UUID
    revision: int = Field(gt=0, lt=9_223_372_036_854_775_807)
    name: Annotated[str, StringConstraints(min_length=1, max_length=255)]
    description: str | None
    status: Annotated[str, StringConstraints(min_length=1, max_length=50)]
    git_repo_url: Annotated[str, StringConstraints(max_length=500, pattern=r"^[^\x00-\x1f\x7f]+$")] | None
    delivery_mode: Literal["desktop", "mobile"]
    auto_commit: bool | None = None
    commit_mode: Literal["sequential", "single_preset", "exact_count"] | None = None
    target_commit_count: int | None = Field(default=None, strict=True, ge=1, le=50)
    auto_push_mode: Literal["after_each", "manual_finish"] | None = None
    separate_review: bool | None = None
    team_slots: list[TeamSlot] | None = None
    spec_content: str | None
    plan_content: str | None
    plan_digest: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] | None
    approved_plan_digest: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] | None
    deleted_at: AwareDatetime | None
    fragments: list[SpecFragment]
    agents: list[AgentSnapshot] | None = None
    agents_revision: int = Field(default=0, ge=0, lt=9_223_372_036_854_775_807)

    @model_validator(mode="after")
    def unique_agents(self):
        if self.agents is not None and (
            len({agent.sync_id for agent in self.agents}) != len(self.agents)
            or len({agent.name for agent in self.agents}) != len(self.agents)
        ):
            raise ValueError("Duplicate project agents")
        return self


PROJECT_FIELDS = set(ProjectSnapshot.model_fields) - {"sync_id", "revision", "fragments", "agents", "agents_revision"}


@event.listens_for(Session, "before_flush")
def version_project_changes(session, _flush_context, _instances):
    changed = {
        row.id: row for row in session.dirty
        if isinstance(row, Project) and any(
            inspect(row).attrs[field].history.has_changes() for field in PROJECT_FIELDS
        )
    }
    children = session.new.union(session.dirty).union(session.deleted)
    fragment_projects = {row.project_id for row in children if isinstance(row, SpecItem) and row.project_id is not None}
    roster_projects = {
        row.project_id for row in children
        if isinstance(row, AgentConfig) and row.project_id is not None and (
            row in session.new or row in session.deleted
            or any(inspect(row).attrs[field].history.has_changes() for field in AGENT_FIELDS | {"preset_id", "preset_sync_id"})
        )
    }
    if changed or fragment_projects or roster_projects or any(isinstance(row, Project) for row in session.new):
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

    if roster_projects:
        session.execute(update(Project).where(Project.id.in_(roster_projects)).values(
            agents_revision=case((Project.agents_revision >= now, Project.agents_revision + 1), else_=now),
            updated_at=Project.updated_at,
        ))


@event.listens_for(Session, "after_commit")
def schedule_project_exchange(session):
    if session.info.pop("project_sync_pending", False):
        request_project_sync()


def text_fragments():
    return ~select(ProjectMedia.id).where(ProjectMedia.spec_item_id == SpecItem.id).exists()


class ProjectVersion(BaseModel):
    revision: int
    agents_revision: int
    deleted: bool

    def newer_than(self, other):
        if other is None:
            return True
        if self.deleted or other.deleted:
            return self.deleted and not other.deleted
        return self.revision > other.revision or self.agents_revision > other.agents_revision


class ProjectExchange(BaseModel):
    projects: list[ProjectSnapshot]
    # Omitted by legacy peers. An empty manifest means the peer has no projects.
    versions: dict[str, ProjectVersion] | None = None


async def project_versions(session, owner_id):
    rows = await session.execute(select(
        Project.sync_id, Project.revision, Project.agents_revision, Project.deleted_at,
    ).where(Project.owner_id == owner_id))
    return {
        key: ProjectVersion(revision=revision, agents_revision=agents, deleted=deleted is not None)
        for key, revision, agents, deleted in rows
    }


async def project_exchange(session, owner_id, known):
    versions = await project_versions(session, owner_id)
    ids = [key for key, version in versions.items()
           if known is None or version.newer_than(known.get(key))]
    projects = await snapshots(session, owner_id, ids) if ids else []
    return ProjectExchange(projects=projects, versions=versions)


async def snapshots(session, owner_id, sync_ids=None):
    projects = {}
    fragments = {}
    query = (
        select(Project, SpecItem).outerjoin(
            SpecItem, (Project.id == SpecItem.project_id) & Project.deleted_at.is_(None) & text_fragments()
        ).where(Project.owner_id == owner_id).order_by(Project.id, SpecItem.position, SpecItem.id)
    )
    if sync_ids is not None:
        query = query.where(Project.sync_id.in_(sync_ids))
    rows = await session.execute(query)
    for project, item in rows:
        projects[project.id] = project
        if item is not None:
            fragments.setdefault(item.project_id, []).append(
                SpecFragment(title=item.title, content=item.content, position=item.position)
            )

    rows = list(await session.scalars(select(AgentConfig).where(
        AgentConfig.project_id.in_(projects)
    ).order_by(AgentConfig.id)))
    linked_presets = {row.preset_id for row in rows if row.preset_id is not None}
    preset_keys = await preset_sync_keys(session, owner_id) if linked_presets else {}
    if linked_presets - preset_keys.keys():
        from backend.services.model_library_sync import library_state, lock_library

        await lock_library(session, owner_id)
        await library_state(session, owner_id)
        await session.flush()
        preset_keys = await preset_sync_keys(session, owner_id)
    agents = {}
    for row in rows:
        project = projects[row.project_id]
        if project.deleted_at is None:
            agents.setdefault(row.project_id, []).append(AgentSnapshot(
                sync_id=row.sync_id or uuid5(UUID(project.sync_id), row.name),
                preset_sync_id=preset_keys.get(row.preset_id, row.preset_sync_id),
                **{field: getattr(row, field) for field in AGENT_FIELDS},
            ))
    result = []
    for project in projects.values():
        fields = {field: getattr(project, field) for field in PROJECT_FIELDS}
        if project.deleted_at and project.deleted_at.tzinfo is None:
            fields["deleted_at"] = project.deleted_at.replace(tzinfo=timezone.utc)
        result.append(ProjectSnapshot(sync_id=project.sync_id, revision=project.revision,
                                      fragments=fragments.get(project.id, []),
                                      agents=agents.get(project.id, []), agents_revision=project.agents_revision, **fields))
    return result


async def preset_sync_keys(session, owner_id):
    from backend.services.model_library_sync import model_identity

    rows = await session.execute(select(ModelLibraryRevision, UserModelPreset).join(
        UserModelPreset, (UserModelPreset.id == ModelLibraryRevision.local_id)
        & (UserModelPreset.owner_id == ModelLibraryRevision.owner_id)
    ).where(ModelLibraryRevision.owner_id == owner_id, ModelLibraryRevision.kind == "model"))
    return {preset.id: row.sync_id for row, preset in rows if row.identity == model_identity(preset)}


async def detach_agent_history(session, agent_ids):
    for model in (AgentMessage, TaskLog):
        await session.execute(update(model).where(model.agent_id.in_(agent_ids)).values(agent_id=None))


async def apply_agents(session, project_id, snapshots, preset_ids):
    table = AgentConfig.__table__
    rows = list(await session.scalars(select(AgentConfig).where(AgentConfig.project_id == project_id)))
    by_key = {row.sync_id: row for row in rows if row.sync_id}
    by_name = {row.name: row for row in rows if not row.sync_id}
    matched = [(agent, by_key.get(str(agent.sync_id)) or by_name.get(agent.name)) for agent in snapshots]
    retained = {row.id for _, row in matched if row is not None}
    removed = [row.id for row in rows if row.id not in retained]
    if removed:
        await detach_agent_history(session, removed)
        await session.execute(table.delete().where(table.c.id.in_(removed)))
    for agent, row in matched:
        if row is not None and row.name != agent.name:
            await session.execute(table.update().where(table.c.id == row.id).values(name=str(uuid4())))
    for agent, row in matched:
        fields = agent.model_dump(exclude={"sync_id", "preset_sync_id"})
        preset_key = str(agent.preset_sync_id) if agent.preset_sync_id else None
        fields.update(sync_id=str(agent.sync_id), preset_sync_id=preset_key, preset_id=preset_ids.get(preset_key))
        if row is None:
            await session.execute(table.insert().values(project_id=project_id, **fields))
        else:
            await session.execute(table.update().where(table.c.id == row.id).values(**fields))
            session.expire(row)


async def apply_roster(session, owner_id, snapshot, preset_ids):
    if snapshot.agents is None:
        return
    project_id = await session.scalar(update(Project).where(
        Project.sync_id == str(snapshot.sync_id), Project.owner_id == owner_id, Project.deleted_at.is_(None),
        Project.agents_revision < snapshot.agents_revision,
    ).values(agents_revision=snapshot.agents_revision, updated_at=Project.updated_at).returning(Project.id))
    if project_id is not None:
        await apply_agents(session, project_id, snapshot.agents, preset_ids)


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
    has_presets = any(agent.preset_sync_id for snapshot in incoming for agent in snapshot.agents or ())
    preset_keys = await preset_sync_keys(session, owner_id) if has_presets else {}
    preset_ids = {key: local_id for local_id, key in preset_keys.items()}
    changed = {}
    for snapshot in sorted(incoming, key=lambda item: item.sync_id):
        sync_id = str(snapshot.sync_id)
        revision, deleted_at, previous_status = versions.get(sync_id, (0, None, None))
        if deleted_at is not None:
            continue
        if snapshot.deleted_at is None and revision >= snapshot.revision:
            await apply_roster(session, owner_id, snapshot, preset_ids)
            continue
        values = snapshot.model_dump(exclude={"sync_id", "fragments", "agents", "agents_revision"})
        # Older clients can omit project settings. Preserve local values in that case.
        for field in ("auto_commit", "commit_mode", "target_commit_count", "auto_push_mode", "separate_review", "team_slots"):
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
        if snapshot.deleted_at is None:
            await apply_roster(session, owner_id, snapshot, preset_ids)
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


# Only retain acknowledged revisions. A restart or a failed exchange starts fresh.
_relay_versions: dict[int, dict[str, ProjectVersion]] = {}


async def sync_desktop_projects(owner_id, token):
    from backend.services.desktop_auth import central_request

    known = _relay_versions.pop(owner_id, None)
    for retry_full in (False, True):
        async with async_session_factory() as session:
            outgoing = await project_exchange(session, owner_id, None if retry_full else known)
            await session.commit()
        if retry_full:
            outgoing.versions = {}
        response = await central_request(
            "POST", "/desktop/projects", token=token,
            body=outgoing.model_dump_json().encode(),
        )
        if response.status_code in {401, 403}:
            return
        response.raise_for_status()
        incoming = ProjectExchange.model_validate_json(response.content)
        # A restored relay may have lost previously acknowledged changes.
        if retry_full or known is None:
            break
        if incoming.versions is not None and not any(
            version.newer_than(incoming.versions.get(key)) for key, version in known.items()
        ):
            break
    notices = {}
    async with async_session_factory() as session:
        changed = await apply_snapshots(session, owner_id, incoming.projects, notices=notices)
        await session.commit()
    await notify_changes(changed, notices)
    if incoming.versions is not None:
        _relay_versions[owner_id] = incoming.versions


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
                for sync in (sync_desktop_library, sync_desktop_projects):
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
