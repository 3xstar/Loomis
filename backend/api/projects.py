import asyncio
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from openai import APIStatusError
from worker import diagnostic_files
from worker.adapters.provider_errors import ProviderHTTPError
from pydantic import BeforeValidator, BaseModel, ConfigDict, Field, StringConstraints, ValidationError, computed_field, field_serializer, model_validator
from sqlalchemy import case, delete, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from backend.api.messages import message_text, request_language
from backend.api.auth import CurrentUser, Session
from backend.api.ws import manager
from backend.core.context_manager import build_spec
from backend.core.doc_parser import parse_document
from backend.core import github, guidance
from backend.core.github import create_github_repo
from backend.core.hub_chat import HubChatError, hub_chat
from backend.core.media import MAX_MEDIA_BYTES, make_media, media_spec_content
from backend.core.model_performance import model_key, saved_tokens
from backend.core import desktop_acceptance
from backend.core.orchestrator import (
    PlanConflict, RESUMABLE_STATUSES, count_tokens, environment_preflight, history_visible, message_event, orchestrator,
    autonomous_desktop, probe_agent, probe_timeout, project_environment_plan, required_environment_tools,
)
from backend.database.db import engine as db_engine
from backend.database.models import DEFAULT_PROJECTS_DIR, AgentConfig, AgentMessage, CommitState, DeferredProjectChatReceipt, HostToolPath, ModelGroup, ModelLeaderboard, Project, ProjectChatAttachmentDraft, ProjectChatDraft, ProjectChatReceipt, ProjectComposerFile, ProjectGuidance, ProjectMedia, ProjectSetup, ProjectSpecDraft, ProjectSpecUpload, SpecItem, TaskLog, User, UserModelPreset, utc_now
from backend.services.model_library_sync import model_identity
from backend.services.project_summary import project_git_history, project_statistics
from backend.services.project_sync import detach_agent_history
from backend.services.project_workspace import (
    MANIFEST, SESSION_SNAPSHOT, capture_session, manifest_id, read_manifest, recover_session,
    restore_workspace, validate_workspace, workspace_folder_name, workspace_slug, write_manifest,
)
from backend.services.team_recovery import (
    TeamSlot, compatible, legacy_plan, missing_slots, project_agents, replace_slot, required_slots, roster_locked,
)
from backend.services.tool_paths import saved_tool_paths
from backend.settings import DATA_ROOT, ROOT
from worker.adapters import CLI_PROVIDERS
from worker.adapters.api_adapter import ApiAgent
from worker.docker_commands import remove_workspace_containers, workspace_compose_file
from worker.git_bridge import PROJECT_METADATA, GitBridge
from worker.step_workspace import acknowledge_publication, pending_publication
from worker.tools import HOST_TOOL_PATHS, TOOL_NAME, add_to_path, resolve_selected_binary, resolve_tool_binary

router = APIRouter(prefix="/api/projects", tags=["projects"])
hub_router = APIRouter(prefix="/api/hub", tags=["hub"])
IMAGE_MODEL_UNSUPPORTED = "Эта модель не поддерживает генерацию изображений. Выберите роль универсальной модели."
IMAGE_MODEL_CHECK_FAILED = "Не удалось проверить генерацию изображений. Проверьте подключение и повторите попытку."
ProjectName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
GitRepoURL = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500,
                                               pattern=r"^[^\x00-\x1f\x7f]+$")]
AgentName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=100, pattern=r"^[^\r\n]+$")]
ProviderName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
AutonomyMode = Annotated[Literal["autonomous", "consultative", "step_by_step"],
                         BeforeValidator(lambda value: "consultative" if value == "with_questions" else value)]
FailoverMode = Annotated[Literal["auto", "manual"],
                         BeforeValidator(lambda value: "manual" if value == "confirm" else value)]
CommitMode = Literal["sequential", "single_preset", "exact_count"]
TargetCommitCount = Annotated[int, Field(strict=True, ge=1, le=50)]
AutoPushMode = Literal["after_each", "manual_finish"]
VerbosityLevel = Literal["concise", "balanced", "detailed"]


class ProjectCreate(BaseModel):
    name: ProjectName
    description: str | None = None
    delivery_mode: Literal["desktop", "mobile"] = "desktop"
    workspace_path: str | None = Field(default=None, min_length=1, max_length=1024)
    test_command: str | None = None
    separate_review: bool = False
    meeting_interval_minutes: int = Field(default=15, ge=1, le=1440)
    deadline_minutes: int = Field(default=10, ge=1, le=1440)
    autonomy_mode: AutonomyMode = "autonomous"
    failover_mode: FailoverMode = "auto"
    verbosity_level: VerbosityLevel = "concise"
    auto_commit: bool = True
    commit_mode: CommitMode = "sequential"
    target_commit_count: TargetCommitCount = 5
    auto_push_mode: AutoPushMode = "after_each"


class ProjectCreateRequest(ProjectCreate):
    github_visibility: Literal["private", "public"] | None = None


class ProjectPatch(BaseModel):
    name: ProjectName | None = None
    description: str | None = None
    workspace_path: str | None = Field(default=None, min_length=1, max_length=1024)
    git_repo_url: GitRepoURL | None = None
    github_visibility: Literal["private", "public"] | None = None

    test_command: str | None = None
    separate_review: bool | None = None
    meeting_interval_minutes: int | None = Field(default=None, ge=1, le=1440)
    deadline_minutes: int | None = Field(default=None, ge=1, le=1440)
    autonomy_mode: AutonomyMode | None = None
    failover_mode: FailoverMode | None = None
    verbosity_level: VerbosityLevel | None = None
    auto_commit: bool | None = None
    commit_mode: CommitMode | None = None
    target_commit_count: TargetCommitCount | None = None
    auto_push_mode: AutoPushMode | None = None


class ProjectView(ProjectCreate):
    git_repo_url: GitRepoURL | None = None
    model_config = ConfigDict(from_attributes=True)

    id: int
    owner_id: int
    sync_id: str
    revision: int
    agents_revision: int
    status: str
    team_editable: bool = False
    team_locked: bool = False
    workspace_missing: bool = False
    created_at: datetime
    updated_at: datetime

    @computed_field
    @property
    def github_repo_url(self) -> str | None:
        return self.git_repo_url if github.github_repo_name(self.git_repo_url) else None

    @field_serializer("workspace_path")
    def absolute_workspace(self, value: str | None) -> str | None:
        return os.path.abspath(value) if value else None


class ProjectDetail(ProjectView):
    has_plan: bool
    plan_content: str | None
    plan_digest: str | None


AgentRole = Literal["conversational", "image_gen"]


class AgentCreate(BaseModel):
    agent_role_type: AgentRole = "conversational"
    name: AgentName
    provider: ProviderName
    model: ProjectName
    settings: dict = Field(default_factory=dict)
    enabled: bool = True


class AgentPatch(BaseModel):
    agent_role_type: AgentRole | None = None
    name: AgentName | None = None
    provider: ProviderName | None = None
    model: ProjectName | None = None
    settings: dict | None = None
    enabled: bool | None = None


class AgentView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    project_id: int
    preset_id: int | None = None
    created_at: datetime
    name: str
    provider: str
    model: str
    settings: dict
    agent_role_type: AgentRole
    enabled: bool
    total_tokens_used: int
    traffic_state: str
    last_error: str | None
    can_retry: bool

    @field_serializer("settings")
    def public_settings(self, settings: dict) -> dict:
        public = {name: value for name, value in settings.items()
                  if name not in {"api_key", "apiKey", "supports_vision", "supports_audio"}}
        public["has_api_key"] = bool(clean_api_key(settings.get("api_key") or settings.get("apiKey")))
        return public


class SpecText(BaseModel):
    draft_version: int | None = Field(default=None, ge=0, lt=2**53)
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class SpecItemView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    content: str


def default_workspace(project: Project | ProjectView) -> str:
    slug = workspace_slug(project)
    return str(DATA_ROOT / "workspaces" / f"{project.id}-{slug}")


def new_workspace(name: str, projects_dir: str | None = None) -> str:
    return str(Path(projects_dir or DEFAULT_PROJECTS_DIR) / workspace_folder_name(name))


def require_github(user: User) -> None:
    if not (user.github_token and user.github_username):
        raise HTTPException(422, "Сначала привяжите GitHub в общих настройках.")


async def available_workspace(session: AsyncSession, project: Project, path: str) -> str:
    absolute_path = os.path.realpath(path)
    reserved = await session.scalar(select(ProjectSetup.project_id).where(
        ProjectSetup.workspace == os.path.normcase(absolute_path), ProjectSetup.project_id != project.id,
    ))
    if reserved is not None:
        raise HTTPException(409, "Папка проекта уже зарезервирована.")
    used = await session.execute(select(Project.id, Project.name, Project.workspace_path).where(
        Project.id != project.id, Project.deleted_at.is_(None),
    ))
    if any(os.path.normcase(os.path.realpath(other.workspace_path or default_workspace(other))) ==
           os.path.normcase(absolute_path) for other in used):
        raise HTTPException(409, "Эта папка уже используется. Выберите другую папку проекта.")
    return absolute_path


async def link_workspace(path: str, project_id: int, repo_url: str) -> None:
    try:
        parsed = urlsplit(repo_url)
        if parsed.scheme.lower() in {"http", "https"} and (parsed.username is not None or parsed.password is not None):
            raise HTTPException(422, "Укажите адрес Git без учётных данных.")
        await github.link_project_origin(GitBridge(Path(path), project_id), repo_url,
                                         system_git=await github.system_git_available())
    except (OSError, RuntimeError, TimeoutError, ValueError):
        raise HTTPException(422, "Не удалось настроить Git. Проверьте репозиторий и права доступа к папке.") from None


async def prepare_workspace(path: str, project_id: int, repo_url: str | None) -> str:
    try:
        absolute_path = path if os.path.isabs(path) else os.path.abspath(path)
        await asyncio.to_thread(os.makedirs, absolute_path, exist_ok=True)
    except (OSError, ValueError) as exc:
        raise HTTPException(422, "Не удалось создать папку проекта. Проверьте путь и права доступа.") from exc
    if repo_url:
        await link_workspace(absolute_path, project_id, repo_url)
    return absolute_path


WORKSPACE_ACTIONS = {"council", "regenerate_plan", "approve", "resume", "rollback"}


async def reconcile_workspace(project: Project, session: AsyncSession) -> str | None:
    root = (DATA_ROOT / "workspaces").resolve()
    path = await restore_workspace(project, root)
    if path is None or (path == project.workspace_path and Path(path, MANIFEST).is_file()
                        and (project.turn_state or not Path(path, SESSION_SNAPSHOT).is_file())):
        return path
    async with orchestrator.runtime(project.id).execution_lock:
        await session.refresh(project)
        if project.deleted_at is not None:
            return None
        path = await restore_workspace(project, root)
        if path is None:
            return None
        await available_workspace(session, project, path)
        restored = await restore_workspace_session(path, project)
        await save_workspace_manifest(path, project)
        if restored or path != project.workspace_path:
            project.workspace_path = path
            await session.commit()
            if restored:
                orchestrator.runtime(project.id).restored = False
        return path


async def ensure_project_workspace(project: Project, session: AsyncSession) -> None:
    if not await reconcile_workspace(project, session):
        raise ValueError("Укажите папку проекта на ПК. Рабочая папка не найдена.")


async def restore_workspace_session(path, project):
    try:
        return await asyncio.to_thread(recover_session, Path(path).resolve(), project)
    except (OSError, ValueError) as exc:
        raise HTTPException(422, f"Не удалось восстановить сессию проекта. {exc}") from exc


async def save_workspace_manifest(path, project):
    try:
        await asyncio.to_thread(write_manifest, Path(path).resolve(), project)
    except (OSError, ValueError) as exc:
        raise HTTPException(422, f"Не удалось сохранить манифест проекта. {exc}") from exc


_active_setups: set[str] = set()


def setup_key(*parts) -> str:
    return sha256(repr(parts).encode()).hexdigest()


async def create_project(
    session: AsyncSession, owner_id: int, data: ProjectCreateRequest, *, initiated_from_telegram: bool = False,
) -> Project:
    fields = data.model_dump()
    visibility = fields.pop("github_visibility", None)
    if fields["commit_mode"] == "exact_count":
        fields["auto_push_mode"] = "after_each"
    project = Project(owner_id=owner_id, **fields)
    mobile = project.delivery_mode == "mobile"
    project.initiated_from_telegram = initiated_from_telegram or mobile
    if mobile and (project.workspace_path or (visibility and project.commit_mode != "exact_count")):
        raise HTTPException(422, "Для режима Telegram папка создаётся автоматически.")
    owner = await session.get(User, owner_id)
    if visibility:
        require_github(owner)
    requested = None if mobile else project.workspace_path or new_workspace(project.name, owner.default_projects_dir)
    key = setup_key(owner_id, data.model_dump_json(), requested, project.initiated_from_telegram,
                    owner.github_username if visibility else None)
    if key in _active_setups:
        raise HTTPException(409, "Проект уже создаётся.")
    _active_setups.add(key)
    try:
        setup = await session.get(ProjectSetup, key)
        retry = setup is not None
        if retry:
            project.id, project.sync_id = setup.project_id, setup.sync_id
        else:
            # Consume a real AUTOINCREMENT id without publishing an unfinished project.
            project.id, project.sync_id = (await session.execute(
                insert(Project).values(owner_id=owner_id, **fields).returning(Project.id, Project.sync_id)
            )).one()
            await session.execute(delete(Project).where(Project.id == project.id))
        path = os.path.realpath(requested or default_workspace(project))
        if retry:
            if os.path.normcase(path) != setup.workspace:
                raise HTTPException(409, "Путь к папке проекта изменился.")
        else:
            setup = ProjectSetup(request_key=key, owner_id=owner_id, project_id=project.id,
                                 sync_id=project.sync_id, workspace=os.path.normcase(path))
            session.add(setup)
        await session.commit()
        prepared = False
        try:
            # Resolve existing paths only after releasing the SQLite writer.
            await available_workspace(session, project, path)
            await session.commit()
            if mobile:
                await asyncio.to_thread(os.makedirs, path, exist_ok=retry)
            project.workspace_path = path
            await prepare_new_project(session, project, setup, visibility, bool(data.workspace_path))
            prepared = project.sync_id == setup.sync_id
            session.add(project)
            await session.delete(setup)
            await session.commit()
        except BaseException:
            if not prepared:
                await release_unused_setup(session, key)
            else:
                await session.rollback()
            raise
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(409, "Проект или папка уже зарегистрированы.") from exc
    except HTTPException:
        if session.in_transaction():
            await session.rollback()
        raise
    except OSError as exc:
        await session.rollback()
        raise HTTPException(422, "Не удалось создать папку проекта. Проверьте путь и права доступа.") from exc
    finally:
        _active_setups.discard(key)
    return project


async def release_unused_setup(session, key):
    await session.rollback()
    await session.execute(delete(ProjectSetup).where(
        ProjectSetup.request_key == key, ProjectSetup.repo_url.is_(None),
    ))
    await session.commit()


async def prepare_new_project(session, project, setup, visibility, explicit_path):
    path = project.workspace_path
    if os.path.lexists(Path(path) / MANIFEST):
        try:
            manifest = await asyncio.to_thread(read_manifest, Path(path))
            sync_id = str(UUID(manifest["project_id"]))
        except (OSError, ValueError) as exc:
            raise HTTPException(422, "Некорректный манифест проекта.") from exc
        if sync_id != setup.sync_id and (visibility or not explicit_path):
            raise HTTPException(409, "Эта папка уже привязана к проекту Loomis.")
        project.sync_id = sync_id
        project.workspace_path = path
        await restore_workspace_session(path, project)
        repo = manifest.get("repo_url")
        if isinstance(repo, str) and len(repo) <= 500:
            try:
                parsed = urlsplit(repo)
            except ValueError:
                raise HTTPException(422, "Некорректный адрес репозитория в манифесте проекта.") from None
            if not re.search(r"[\x00-\x1f\x7f]", repo) and not (
                parsed.scheme.lower() in {"http", "https"} and parsed.username is not None
            ):
                project.git_repo_url = repo
        return
    project.workspace_path = await prepare_workspace(path, project.id, None)
    if (Path(path) / ".git").exists():
        try:
            project.git_repo_url = await GitBridge(Path(path), project.id).git("remote", "get-url", "origin")
        except (OSError, RuntimeError, TimeoutError, ValueError):
            pass
        else:
            parsed = urlsplit(project.git_repo_url)
            if parsed.scheme.lower() in {"http", "https"} and parsed.username is not None:
                project.git_repo_url = None
    if visibility:
        project.git_repo_url = await provision_project_repo(
            session, project, path, project.name, visibility, exact_count=project.commit_mode == "exact_count",
            setup=setup,
        )
    await save_workspace_manifest(path, project)


async def provision_project_repo(session, project, path, name, visibility, *, exact_count=False, setup=None) -> str:
    owner = await session.get(User, project.owner_id)
    require_github(owner)
    editing = setup is None
    if editing:
        key = setup_key(project.sync_id, path, name, visibility, exact_count, owner.github_username)
        setup = await session.get(ProjectSetup, key)
        if setup is None:
            setup = ProjectSetup(request_key=key, owner_id=owner.id, project_id=project.id,
                                 sync_id=project.sync_id, workspace=os.path.normcase(os.path.realpath(path)))
            session.add(setup)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(409, "Проект или папка уже зарезервированы.") from exc
    if setup.stage == "linked":
        return setup.repo_url
    try:
        bridge = GitBridge(Path(path), project.id)
        await configure_repository(session, setup, bridge, owner, name, visibility, exact_count)
    except BaseException:
        if editing:
            await release_unused_setup(session, key)
        raise
    setup.stage = "linked"
    await session.commit()
    return setup.repo_url


async def configure_repository(session, setup, bridge, owner, name, visibility, exact_count):
    async def repository():
        if setup.repo_url:
            try:
                return setup.repo_url, None if exact_count else github.github_token(owner.github_token)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
        url, token = await create_github_repo(owner, name, visibility)
        setup.repo_url = url
        await session.commit()
        return url, token

    if exact_count:
        url, _ = await repository()
        try:
            await bridge.link_origin(url)
        except (OSError, RuntimeError, TimeoutError, ValueError):
            raise HTTPException(422, f"Не удалось настроить origin. Репозиторий создан на GitHub: {url}") from None
        return
    if setup.stage == "pushed":
        system_git = await github.system_git_available()
        url = setup.repo_url
    else:
        try:
            system_git = await github.initialize_project_git(
                bridge, name, owner, system_git=await github.system_git_available(),
            )
        except (OSError, RuntimeError, TimeoutError, ValueError):
            raise HTTPException(422, "Не удалось создать первый коммит. Проверьте репозиторий и права на папку.") from None
        url, token = await repository()
        try:
            await github.push_project_github(bridge, url, token, system_git=system_git)
        except RuntimeError as exc:
            raise HTTPException(422, f"{exc}\nРепозиторий создан на GitHub: {url}") from None
        setup.stage = "pushed"
        await session.commit()
    try:
        await github.link_project_origin(bridge, url, system_git=system_git)
    except (OSError, RuntimeError, TimeoutError, ValueError):
        raise HTTPException(422, f"Не удалось настроить origin. Проверьте права на папку.\nРепозиторий создан на GitHub: {url}") from None


async def owned_project(project_id: int, session: Session, user: CurrentUser) -> Project:
    project = await session.scalar(
        select(Project).where(Project.id == project_id, Project.owner_id == user.id, Project.deleted_at.is_(None))
    )
    if project is None:
        raise HTTPException(404, "Проект не найден.")
    return project


OwnedProject = Annotated[Project, Depends(owned_project)]


@router.get("", response_model=list[ProjectView])
async def list_projects(session: Session, user: CurrentUser):
    projects = list(await session.scalars(
        select(Project).where(Project.owner_id == user.id, Project.deleted_at.is_(None)).order_by(Project.id)
    ))
    return [await project_view(project, session, reconcile=False) for project in projects]


@router.post("", response_model=ProjectView, status_code=201)
async def add_project(data: ProjectCreateRequest, session: Session, user: CurrentUser):
    return await create_project(session, user.id, data)


@router.get("/dashboard-usage")
async def dashboard_usage(session: Session, user: CurrentUser):
    project_ids = select(Project.id).where(Project.owner_id == user.id, Project.deleted_at.is_(None))
    logs = (select(TaskLog.agent_id, func.sum(TaskLog.tokens).label("tokens"))
            .where(TaskLog.project_id.in_(project_ids), TaskLog.operation != "cache_tokens_saved")
            .group_by(TaskLog.agent_id).subquery())
    logged = func.coalesce(logs.c.tokens, 0)
    agent_tokens = await session.scalar(select(func.coalesce(func.sum(case(
        (AgentConfig.total_tokens_used > logged, AgentConfig.total_tokens_used), else_=logged,
    )), 0)).outerjoin(logs, logs.c.agent_id == AgentConfig.id).where(AgentConfig.project_id.in_(project_ids)))
    unassigned_tokens = await session.scalar(select(logged).where(logs.c.agent_id.is_(None))) or 0
    projects = await session.execute(select(Project.id, Project.history_state).where(Project.id.in_(project_ids)))
    savings = select(saved_tokens()).where(TaskLog.project_id.in_(project_ids),
                                           TaskLog.operation == "cache_tokens_saved")
    for project in projects:
        if project.history_state:
            savings = savings.where(or_(TaskLog.project_id != project.id, history_visible(project, TaskLog)))
    tokens_saved = await session.scalar(savings)
    return {"total_tokens": agent_tokens + unassigned_tokens, "tokens_saved": tokens_saved}


@router.get("/{project_id}", response_model=ProjectDetail)
async def get_project(project: OwnedProject, session: Session):
    view = await project_view(project, session)
    return ProjectDetail(**view.model_dump(), has_plan=bool(project.plan_content),
                         plan_content=project.plan_content, plan_digest=project.plan_digest)


async def project_view(project, session, *, reconcile=True):
    path = project.workspace_path
    if reconcile:
        try:
            path = await reconcile_workspace(project, session)
        except HTTPException:
            path = None
    return ProjectView.model_validate(project).model_copy(update={
        "workspace_path": path, "workspace_missing": path is None, "team_locked": roster_locked(project),
    })


class WorkspaceSelection(BaseModel):
    path: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)]


@router.post("/{project_id}/workspace", response_model=ProjectView)
async def bind_project_workspace(data: WorkspaceSelection, project: OwnedProject, request: Request, session: Session):
    require_local_request(request)
    return await bind_workspace_path(data, project, session)


async def bind_workspace_path(data: WorkspaceSelection, project: Project, session: AsyncSession):
    async with orchestrator.runtime(project.id).execution_lock:
        await session.refresh(project)
        if project.deleted_at is not None:
            raise HTTPException(404, "Проект не найден.")
        if project.workspace_path and Path(project.workspace_path).is_dir() and project.status in {"running", "council", "finalizing"}:
            raise HTTPException(409, "Сначала приостановите проект.")
        try:
            if not Path(data.path).is_absolute():
                raise ValueError("Укажите полный путь к папке проекта.")
            path = await available_workspace(session, project, data.path)
            await validate_workspace(project, Path(path))
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc
        restored = await restore_workspace_session(path, project)
        await save_workspace_manifest(path, project)
        project.workspace_path = path
        await session.commit()
        if restored:
            orchestrator.runtime(project.id).restored = False
    return ProjectView.model_validate(project).model_copy(update={"team_locked": roster_locked(project)})


async def project_folder_for_open(project: OwnedProject, session: Session) -> Path:
    try:
        await ensure_project_workspace(project, session)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    path = Path(project.workspace_path).absolute()
    if not await asyncio.to_thread(path.is_dir):
        raise HTTPException(404, "Папка проекта не найдена.")
    return path


@router.get("/{project_id}/folder-location", include_in_schema=False)
async def project_folder_location(project: OwnedProject, request: Request, response: Response, session: Session):
    require_local_request(request)
    if os.environ.get("LOOMIS_DESKTOP_EMBEDDED") != "1":
        raise HTTPException(404)
    response.headers["Cache-Control"] = "no-store"
    # Resolve only the authenticated owner's bound folder. This route does
    # not launch Explorer in the embedded backend (which runs behind the UI).
    return {"path": str(await project_folder_for_open(project, session))}


@router.post("/{project_id}/open-folder", status_code=204)
async def open_project_folder(project: OwnedProject, session: Session):
    path = await project_folder_for_open(project, session)
    try:
        if sys.platform == "win32":
            await asyncio.to_thread(os.startfile, str(path))
        else:
            command = "open" if sys.platform == "darwin" else "xdg-open"
            await asyncio.to_thread(subprocess.run, [command, str(path)], check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise HTTPException(500, "Не удалось открыть папку проекта.") from exc


class SpecEditDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: int = Field(gt=0)
    content: str = Field(max_length=250_000)


class SpecDraftBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=0, lt=2**53)
    text: str = Field(max_length=250_000)
    note: str = Field(max_length=250_000)
    edit: SpecEditDraft | None = None


def spec_draft_view(row):
    if row is None:
        return {"version": 0, "text": "", "note": "", "edit": None}
    return {"version": row.version, **{key: row.content[key] for key in ("text", "note", "edit")}}


async def pending_spec_files(session: AsyncSession, project_id: int):
    pending = await session.execute(select(ProjectSpecUpload.request_id, ProjectSpecUpload.name).where(
        ProjectSpecUpload.project_id == project_id, ProjectSpecUpload.expires_at > utc_now()
    ).order_by(ProjectSpecUpload.expires_at))
    return [dict(id=key, name=name) for key, name in pending]


@router.get("/{project_id}/spec-draft")
async def read_spec_draft(project: OwnedProject, session: Session, response: Response):
    response.headers["Cache-Control"] = "no-store"
    view = spec_draft_view(await session.get(ProjectSpecDraft, project.id))
    if attachment_draft_enabled():
        view["pending_files"] = await pending_spec_files(session, project.id)
    return view


@router.put("/{project_id}/spec-draft")
async def write_spec_draft(data: SpecDraftBody, project: OwnedProject, session: Session, response: Response):
    response.headers["Cache-Control"] = "no-store"
    content = data.model_dump(exclude={"version"})
    conflict = HTTPException(409, "Черновик ТЗ изменён в другом окне.")
    async with orchestrator.runtime(project.id).execution_lock:
        await require_draft(session, project)
        if data.edit:
            await get_spec_text_item(data.edit.id, project, session)
        saved = await session.get(ProjectSpecDraft, project.id)
        if saved and all(saved.content[k] == v for k, v in content.items()):
            return spec_draft_view(saved)
        if not saved:
            if data.version:
                raise conflict
            session.add(ProjectSpecDraft(project_id=project.id, version=1, content=content))
        else:
            changed = await session.execute(update(ProjectSpecDraft).where(
                ProjectSpecDraft.project_id == project.id, ProjectSpecDraft.version == data.version,
            ).values(version=data.version + 1, content=content))
            if changed.rowcount != 1:
                raise conflict
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise conflict from None
        return {"version": data.version + 1, **content}


async def consume_spec_note(session, project, text, item_id=None):
    """Clear only a matching composer as part of the note's own commit, including after a lost reply."""
    row = await session.get(ProjectSpecDraft, project.id)
    if row is None:
        return
    edit = row.content.get("edit")
    if item_id is None and row.content["note"].strip() == text:
        row.content = {**row.content, "note": ""}
    elif edit and edit["id"] == item_id and edit["content"].strip() == text:
        row.content = {**row.content, "edit": None}
    else:
        return
    row.version += 1


@router.get("/{project_id}/spec-items", response_model=list[SpecItemView])
async def list_spec_items(project: OwnedProject, session: Session):
    return list(await session.scalars(
        select(SpecItem).where(SpecItem.project_id == project.id).order_by(SpecItem.position, SpecItem.id)
    ))


SPEC_FILE_EXTENSIONS = {
    ".pdf", ".docx", ".txt", ".md", ".csv", ".tsv", ".rst", ".log",
    ".py", ".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs", ".cs", ".c", ".cpp", ".cc", ".h", ".hpp", ".lua",
    ".gd", ".gdshader", ".tscn", ".tres", ".unity", ".prefab", ".shader", ".hlsl", ".glsl", ".uproject", ".uplugin",
    ".json", ".jsonc", ".yaml", ".yml", ".xml", ".toml", ".ini", ".cfg", ".conf", ".properties",
    ".html", ".htm", ".css", ".scss", ".sass", ".less", ".sql", ".sh", ".bat", ".cmd", ".ps1",
    ".java", ".kt", ".go", ".rs", ".rb", ".php", ".swift", ".vue", ".svelte",
}


async def parse_spec_file(title, path):
    try:
        content = await parse_document(path)
    except Exception as exc:
        raise HTTPException(422, "Не удалось прочитать файл.") from exc
    if "\x00" in content:
        raise HTTPException(422, "Не удалось прочитать файл.")
    if not content:
        raise HTTPException(422, "В файле не найден текст.")
    return title[:500], content


@router.put("/{project_id}/spec-draft/files/{request_id}", status_code=201)
async def stage_spec_upload(project: OwnedProject, request_id: UUID, request: Request, session: Session):
    check_attachment_draft_enabled()
    async with request.form(max_files=1, max_fields=0) as form:
        upload = form.get("file")
        if not isinstance(upload, UploadFile) or not upload.filename:
            raise HTTPException(422, "Прикрепите файл.")
        name = Path(upload.filename.replace("\\", "/")).name
        if len(name) > 500 or Path(name).suffix.lower() not in SPEC_FILE_EXTENSIONS | {".png", ".jpg", ".jpeg", ".webp"}:
            raise HTTPException(422, "Проверьте имя и формат файла.")
        data = await upload.read(MAX_MEDIA_BYTES + 1)
        if not 0 < len(data) <= MAX_MEDIA_BYTES:
            raise HTTPException(422, "Проверьте размер файла.")
    async with orchestrator.runtime(project.id).execution_lock:
        await require_draft(session, project)
        await session.execute(delete(ProjectSpecUpload).where(
            ProjectSpecUpload.project_id == project.id, ProjectSpecUpload.expires_at <= utc_now()))
        count = await session.scalar(select(func.count()).select_from(ProjectSpecUpload).where(
            ProjectSpecUpload.project_id == project.id))
        if count >= 8:
            raise HTTPException(409, "Сначала завершите импорт предыдущих материалов.")
        session.add(ProjectSpecUpload(project_id=project.id, request_id=str(request_id), name=name,
                                      data=data, expires_at=utc_now() + timedelta(days=7)))
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise HTTPException(409, "Импорт уже начат.") from None
    return dict(id=str(request_id), name=name)


async def consume_spec_upload(session, project_id, request_id):
    result = await session.execute(delete(ProjectSpecUpload).where(
        ProjectSpecUpload.project_id == project_id, ProjectSpecUpload.request_id == str(request_id)))
    if result.rowcount != 1:
        raise HTTPException(409, "Импорт уже завершён или отменён.")


@router.delete("/{project_id}/spec-draft/files/{request_id}", status_code=204)
async def cancel_spec_upload(project: OwnedProject, request_id: UUID, session: Session):
    check_attachment_draft_enabled()
    await consume_spec_upload(session, project.id, request_id)
    await session.commit()


@router.post("/{project_id}/spec-draft/files/{request_id}", status_code=201)
async def finish_spec_upload(project: OwnedProject, request_id: UUID, session: Session):
    check_attachment_draft_enabled()
    await require_draft(session, project)
    row = await session.get(ProjectSpecUpload, (project.id, str(request_id)))
    if not row or row.expires_at.replace(tzinfo=timezone.utc) <= utc_now():
        raise HTTPException(404, "Материал недоступен.")
    suffix = Path(row.name).suffix.lower()
    if suffix in {".png", ".jpg", ".jpeg", ".webp"}:
        try:
            media = make_media(project.id, row.name, row.data)
            item = await store_spec_media(session, project, media, upload_id=request_id)
        except (ValueError, RuntimeError, OSError) as exc:
            raise HTTPException(422, "Не удалось обработать медиафайл.") from exc
    else:
        with TemporaryDirectory() as directory:
            path = Path(directory) / ("upload" + (suffix if suffix in {".pdf", ".docx"} else ".txt"))
            path.write_bytes(row.data)
            title, content = await parse_spec_file(row.name, path)
        async with orchestrator.runtime(project.id).execution_lock:
            await require_draft(session, project)
            await consume_spec_upload(session, project.id, request_id)
            item = await append_spec_item(session, project, title, content)
            await session.commit()
    return {"id": item.id}


async def read_spec_item(request: Request) -> tuple[str, str, int | None]:
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type == "application/json":
        try:
            note = SpecText.model_validate_json(await request.body())
            return "Текст", note.text, note.draft_version
        except ValidationError as exc:
            raise HTTPException(422, "Введите текст ТЗ.") from exc
    if media_type != "multipart/form-data":
        raise HTTPException(415, "Передайте JSON или файл.")
    async with request.form(max_files=1, max_fields=0) as form:
        upload = form.get("file")
        if not isinstance(upload, UploadFile) or not upload.filename:
            raise HTTPException(422, "Прикрепите файл в поле file.")
        title = Path(upload.filename.replace("\\", "/")).name
        suffix = Path(title).suffix.lower()
        if suffix not in SPEC_FILE_EXTENSIONS:
            raise HTTPException(415, "Этот формат файла не поддерживается.")
        with TemporaryDirectory() as directory:
            # Source files and configs use the existing plain-text decoder.
            parser_suffix = suffix if suffix in {".pdf", ".docx"} else ".txt"
            path = Path(directory) / f"upload{parser_suffix}"
            with path.open("wb") as stream:
                while chunk := await upload.read(1024 * 1024):
                    stream.write(chunk)
            name, content = await parse_spec_file(title, path)
            return name, content, None


async def require_draft(session: Session, project: Project) -> None:
    await session.refresh(project)
    if project.deleted_at is not None or project.status != "draft":
        raise HTTPException(409, "Материалы ТЗ доступны в черновике.")


async def append_spec_item(session: Session, project: Project, title: str, content: str) -> SpecItem:
    position = await session.scalar(
        select(func.max(SpecItem.position)).where(SpecItem.project_id == project.id)
    )
    item = SpecItem(project_id=project.id, title=title, content=content, position=(position or 0) + 1)
    session.add(item)
    return item


@router.post("/{project_id}/spec-items", response_model=SpecItemView, status_code=201)
async def add_spec_item(request: Request, project: OwnedProject, session: Session):
    await require_draft(session, project)
    title, content, version = await read_spec_item(request)
    async with orchestrator.runtime(project.id).execution_lock:
        await require_draft(session, project)
        if version is not None:
            draft = await session.get(ProjectSpecDraft, project.id)
            # A retry after a lost response may refer only to this exact consumed draft.
            if draft and draft.version == version + 1 and (saved := draft.content.get("_note_id")):
                existing = await session.get(SpecItem, saved)
                if (existing and existing.project_id == project.id and existing.title == "Текст"
                        and existing.content == content):
                    return existing
            if not draft or draft.version != version or draft.content["note"].strip() != content:
                raise HTTPException(409, "Черновик заметки изменился. Откройте проект заново.")
        item = await append_spec_item(session, project, title, content)
        if title == "Текст":
            await consume_spec_note(session, project, content)
            if version is not None:
                await session.flush()
                draft.content = {**draft.content, "_note_id": item.id}
        await session.commit()
    return item


async def get_spec_text_item(item_id: int, project: Project, session: Session) -> SpecItem:
    item = await session.get(SpecItem, item_id)
    if item is None or item.project_id != project.id or item.title != "Текст":
        raise HTTPException(404, "Текстовый фрагмент ТЗ не найден.")
    return item


@router.patch("/{project_id}/spec-items/{item_id}", response_model=SpecItemView)
async def edit_spec_item(item_id: int, data: SpecText, project: OwnedProject, session: Session):
    async with orchestrator.runtime(project.id).execution_lock:
        await require_draft(session, project)
        item = await get_spec_text_item(item_id, project, session)
        draft = await session.get(ProjectSpecDraft, project.id)
        edit = draft and draft.content.get("edit")
        if data.draft_version is None:
            if edit and edit["id"] == item.id and edit["content"].strip() != data.text:
                raise HTTPException(409, "Эту заметку уже редактируют. Проверьте черновик ТЗ.")
        else:
            if not draft or draft.version != data.draft_version:
                if (draft and draft.version == data.draft_version + 1 and not edit
                        and item.content == data.text):
                    return item
                raise HTTPException(409, "Черновик заметки изменился. Откройте проект заново.")
            if not edit or edit["id"] != item.id or edit["content"].strip() != data.text:
                raise HTTPException(409, "Проверьте текст редактируемой заметки.")
        item.content = data.text
        await consume_spec_note(session, project, data.text, item.id)
        await session.commit()
    return item


@router.delete("/{project_id}/spec-items/{item_id}", status_code=204)
async def delete_spec_item(item_id: int, project: OwnedProject, session: Session):
    async with orchestrator.runtime(project.id).execution_lock:
        await require_draft(session, project)
        item = await session.get(SpecItem, item_id)
        if item is None or item.project_id != project.id:
            raise HTTPException(404, "Материал ТЗ не найден.")
        draft = await session.get(ProjectSpecDraft, project.id)
        edit = draft and draft.content.get("edit")
        if edit and edit["id"] == item.id:
            raise HTTPException(409, "Сначала сохраните или отмените правки этой заметки.")
        await session.delete(item)
        await session.commit()


@router.patch("/{project_id}", response_model=ProjectView)
async def update_project(data: ProjectPatch, project: OwnedProject, session: Session, user: CurrentUser):
    if data.github_visibility or data.git_repo_url:
        require_github(user)
    return await edit_project(data, project, session)


async def edit_project(data: ProjectPatch, project: Project, session: AsyncSession):
    updates = data.model_dump(exclude_unset=True)
    visibility = updates.pop("github_visibility", None)
    if visibility and updates.get("git_repo_url"):
        raise HTTPException(422, "Выберите адрес существующего репозитория или автоматическое создание.")
    required = {
        "name", "deadline_minutes", "meeting_interval_minutes", "autonomy_mode", "failover_mode",
        "verbosity_level", "auto_commit", "commit_mode", "target_commit_count", "auto_push_mode", "separate_review",
    }
    if any(field in required and value is None for field, value in updates.items()):
        raise HTTPException(422, "Обязательные настройки проекта не могут быть пустыми.")
    configure_workspace = bool(visibility or updates.keys() & {"workspace_path", "git_repo_url"})
    git_strategy = updates.keys() & {"commit_mode", "target_commit_count", "auto_push_mode"}
    plan_settings = git_strategy | (updates.keys() & {"separate_review"})
    boundary = orchestrator.runtime(project.id).execution_lock if configure_workspace or plan_settings else nullcontext()
    async with boundary:
        await session.refresh(project)
        mode = updates.get("commit_mode", project.commit_mode)
        if git_strategy and mode == "exact_count":
            updates["auto_push_mode"] = "after_each"
        if git_strategy and not project.team_editable and any(
            updates[key] != getattr(project, key) for key in git_strategy
        ):
            raise HTTPException(409, "Настройки коммитов доступны до запуска планирования.")
        if project.delivery_mode == "mobile" and (
            "workspace_path" in updates or (configure_workspace and mode != "exact_count")
        ):
            raise HTTPException(422, "Для режима Telegram папка создаётся автоматически.")
        if project.status in {"running", "council", "finalizing"} and "workspace_path" in updates:
            raise HTTPException(409, "Сначала приостановите проект.")
        if ("workspace_path" in updates and updates["workspace_path"] != project.workspace_path
                and project.commit_mode == "exact_count" and project.approved_plan_digest):
            raise HTTPException(409, "Рабочую папку можно изменить до утверждения плана с заданным числом коммитов.")
        if configure_workspace:
            path = updates.get("workspace_path", project.workspace_path) or default_workspace(project)
            if "workspace_path" in updates:
                path = await available_workspace(session, project, path)
            original = Path(project.workspace_path).resolve() if project.workspace_path else None
            candidate = Path(path).resolve()
            try:
                if os.path.lexists(candidate / MANIFEST) and manifest_id(candidate) != project.sync_id:
                    raise ValueError("Эта папка принадлежит другому проекту.")
                if original is None or not original.is_dir() or (
                    candidate != original and (not project.team_editable or project.git_repo_url or (candidate / ".git").exists())
                ):
                    await validate_workspace(project, candidate)
            except (OSError, ValueError) as exc:
                raise HTTPException(422, str(exc)) from exc
            repo_url = None if visibility else updates.get("git_repo_url", project.git_repo_url)
            await session.commit()
            updates["workspace_path"] = await prepare_workspace(path, project.id, repo_url)
            if visibility:
                updates["git_repo_url"] = await provision_project_repo(
                    session, project, updates["workspace_path"], updates.get("name", project.name), visibility,
                    exact_count=mode == "exact_count",
                )
        previous_workspace = project.workspace_path
        workspace_changed = updates.get("workspace_path", previous_workspace) != previous_workspace
        invalidate = (workspace_changed and previous_workspace) or (
            project.status == "awaiting_approval" and any(updates[key] != getattr(project, key) for key in plan_settings)
        )
        for field, value in updates.items():
            setattr(project, field, value)
        if configure_workspace or ("name" in updates and project.workspace_path and Path(project.workspace_path).is_dir()):
            await save_workspace_manifest(project.workspace_path, project)
        if visibility:
            await session.execute(delete(ProjectSetup).where(ProjectSetup.project_id == project.id))
        if invalidate:
            orchestrator.invalidate_plan(project)
        await session.commit()
        await session.refresh(project)
        if invalidate:
            await orchestrator.plan_invalidated(project)
    return project


class ProjectDeletionResult(BaseModel):
    project_deleted: bool = False
    github_repo_deleted: bool = False
    warning: str | None = None


def retry_readonly_removal(remove, path, error):
    if os.name != "nt" or not isinstance(error[1], PermissionError) or remove not in (os.unlink, os.rmdir):
        raise error[1]
    os.chmod(path, stat.S_IWRITE)
    remove(path)


def delete_workspace(workspace: Path, tool_paths):
    if not workspace.exists():
        return
    if compose_file := workspace_compose_file(workspace):
        docker = resolve_tool_binary("docker", tool_paths)
        if not docker:
            raise OSError("Docker не найден.")
        remove_workspace_containers(docker, workspace, compose_file)
    shutil.rmtree(workspace, onerror=retry_readonly_removal)


async def remove_project(
    project: Project, session: AsyncSession, user: User, *, delete_remote: bool = False,
    delete_local_folder: bool = False,
) -> ProjectDeletionResult:
    await orchestrator.stop(project.id)
    result = ProjectDeletionResult()
    if delete_local_folder and project.workspace_path:
        try:
            workspace = Path(project.workspace_path).resolve()
            root = ROOT.resolve()
            workspaces = (DATA_ROOT / "workspaces").resolve()
            if root.is_relative_to(workspace) or workspaces.is_relative_to(workspace):
                raise OSError("Protected workspace")
            other_paths = await session.scalars(select(Project.workspace_path).where(
                Project.id != project.id, Project.workspace_path.is_not(None), Project.deleted_at.is_(None),
            ))
            for path in other_paths:
                other = Path(path).resolve()
                if other.is_relative_to(workspace) or workspace.is_relative_to(other):
                    raise ValueError("Папка пересекается с папкой другого проекта.")
            await validate_workspace(project, workspace, saved=True)
            tool_paths = await saved_tool_paths() if workspace_compose_file(workspace) else None
            await asyncio.to_thread(delete_workspace, workspace, tool_paths)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            result.warning = f"Не удалось удалить папку проекта.\n{exc}\nУстраните причину и повторите удаление."
            return result
    if delete_remote and (repo_url := project.git_repo_url) and github.github_repo_name(repo_url):
        if not user.github_token:
            result.warning = "GitHub не подключён. Репозиторий не удалён."
        else:
            try:
                token = github.github_token(user.github_token)
            except ValueError as exc:
                result.warning = str(exc)
            else:
                result.warning = await github.delete_github_repo(token, repo_url)
                result.github_repo_deleted = result.warning is None
    project.deleted_at = utc_now()
    await session.execute(delete(ProjectSetup).where(ProjectSetup.project_id == project.id))
    await session.commit()
    await manager.close_project(project.id)
    result.project_deleted = True
    return result


@router.delete("/{project_id}", response_model=ProjectDeletionResult, responses={204: {"description": "Project deleted"}})
async def delete_project(
    project: OwnedProject, session: Session, user: CurrentUser, request: Request, delete_github_repo: bool = False,
    delete_local_folder: bool = False,
) -> ProjectDeletionResult | Response:
    result = await remove_project(project, session, user, delete_remote=delete_github_repo,
                                  delete_local_folder=delete_local_folder)
    if result.warning:
        result.warning = message_text(result.warning, request_language(request))
    return result if delete_github_repo or delete_local_folder else Response(status_code=204)


async def owned_agent(agent_id: int, project: OwnedProject, session: Session) -> AgentConfig:
    agent = await session.scalar(
        select(AgentConfig).where(AgentConfig.id == agent_id, AgentConfig.project_id == project.id)
    )
    if agent is None:
        raise HTTPException(404, "Агент не найден.")
    return agent


OwnedAgent = Annotated[AgentConfig, Depends(owned_agent)]


@router.get("/{project_id}/agents", response_model=list[AgentView])
async def list_agents(project: OwnedProject, session: Session):
    return list(await session.scalars(
        select(AgentConfig).where(AgentConfig.project_id == project.id).order_by(AgentConfig.id)
    ))


async def save_agent(session: AsyncSession) -> None:
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "Не удалось сохранить агента. Проверьте имя и проект.") from None


def setting_text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def clean_api_key(value: object) -> str:
    return re.sub(r"^(?:Bearer(?:\s+|$))+", "", setting_text(value), flags=re.IGNORECASE).strip()


def invalid_agent_field(field: str, message: str) -> None:
    raise HTTPException(422, [{"loc": ["body", field], "msg": message}])


def validate_agent_settings(provider: str, settings: dict, model: str) -> dict:
    config = settings.copy()
    config.pop("tool_check", None)
    config.pop("supports_tools", None)
    config.pop("has_api_key", None)
    config.pop("supports_vision", None)
    config.pop("supports_audio", None)
    if provider.lower() in CLI_PROVIDERS:
        command = setting_text(config.get("command"))
        if not command:
            invalid_agent_field("command", "Введите команду запуска.")
        config["command"] = command
        return config

    base_url = setting_text(config.pop("base_url", config.pop("baseUrl", None)))
    api_key = clean_api_key(config.pop("api_key", config.pop("apiKey", None)))
    try:
        parsed = urlsplit(base_url)
        port = parsed.port
        valid_url = (
            base_url.startswith(("http://", "https://"))
            and parsed.hostname
            and (port is None or port > 0)
            and not any(char.isspace() or ord(char) < 32 or char == "\\" for char in base_url)
        )
    except ValueError:
        valid_url = False
    if not valid_url:
        invalid_agent_field("base_url", "Введите корректный Base URL с http:// или https://.")
    if not api_key:
        invalid_agent_field("api_key", "Введите API Key.")
    config["base_url"] = base_url
    config["api_key"] = api_key
    config["model"] = model
    return config


async def test_config(project_id, agent):
    try:
        return await probe_agent(project_id, agent)
    except TimeoutError as exc:
        seconds = probe_timeout(agent)
        raise HTTPException(400, f"Таймаут проверки агента ({seconds} секунд).",
                            headers={"X-Loomis-Probe-Timeout": str(seconds)}) from exc
    except Exception as exc:
        if agent.agent_role_type == "image_gen" and unsupported_image_response(exc):
            raise HTTPException(422, IMAGE_MODEL_UNSUPPORTED) from None
        raise HTTPException(400, str(exc) or type(exc).__name__) from exc


def unsupported_image_response(exc: Exception) -> bool:
    cause = exc.__cause__
    if isinstance(cause, (httpx.HTTPStatusError, APIStatusError)):
        # A download error says nothing about whether the generation endpoint supports the model.
        return (
            cause.response.request.method == "POST"
            and cause.response.status_code in {405, 415, 501}
        )
    return isinstance(exc, ValueError) and isinstance(cause, (IndexError, KeyError, TypeError, AttributeError, ValueError))


class ExistingAgentTest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: int


class AgentCandidateTest(AgentCreate):
    name: AgentName = "Проверка"
    agent_id: int | None = None


@router.post("/{project_id}/agents", response_model=AgentView, status_code=201)
async def add_agent(data: AgentCreate, project: OwnedProject, session: Session):
    agent = AgentConfig(project_id=project.id, **data.model_dump())
    agent.settings = validate_agent_settings(agent.provider, agent.settings, agent.model)
    return await persist_new_agent(agent, project, session)


async def persist_new_agent(agent, project, session):
    async with orchestrator.runtime(project.id).execution_lock:
        await require_agent_changes(project, session)
        tokens = await test_config(project.id, agent)
        agent.tested_at = utc_now()
        session.add(agent)
        agent.total_tokens_used = tokens
        await count_tokens(session, project.owner_id, agent, tokens)
        invalidate = project.status == "awaiting_approval" or (agent.enabled and project.team_editable)
        if invalidate:
            orchestrator.invalidate_plan(project)
        await save_agent(session)
        if invalidate:
            await orchestrator.plan_invalidated(project)
        await orchestrator.publish_traffic(agent)
    return agent


@router.post("/{project_id}/agents/test")
async def test_agent(data: AgentCandidateTest | ExistingAgentTest, project: OwnedProject, session: Session):
    if isinstance(data, AgentCandidateTest):
        agent = AgentConfig(project_id=project.id, **data.model_dump(exclude={"agent_id"}))
        existing_settings = {}
        if data.agent_id is not None:
            existing = await owned_agent(data.agent_id, project, session)
            existing_settings = existing.settings
        agent.settings = merged_agent_settings(agent.provider, agent.model, existing_settings, agent.settings)
        if data.agent_id is not None and existing.provider == agent.provider and existing.model == agent.model:
            agent.id = existing.id
            agent.preset_id = existing.preset_id
        async with orchestrator.runtime(project.id).execution_lock:
            tokens = await test_config(project.id, agent)
            await count_tokens(session, project.owner_id, agent, tokens)
            await session.commit()
        return {"status": "success"}
    async with orchestrator.runtime(project.id).execution_lock:
        await require_agent_changes(project, session)
        agent = await owned_agent(data.agent_id, project, session)
        try:
            tokens = await test_config(project.id, agent)
        except HTTPException as exc:
            if agent.traffic_state != "asking":
                await orchestrator.traffic(agent, "error", exc.detail)
            raise
        if agent.traffic_state != "asking":
            agent.traffic_state = "waiting"
        agent.tested_at = utc_now()
        agent.cooldown_until = None
        await count_tokens(session, project.owner_id, agent, tokens)
        await session.commit()
        await orchestrator.publish_traffic(agent)
    return {"status": "success"}


async def require_agent_changes(project, session, *, slot_import=False):
    await session.refresh(project)
    if project.deleted_at is not None:
        raise HTTPException(404, "Проект не найден.")
    if roster_locked(project) and not slot_import:
        raise HTTPException(409, "После утверждения плана команду можно восстановить только по свободным слотам.")


@router.get("/{project_id}/agents/{agent_id}", response_model=AgentView)
async def get_agent(agent: OwnedAgent):
    return agent


@router.patch("/{project_id}/agents/{agent_id}", response_model=AgentView)
async def edit_agent(data: AgentPatch, project: OwnedProject, agent: OwnedAgent, session: Session):
    async with orchestrator.runtime(project.id).execution_lock:
        await require_agent_changes(project, session)
        agent = await owned_agent(agent.id, project, session)
        await session.refresh(agent)
        return await update_agent(data, project, agent, session)


async def update_agent(data, project, agent, session):
    updates = data.model_dump(exclude_unset=True)
    if any(value is None for value in updates.values()):
        raise HTTPException(422, "Поля агента не могут быть пустыми.")
    provider = updates.get("provider", agent.provider)
    if len(updates.get("name", agent.name).strip()) < 2:
        invalid_agent_field("name", "Имя агента должно содержать не менее двух символов.")
    model = updates.get("model", agent.model)
    if not model.strip():
        invalid_agent_field("model", "Введите имя модели.")
    updates["settings"] = merged_agent_settings(provider, model, agent.settings, updates.get("settings", {}))
    candidate = AgentConfig(
        name=updates.get("name", agent.name), provider=provider, model=model, settings=updates["settings"],
        agent_role_type=updates.get("agent_role_type", agent.agent_role_type),
    )
    same_model = (provider, model) == (agent.provider, agent.model)
    if same_model:
        candidate.preset_id = agent.preset_id
    tokens = await test_config(project.id, candidate)
    updates["settings"] = candidate.settings
    await count_tokens(session, project.owner_id, candidate, tokens)
    if not same_model:
        agent.preset_id = agent.preset_sync_id = None
    agent.total_tokens_used += tokens
    changed = any(getattr(agent, field) != value for field, value in updates.items())
    active_roster_changed = changed and (agent.enabled or updates.get("enabled", False))
    invalidate = (active_roster_changed and project.team_editable) or (changed and project.status == "awaiting_approval")
    if invalidate:
        orchestrator.invalidate_plan(project)
    for field, value in updates.items():
        setattr(agent, field, value)
    agent.tested_at = utc_now()
    agent.cooldown_until = None
    if agent.traffic_state != "asking" or active_roster_changed:
        agent.traffic_state = "waiting"
    await save_agent(session)
    if invalidate:
        await orchestrator.plan_invalidated(project)
    await orchestrator.publish_traffic(agent)
    return agent


def merged_agent_settings(provider, model, existing, supplied):
    settings = {**existing, **supplied}
    for alias, field in (("baseUrl", "base_url"), ("apiKey", "api_key")):
        if alias in supplied and field not in supplied:
            settings[field] = supplied[alias]
    return validate_agent_settings(provider, settings, model)


@router.delete("/{project_id}/agents/{agent_id}", status_code=204)
async def delete_agent(project: OwnedProject, agent: OwnedAgent, session: Session):
    async with orchestrator.runtime(project.id).execution_lock:
        await require_agent_changes(project, session)
        agent = await owned_agent(agent.id, project, session)
        await session.refresh(agent)
        invalidate = project.status == "awaiting_approval" or (agent.enabled and project.team_editable)
        if invalidate:
            orchestrator.invalidate_plan(project)
        await detach_agent_history(session, [agent.id])
        await session.delete(agent)
        await session.commit()
        if invalidate:
            await orchestrator.plan_invalidated(project)



class ClearView(BaseModel):
    channel: Literal["team_chat", "direct", "terminal"]
    agent_id: int | None = None


@router.get("/{project_id}/history")
async def project_history(
    project: OwnedProject, session: Session, compact: bool = False,
    channel: Literal["team_chat", "terminal", "direct"] | None = None,
    agent_id: int | None = None,
    before_id: Annotated[int | None, Query(ge=0)] = None,
    after_id: Annotated[int | None, Query(ge=0)] = None,
    snapshot_id: Annotated[int | None, Query(ge=0)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
    include_completed: bool = False,
):
    msg = AgentMessage
    visible = (msg.project_id == project.id, msg.is_ui_cleared.is_(False), history_visible(project, msg))
    query = select(msg, AgentConfig.name).outerjoin(AgentConfig, msg.agent_id == AgentConfig.id).where(*visible)
    if compact:
        if before_id is not None and after_id is not None:
            raise HTTPException(422, "Задайте только одно направление истории.")
        # Appends advance the snapshot without invalidating earlier pages.
        cleared = await session.scalar(select(func.count(msg.id)).where(
            msg.project_id == project.id, msg.is_ui_cleared.is_(True)))
        version = sha256(json.dumps([project.history_state, project.agents_revision, cleared],
                                    sort_keys=True).encode()).hexdigest()
        if snapshot_id is None:
            snapshot_id = await session.scalar(select(func.max(msg.id)).where(*visible)) or 0
        query = query.where(msg.id <= snapshot_id)
        if channel is not None:
            query = query.where(msg.channel == channel)
        if agent_id is not None:
            query = query.where(msg.agent_id == agent_id)
        if before_id is not None:
            query = query.where(msg.id < before_id)
        if after_id is not None:
            query = query.where(msg.id > after_id)
        order = msg.id.asc() if after_id is not None else msg.id.desc()
        rows = (await session.execute(query.order_by(order).limit(limit + 1))).all()
        page = rows[:limit]
        if after_id is None:
            page.reverse()
        events = []
        for row, name in page:
            event = message_event(row, name)
            del event["message"], event["type"]
            events.append(event)
        result = {"messages": events, "snapshot_id": snapshot_id, "has_more": len(rows) > limit,
                  "history_version": version}
        if channel in (None, "team_chat") and before_id is None and (after_id is None or include_completed):
            result["completed_agent_ids"] = list(await session.scalars(select(msg.agent_id).where(
                *visible, msg.id <= snapshot_id, msg.channel == "team_chat", msg.agent_id.is_not(None),
                msg.step_title == "Выполнение шага разработки").distinct().order_by(msg.agent_id)))
        return result
    messages = (await session.execute(query.order_by(msg.id))).all()
    logs = list(await session.scalars(select(TaskLog).where(
        TaskLog.project_id == project.id, TaskLog.is_ui_cleared.is_(False), history_visible(project, TaskLog)
    ).order_by(TaskLog.id)))
    return {"messages": [message_event(row, name) for row, name in messages], "task_logs": logs}


@router.post("/{project_id}/clear-view", status_code=204)
async def clear_view(project: OwnedProject, data: ClearView, session: Session):
    agent = await owned_agent(data.agent_id, project, session) if data.agent_id is not None else None
    for model in ((AgentMessage, TaskLog) if data.channel == "terminal" else (AgentMessage,)):
        filters = [model.project_id == project.id, model.is_ui_cleared.is_(False)]
        if model is AgentMessage:
            filters.append(model.channel == data.channel)
        if agent is not None:
            belongs_to_agent = model.agent_id == agent.id
            if model is AgentMessage and data.channel == "direct":
                belongs_to_agent = or_(belongs_to_agent, model.agent_id.is_(None) & (model.target_name == f"@{agent.name}"))
            filters.append(belongs_to_agent)
        await session.execute(update(model).where(*filters).values(is_ui_cleared=True))
    await session.commit()
    await manager.broadcast(project.id, {"type": "history_changed", "project_id": project.id})


@router.get("/{project_id}/commits")
async def project_commits(project: OwnedProject, session: Session):
    try:
        await ensure_project_workspace(project, session)
        return await project_git_history(project)
    except (ValueError, OSError, RuntimeError, TimeoutError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{project_id}/commits/{commit_hash}/rollback")
async def rollback_commit(project: OwnedProject, commit_hash: str, session: Session):
    try:
        await ensure_project_workspace(project, session)
        return await orchestrator.rollback_commit(project.id, commit_hash)
    except (ValueError, OSError, RuntimeError, TimeoutError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{project_id}/push", status_code=204)
async def push_project(project: OwnedProject, session: Session):
    try:
        await ensure_project_workspace(project, session)
        await orchestrator.push_project(project.id)
    except (ValueError, OSError, RuntimeError, TimeoutError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{project_id}/agents/{agent_id}/retry", status_code=202)
async def retry_agent(project: OwnedProject, agent: OwnedAgent):
    try:
        return {"status": await orchestrator.retry(project.id, agent.id)}
    except (ValueError, OSError, RuntimeError, TimeoutError) as exc:
        raise HTTPException(409, str(exc)) from exc


class ProjectAction(BaseModel):
    component_pause: str | None = Field(default=None, max_length=36)
    plan_digest: str | None = None
    agents_revision: int | None = None
    action: Literal["build_spec", "council", "regenerate_plan", "approve", "pause", "resume", "rollback",
                    "confirm_completion", "reopen_project"]
    spec_text: str | None = None
    spec_item_id: int | None = None
    start_planning: bool = False
    draft_version: int | None = Field(default=None, ge=0, lt=2**53)


class AgentQuestion(BaseModel):
    question: str = Field(min_length=1, max_length=32000)


class ChatMessage(AgentQuestion):
    request_id: UUID | None = None
    target_agent_ids: list[int] | None = Field(default=None, min_length=1, max_length=100)


class CouncilFeedback(BaseModel):
    target_agent_ids: list[int] | None = Field(default=None, min_length=1, max_length=100)
    feedback: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32000)]


class ApprovalDecision(BaseModel):
    approved: bool


class ToolPathRequest(BaseModel):
    tool: str = Field(pattern="^" + TOOL_NAME.pattern + "$", min_length=1, max_length=64)
    path: str = Field(min_length=1, max_length=4096)


_tool_path_lock = asyncio.Lock()


@router.post("/check-environment")
async def host_preflight(user: CurrentUser):
    return await asyncio.to_thread(
        environment_preflight, "REQUIRED_TOOLS: python, pytest, docker, curl, git, node, npm, dotnet, sqlcmd", await saved_tool_paths(),
    )


@router.post("/{project_id}/preflight")
@router.post("/{project_id}/check-environment")
async def project_preflight(project: OwnedProject, session: Session):
    paths = await saved_tool_paths()
    result = await asyncio.to_thread(environment_preflight, project_environment_plan(project), paths)
    recovery = (project.turn_state or {}).get("recovery") or {}
    if project.status in RESUMABLE_STATUSES:
        if recovery.get("pause_code") in {"provider_outcome_unknown", "recovery_uncertain"} or recovery.get("in_flight"):
            result["uncertain"] = True
    if getattr(project, "workspace_path", None) and project.status in RESUMABLE_STATUSES | {"awaiting_approval"}:
        try:
            receipt = await asyncio.to_thread(pending_publication, orchestrator.workspace(project))
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(409, "Не удалось проверить рабочую папку и журнал записи.") from exc
        if receipt:
            result.update(publication=receipt, ready=False)
    if project.status == "paused" and not result.get("uncertain") and not result.get("publication"):
        # Compatibility with saved Beta 2 projects predating the explicit marker.
        legacy_build = (recovery.get("pause_code") == "verification_not_run"
                        and "Сборка не разрешена" in (recovery.get("pause_reason") or ""))
        if autonomous_desktop(project) and diagnostic_files.paused_output(project):
            try:
                if await asyncio.to_thread(desktop_acceptance.diagnostic_resume, project, orchestrator.workspace(project)):
                    result["separate_output"] = diagnostic_files.paused_output(project)
            except (OSError, RuntimeError, ValueError) as exc:
                raise HTTPException(409, "Не удалось проверить состояние файлов проекта.") from exc
        if autonomous_desktop(project) and (recovery.get("awaiting_dotnet") or legacy_build
                                            or recovery.get("repeat_verification") or result.get("separate_output")
                                            or desktop_acceptance.resume_candidate(project)):
            result["automatic_verification"] = True
        elif recovery.get("awaiting_dotnet") or legacy_build:
            result["build_approval_required"] = True
    if project.status == "paused" and recovery.get("pause_code") == "tool_blocked" and not result.get("uncertain") and not result.get("publication"):
        result["component_pause"] = recovery.get("component_pause")
    if not any(tool["tool"] == "git" for tool in result["tools"]):
        git = await asyncio.to_thread(environment_preflight, "REQUIRED_TOOLS: git", paths)
        result["tools"].extend([{**tool, "optional": True} for tool in git["tools"]])
    configs = await project_agents(session, project.id)
    slots = await required_slots(session, project, configs)
    result["missing_slots"] = [slot["slot"] for slot in missing_slots(slots, configs)]
    if result["missing_slots"]:
        result["ready"] = False
    return result


def is_loopback_host(host: str | None) -> bool:
    if host is None:
        return False
    try:
        address = ip_address(host)
    except ValueError:
        return False
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback


def require_local_request(request):
    host = request.url.hostname
    if (request.client is None or not is_loopback_host(request.client.host)
            or (host != "localhost" and not is_loopback_host(host))):
        raise HTTPException(403, "Откройте Loomis на компьютере, где находится папка или инструмент.")


class PublicationReview(BaseModel):
    receipt: str = Field(pattern=r"^[0-9a-f]{32}$")


@router.post("/{project_id}/publication-reviewed")
async def publication_reviewed(project: OwnedProject, data: PublicationReview, request: Request, session: Session):
    require_local_request(request)
    async with orchestrator.runtime(project.id).execution_lock:
        await session.refresh(project)
        if project.deleted_at is not None or project.status not in RESUMABLE_STATUSES | {"awaiting_approval"}:
            raise HTTPException(409, "Состояние проекта изменилось.")
        try:
            await asyncio.to_thread(acknowledge_publication, orchestrator.workspace(project), data.receipt)
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(409, "Проверьте папку и состояние проекта ещё раз.") from exc
    return {"ok": True}


@router.post("/set-tool-path")
async def set_host_tool_path(data: ToolPathRequest, request: Request, session: Session, user: CurrentUser):
    require_local_request(request)
    if data.tool != "git":
        raise HTTPException(400, "Здесь можно указать путь к Git.")
    await persist_tool_path(data, session)
    return await host_preflight(user)


@router.post("/{project_id}/set-tool-path")
async def set_tool_path(project: OwnedProject, data: ToolPathRequest, request: Request, session: Session):
    require_local_request(request)
    if data.tool != "git" and data.tool not in required_environment_tools(project_environment_plan(project)):
        raise HTTPException(400, "Этот инструмент не указан в плане проекта.")
    await persist_tool_path(data, session)
    return await project_preflight(project, session)


async def persist_tool_path(data, session):
    binary = await asyncio.to_thread(resolve_selected_binary, data.tool, data.path)
    if binary is None:
        raise HTTPException(422, f"Не удалось найти CLI {data.tool} рядом с указанным путём.")
    async with _tool_path_lock:
        await session.merge(HostToolPath(tool=data.tool, path=str(binary)))
        await session.commit()
        HOST_TOOL_PATHS[data.tool] = str(binary)
        add_to_path((binary.parent,))


async def build_project_spec(project: Project, data: ProjectAction, session: AsyncSession, *, initiated_from_telegram: bool):
    runtime = orchestrator.runtime(project.id)
    if data.start_planning:
        await ensure_project_workspace(project, session)
    async with runtime.execution_lock:
        await require_draft(session, project)
        # Staging and final import use this same lock. A draft can have unimported files
        # even when its text version matches, e.g. after a lost upload acknowledgement.
        if pending := await pending_spec_files(session, project.id):
            message = "Завершите импорт материалов ТЗ или удалите их из очереди в Loomis."
            if initiated_from_telegram or not attachment_draft_enabled():
                raise HTTPException(409, message)
            raise HTTPException(409, {"code": "pending_spec_files", "message": message,
                                      "pending_files": pending})
        draft = await session.get(ProjectSpecDraft, project.id)
        current = spec_draft_view(draft)
        text = current["text"].strip()
        unfinished = current["edit"] or current["note"].strip()
        if initiated_from_telegram and (text or unfinished):
            raise HTTPException(409, "В Loomis есть незавершённый черновик ТЗ. Проверьте его на ПК.")
        # Older clients omit the version. Allow their inline brief only when it
        # cannot replace or skip a saved draft in a newer client.
        if data.draft_version is not None or text or unfinished:
            stale = data.draft_version is not None and current["version"] != data.draft_version
            if stale or unfinished or text != (data.spec_text or "").strip() or data.spec_item_id is not None:
                raise HTTPException(409, "ТЗ изменилось. Проверьте текущий черновик перед запуском.")
        if data.start_planning:
            _, configs = await orchestrator.load(project.id)
            selected = orchestrator.planning_agents(configs)

        if data.spec_text and data.spec_text.strip():
            try:
                text = SpecText(text=data.spec_text).text
            except ValidationError as exc:
                raise HTTPException(422, "Проверьте длину текста ТЗ.") from exc
            if data.spec_item_id is None:
                await append_spec_item(session, project, "Текст", text)
            else:
                item = await get_spec_text_item(data.spec_item_id, project, session)
                item.content = text
            await session.flush()
        has_items = await session.scalar(select(SpecItem.id).where(SpecItem.project_id == project.id).limit(1))
        if has_items is None and not (project.spec_content or "").strip():
            raise HTTPException(409, "Добавьте хотя бы один материал в ТЗ.")
        if has_items is not None:
            await build_spec(session, project)
        project.status = "planning"
        if draft and not draft.content["note"] and not draft.content["edit"] and (
                draft.content["text"].strip() == (data.spec_text or "").strip()):
            draft.content = {"text": "", "note": "", "edit": None}
            draft.version += 1
        await session.commit()
        if data.start_planning:
            return {"status": await orchestrator.start_plan(
                project, runtime, selected, initiated_from_telegram=initiated_from_telegram,
            )}
        await manager.publish_status(project.id, project.status)
    return {"status": project.status}


@router.post("/{project_id}/actions")
async def project_action(project: OwnedProject, data: ProjectAction, session: Session):
    try:
        if data.action == "build_spec":
            return await build_project_spec(project, data, session, initiated_from_telegram=False)
        if data.action == "approve" and (
            project.status != "awaiting_approval" or not data.plan_digest
            or data.plan_digest != project.plan_digest or data.agents_revision != project.agents_revision
        ):
            raise PlanConflict()
        if data.action == "resume" and project.status not in RESUMABLE_STATUSES:
            raise HTTPException(409, "Проект уже продолжен или ещё не был остановлен.")
        if data.action in WORKSPACE_ACTIONS or (data.action == "pause" and project.status == "council"):
            await ensure_project_workspace(project, session)
        version = data.model_dump(include={"plan_digest", "agents_revision"}) if data.action == "approve" else {}
        if data.component_pause is not None:
            version["component_pause"] = data.component_pause
        project_id = project.id
        if data.action == "confirm_completion":
            await session.close()
        return {"status": await orchestrator.action(project_id, data.action, initiated_from_telegram=False, **version)}
    except PlanConflict as exc:
        await session.refresh(project)
        raise HTTPException(409, {"message": str(exc), "status": project.status,
                                  "plan_content": project.plan_content, "plan_digest": project.plan_digest,
                                  "agents_revision": project.agents_revision}) from exc
    except (ValueError, OSError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{project_id}/agents/{agent_id}/question")
async def agent_question(project: OwnedProject, agent: OwnedAgent, data: ChatMessage):
    try:
        if data.target_agent_ids is not None:
            return {"responses": await orchestrator.chat(project.id, data.question, data.target_agent_ids, initiated_from_telegram=False)}
        return await orchestrator.question(project.id, agent.id, data.question, initiated_from_telegram=False)
    except (ValueError, OSError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{project_id}/council/feedback")
async def council_feedback(project: OwnedProject, data: CouncilFeedback):
    try:
        responses = await orchestrator.chat(project.id, data.feedback, initiated_from_telegram=False, plan_feedback=True)
        updated, _ = await orchestrator.load(project.id)
        return {"status": updated.status, "responses": responses}
    except (ValueError, OSError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/{project_id}/approvals")
async def project_approvals(project: OwnedProject):
    return await orchestrator.pending_approvals(project.id, project)


@router.post("/{project_id}/approvals/{key}")
async def command_approval(project: OwnedProject, key: str, data: ApprovalDecision):
    try:
        orchestrator.decide(project, key, data.approved)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"approved": data.approved}


class PresetConfig(BaseModel):
    model: ProjectName
    base_url: str | None = None
    api_key: str | None = None
    command_template: str | None = None
    question_command: str | None = None
    supports_tools: bool | None = None


class PresetCreate(BaseModel):
    agent_role_type: AgentRole = "conversational"
    name: AgentName
    adapter_type: ProviderName
    config_json: PresetConfig

    def agent_settings(self):
        if self.agent_role_type == "image_gen" and self.adapter_type.lower() in CLI_PROVIDERS:
            invalid_agent_field("agent_role_type", "Генератор изображений требует подключение к API.")
        config = self.config_json.model_dump(exclude_none=True)
        if self.adapter_type.lower() in CLI_PROVIDERS:
            if command := config.pop("command_template", None):
                config["command"] = command
            elif self.adapter_type.lower() == "codex":
                config["command"] = "codex exec --json --sandbox workspace-write -"
        return validate_agent_settings(self.adapter_type, config, self.config_json.model)


class PresetPatch(BaseModel):
    agent_role_type: AgentRole | None = None
    name: AgentName | None = None
    adapter_type: ProviderName | None = None
    config_json: dict | None = None


class SavedPresetConfig(PresetConfig):
    # Only a server-side probe may set this. Never accept it from the editor.
    tool_check: str | None = None


class PresetView(PresetCreate):
    model_config = ConfigDict(from_attributes=True)

    config_json: SavedPresetConfig
    id: int
    owner_id: int
    created_at: datetime
    total_tokens_used: int

    @field_serializer("created_at", when_used="json")
    def serialize_created_at(self, value: datetime) -> str:
        # SQLite returns UTC timestamps without timezone information.
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()

    @field_serializer("config_json")
    def public_config(self, config: PresetConfig):
        return {
            **config.model_dump(exclude={"api_key"}, exclude_none=True),
            "has_api_key": bool(clean_api_key(config.api_key)),
        }

    @computed_field
    @property
    def model_key(self) -> str:
        return model_key(self.adapter_type, self.config_json.model, self.config_json.model_dump())


class LeaderboardEntry(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    model_key: str
    model_name: str
    success_count: int
    error_count: int
    avg_latency_ms: float
    reliability_score: float
    updated_at: datetime


@hub_router.get("/leaderboard", response_model=list[LeaderboardEntry])
async def get_leaderboard(session: Session, user: CurrentUser):
    row = ModelLeaderboard
    return list(await session.scalars(select(row).order_by(
        row.reliability_score.desc(), (row.success_count == 0), row.avg_latency_ms, row.model_key,
    )))


@hub_router.get("/models", response_model=list[PresetView])
async def list_presets(session: Session, user: CurrentUser):
    return list(await session.scalars(select(UserModelPreset).where(
        UserModelPreset.owner_id == user.id
    ).order_by(UserModelPreset.id)))


async def validate_preset_connection(data: PresetCreate) -> None:
    settings = data.agent_settings()
    if data.agent_role_type != "image_gen":
        return
    try:
        async with asyncio.timeout(90):
            with TemporaryDirectory() as directory:
                agent = ApiAgent.from_config(data.config_json.model, settings, provider=data.adapter_type,
                                             workspace_path=Path(directory))
                await agent.generate_image("Minimal black circle on a plain white background.", "test.png", retry=False)
    except (ValueError, RuntimeError, OSError) as exc:
        if unsupported_image_response(exc):
            raise HTTPException(422, IMAGE_MODEL_UNSUPPORTED) from None
        if isinstance(exc, ProviderHTTPError):
            raise HTTPException(502, str(exc)) from exc
        raise HTTPException(502, IMAGE_MODEL_CHECK_FAILED) from None


@hub_router.post("/models", response_model=PresetView, status_code=201)
async def create_preset(data: PresetCreate, session: Session, user: CurrentUser):
    await validate_preset_connection(data)
    preset = UserModelPreset(owner_id=user.id, **data.model_dump(exclude={"config_json": {"supports_tools"}}))
    session.add(preset)
    await session.commit()
    return preset


@hub_router.patch("/models/{preset_id}", response_model=PresetView)
async def edit_preset(preset_id: int, data: PresetPatch, session: Session, user: CurrentUser):
    preset = await session.scalar(select(UserModelPreset).where(
        UserModelPreset.owner_id == user.id, UserModelPreset.id == preset_id
    ).with_for_update())
    if preset is None:
        raise HTTPException(404, "Пресет не найден.")
    try:
        candidate = PresetCreate(
            name=data.name or preset.name,
            agent_role_type=data.agent_role_type or preset.agent_role_type,
            adapter_type=data.adapter_type or preset.adapter_type,
            config_json={**preset.config_json, **(data.config_json or {})},
        )
    except ValidationError as exc:
        raise HTTPException(422, exc.errors(include_context=False, include_input=False)) from exc
    await validate_preset_connection(candidate)
    config = candidate.config_json.model_dump(exclude={"supports_tools"})
    if (candidate.adapter_type == preset.adapter_type and candidate.agent_role_type == preset.agent_role_type
            and all(config.get(k) == preset.config_json.get(k) for k in ("base_url", "model", "api_key"))):
        for field in ("tool_check", "supports_tools"):
            if field in preset.config_json:
                config[field] = preset.config_json[field]
    preset.name = candidate.name
    preset.agent_role_type = candidate.agent_role_type
    preset.adapter_type = candidate.adapter_type
    preset.config_json = config
    await session.commit()
    return preset


async def save_tool_check(session, preset, agent):
    mode = agent.settings.get("tool_check")
    if mode not in ("native", "json", "unconfirmed"):
        return False
    # A network response may arrive after the user edited the model or its key.
    snapshot = (model_identity(preset), preset.adapter_type, preset.agent_role_type, preset.config_json)
    current = await session.scalar(select(UserModelPreset).where(
        UserModelPreset.id == preset.id, UserModelPreset.owner_id == preset.owner_id
    ).with_for_update().execution_options(populate_existing=True))
    if current is None or snapshot != (model_identity(current), current.adapter_type, current.agent_role_type, current.config_json):
        return False
    current.config_json = {**current.config_json, "tool_check": mode, "supports_tools": mode in ("native", "json")}
    return True


@hub_router.post("/models/{preset_id}/check-tools", response_model=PresetView)
async def check_preset_tools(preset_id: int, session: Session, user: CurrentUser):
    preset = await session.scalar(select(UserModelPreset).where(
        UserModelPreset.owner_id == user.id, UserModelPreset.id == preset_id
    ))
    if preset is None:
        raise HTTPException(404, "Пресет не найден.")
    if preset.agent_role_type == "image_gen" or preset.adapter_type.lower() in CLI_PROVIDERS:
        raise HTTPException(422, "Проверка инструментов доступна для текстовых моделей API.")
    view = PresetView.model_validate(preset)
    agent = AgentConfig(name=view.name, provider=view.adapter_type, model=view.config_json.model,
                        settings=view.agent_settings(), preset_id=preset_id, agent_role_type=view.agent_role_type)
    tokens = await test_config(None, agent)
    await count_tokens(session, user.id, agent, tokens)
    saved = await save_tool_check(session, preset, agent)
    await session.commit()
    if not saved:
        raise HTTPException(409, "Настройки модели изменились. Повторите проверку.")
    return preset


@hub_router.delete("/models/{preset_id}", status_code=204)
async def delete_preset(preset_id: int, user: CurrentUser):
    try:
        await hub_chat.reset(user.id, preset_id, remove_preset=True)
    except HubChatError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


class ModelGroupInput(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    model_ids: list[int] = Field(min_length=1, max_length=100)


class ModelGroupMember(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str


class ModelGroupView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    models: list[ModelGroupMember]


@hub_router.get("/presets", response_model=list[ModelGroupView])
async def list_model_groups(session: Session, user: CurrentUser):
    return list(await session.scalars(select(ModelGroup).where(
        ModelGroup.owner_id == user.id,
    ).order_by(ModelGroup.id)))


async def save_model_group(group: ModelGroup, data: ModelGroupInput, session: AsyncSession):
    ids = set(data.model_ids)
    models = list(await session.scalars(select(UserModelPreset).where(
        UserModelPreset.id.in_(ids), UserModelPreset.owner_id == group.owner_id,
    ).order_by(UserModelPreset.id)))
    if len(models) != len(ids):
        raise HTTPException(422, "Одна или несколько моделей не найдены.")
    group.name = data.name
    group.models = models
    session.add(group)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(409, "Состав пресета изменился. Повторите попытку.") from exc
    return group


@hub_router.post("/presets", response_model=ModelGroupView, status_code=201)
async def create_model_group(data: ModelGroupInput, session: Session, user: CurrentUser):
    return await save_model_group(ModelGroup(owner_id=user.id), data, session)


@hub_router.patch("/presets/{group_id}", response_model=ModelGroupView)
async def edit_model_group(group_id: int, data: ModelGroupInput, session: Session, user: CurrentUser):
    result = await session.execute(update(ModelGroup).where(
        ModelGroup.id == group_id, ModelGroup.owner_id == user.id,
    ).values(name=data.name))
    if not result.rowcount:
        raise HTTPException(404, "Пресет не найден.")
    group = await session.get(ModelGroup, group_id)
    return await save_model_group(group, data, session)


@hub_router.delete("/presets/{group_id}", status_code=204)
async def delete_model_group(group_id: int, session: Session, user: CurrentUser):
    result = await session.execute(delete(ModelGroup).where(
        ModelGroup.id == group_id, ModelGroup.owner_id == user.id,
    ))
    if not result.rowcount:
        raise HTTPException(404, "Пресет не найден.")
    await session.commit()


class HubImport(BaseModel):
    preset_ids: list[int] = Field(min_length=1, max_length=100)
    slot: int | None = Field(default=None, ge=1, strict=True)


class SlotModel(BaseModel):
    id: int
    name: str


class OpenTeamSlot(TeamSlot):
    models: list[SlotModel]


class TeamRecoveryView(BaseModel):
    locked: bool
    slots: list[OpenTeamSlot]


@router.get("/{project_id}/team-recovery", response_model=TeamRecoveryView)
async def team_recovery(project: OwnedProject, session: Session):
    if not roster_locked(project):
        return TeamRecoveryView(locked=False, slots=[])
    configs = await project_agents(session, project.id)
    slots = missing_slots(await required_slots(session, project, configs), configs)
    if not slots:
        return TeamRecoveryView(locked=True, slots=[])
    presets = await session.scalars(select(UserModelPreset).where(
        UserModelPreset.owner_id == project.owner_id,
    ).order_by(UserModelPreset.name, UserModelPreset.id))
    models = list(presets)
    return TeamRecoveryView(locked=True, slots=[
        OpenTeamSlot(**slot, models=[SlotModel(id=preset.id, name=preset.name)
                                    for preset in models if compatible(slot, preset)])
        for slot in slots
    ])


@router.post("/{project_id}/agents/from-hub", response_model=list[AgentView], status_code=201)
async def import_presets(data: HubImport, project: OwnedProject, session: Session):
    runtime = orchestrator.runtime(project.id)
    async with runtime.execution_lock:
        await require_agent_changes(project, session, slot_import=data.slot is not None)
        slot = None
        configs = await project_agents(session, project.id)
        if data.slot is not None:
            if not roster_locked(project) or len(data.preset_ids) != 1:
                raise HTTPException(422, "Для восстановления слота выберите одну модель из Model Hub.")
            slots = await required_slots(session, project, configs)
            slot = next((item for item in missing_slots(slots, configs) if item["slot"] == data.slot), None)
            if slot is None:
                raise HTTPException(409, "Этот слот команды недоступен.")
        ids = list(dict.fromkeys(data.preset_ids))
        presets = {row.id: row for row in await session.scalars(select(UserModelPreset).where(
            UserModelPreset.owner_id == project.owner_id, UserModelPreset.id.in_(ids)
        ))}
        if len(presets) != len(ids):
            raise HTTPException(404, "Один или несколько пресетов не найдены.")
        agents = []
        names = {agent.name for agent in configs}
        for preset_id in ids:
            raw = presets[preset_id]
            if slot and not compatible(slot, raw):
                raise HTTPException(422, "Модель не соответствует категории или требованиям слота.")
            preset = PresetView.model_validate(raw)
            name = preset.name
            if slot:
                base = name.replace("|", "-")
                name = base
                index = 2
                reserved = {item.get("current_name") or item["original_name"]
                            for item in slots if item["slot"] != data.slot}
                while name in names or name in reserved:
                    suffix = f" ({index})"
                    name = base[:100 - len(suffix)] + suffix
                    index += 1
            elif name in names:
                raise HTTPException(409, f"Агент {name} уже существует.")
            names.add(name)
            agents.append(AgentConfig(
                project_id=project.id, name=name, provider=preset.adapter_type,
                model=preset.config_json.model, settings=preset.agent_settings(), preset_id=preset_id,
                agent_role_type=preset.agent_role_type,
            ))
        for agent in agents:
            agent.total_tokens_used = await test_config(project.id, agent)
            agent.tested_at = utc_now()
        stale = False
        for agent in agents:
            await count_tokens(session, project.owner_id, agent, agent.total_tokens_used)
            if agent.settings.get("tool_check") and not await save_tool_check(session, presets[agent.preset_id], agent):
                stale = True
        if stale:
            await session.commit()
            raise HTTPException(409, "Настройки модели изменились. Повторите проверку.")
        for agent in agents:
            if (slot and slot["requires_tools"] and agent.provider.lower() not in CLI_PROVIDERS
                    and agent.settings.get("tool_check") not in ("native", "json")):
                # Account for the probe without changing the roster or its plan.
                await session.commit()
                raise HTTPException(422, "Вызов инструментов не подтверждён. Проверьте модель в «Моделях» или выберите другую.")
        session.add_all(agents)
        invalidate = slot is None and (project.team_editable or project.status == "awaiting_approval")
        if slot:
            if not project.plan_content and (plan := await legacy_plan(project)):
                if project.approved_plan_digest == sha256(plan.encode("utf-8")).hexdigest():
                    project.plan_content = plan
            previous_digest = project.approved_plan_digest
            try:
                await session.flush()
            except IntegrityError:
                await session.rollback()
                raise HTTPException(409, "Не удалось сохранить агента. Проверьте имя и проект.") from None
            replace_slot(project, slots, slot, agents[0])
            if previous_digest and previous_digest != project.approved_plan_digest:
                checkpoints = await session.scalars(select(CommitState).where(
                    CommitState.project_id == project.id,
                    CommitState.state["approved_plan_digest"].as_string() == previous_digest,
                ))
                for checkpoint in checkpoints:
                    checkpoint.state = {**checkpoint.state, "plan_digest": project.plan_digest,
                                        "approved_plan_digest": project.approved_plan_digest}
            if project.approved_plan_digest:
                await capture_session(project)
        if invalidate:
            orchestrator.invalidate_plan(project)
        await save_agent(session)
        if slot:
            runtime.restored = False
            runtime.restore(project)
            await orchestrator.write_progress(project)
        if invalidate:
            await orchestrator.plan_invalidated(project)
        for agent in agents:
            await orchestrator.publish_traffic(agent)
    return agents


@router.get("/{project_id}/review-files")
async def project_review_files(project: OwnedProject):
    workspace = Path(project.workspace_path or default_workspace(project))
    bridge = GitBridge(workspace, project.id)
    if not (workspace / ".git").exists():
        return []
    try:
        paths = await bridge.git("ls-files", "-z", "-t", "--cached", "--others", "--exclude-standard")
    except (OSError, RuntimeError, TimeoutError) as exc:
        raise HTTPException(409, "Не удалось получить список файлов проекта.") from exc
    names = (entry[2:] for entry in paths.split("\0"))
    return sorted({name for name in names
                   if name and name not in PROJECT_METADATA and (workspace / name).is_file()})


@router.get("/{project_id}/stats")
async def project_stats(project: OwnedProject, session: Session):
    stats = await project_statistics(project, session)
    state = project.turn_state or {}
    if project.status == "completed" and state.get("verification_status") == "passed":
        for check in state.get("verification_results") or []:
            path = check.get("release_dir")
            if (check.get("evidence") == "dotnet_release" and check.get("status") == "passed"
                    and isinstance(path, str) and re.fullmatch(r"\.loomis/builds/[0-9a-f]{12}", path)):
                stats["release_dir"] = path
                if any(r.get("local_acceptance") for r in state["verification_results"]):
                    stats["local_acceptance"] = True
                break
    return stats


class GuidanceCreate(BaseModel):
    request_id: UUID
    scope: UUID
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1,
                                          max_length=guidance.MAX_GUIDANCE_TEXT)]


@router.get("/{project_id}/guidance")
async def project_guidance_history(project: OwnedProject, session: Session):
    rows = list(await session.scalars(select(ProjectGuidance).where(
        ProjectGuidance.project_id == project.id,
    ).order_by(ProjectGuidance.id.desc()).limit(20)))
    return {"scope": guidance.scope_of(project) if project.status in guidance.ACCEPTING_GUIDANCE else None,
            "items": [guidance.guidance_view(row, project) for row in reversed(rows)]}


@router.post("/{project_id}/guidance")
async def project_guidance_submit(project: OwnedProject, data: GuidanceCreate, session: Session):
    project_id, request_id, scope = project.id, str(data.request_id), str(data.scope)
    query = select(ProjectGuidance).where(
        ProjectGuidance.project_id == project_id, ProjectGuidance.request_id == request_id,
    )
    row = await session.scalar(query)
    if row is None:
        if project.status not in guidance.ACCEPTING_GUIDANCE or guidance.scope_of(project) != scope:
            raise HTTPException(409, "Запуск изменился или завершился. Уточнение не отправлено.")
        row = ProjectGuidance(project_id=project_id, request_id=request_id, scope=scope, text=data.text)
        session.add(row)
        try:
            # No task creation, queue mutation or model call. Retrying the same ID only looks up the note.
            await session.commit()
        except IntegrityError:
            await session.rollback()
            row = await session.scalar(query)
            if row is None:
                raise
            project = await session.get(Project, project_id)
        else:
            await manager.broadcast(project_id, {"type": "guidance_changed", "project_id": project_id})
    if row.text != data.text or row.scope != scope:
        raise HTTPException(409, "Этот идентификатор уже использован для другого сообщения.")
    # The next step can accept the note between the commit and the event.
    await session.refresh(row)
    await session.refresh(project)
    return guidance.guidance_view(row, project)


class DraftAttachment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, Field(min_length=1, max_length=500)]
    size: Annotated[int, Field(strict=True, ge=1, le=MAX_MEDIA_BYTES)]
    sha256: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


class DraftDelivery(BaseModel):
    clarification: Literal[True] | None = None
    request_id: UUID
    question: Annotated[str, StringConstraints(strip_whitespace=True, max_length=32000)]
    clear_on_complete: bool = True
    attachment: DraftAttachment | None = None
    skip_requested: Literal[True] | None = None

    @model_validator(mode="after")
    def require_message(self):
        if self.clarification and (self.attachment or self.clear_on_complete):
            raise ValueError("Уточнение отправляется отдельно от черновика правок.")
        if self.skip_requested and self.attachment is None:
            raise ValueError("Отказ от отправки относится только к вложению.")
        if not self.question and self.attachment is None:
            raise ValueError("Введите сообщение или прикрепите файл.")
        return self


class ChatDraftUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Annotated[int, Field(strict=True, ge=0, le=9007199254740990)]
    text: Annotated[str, Field(max_length=32000)]
    delivery: DraftDelivery | None = None


def chat_draft_view(draft):
    if draft is None:
        return {"version": 0, "text": "", "delivery": None}
    return {"version": draft.version, "text": draft.text, "delivery": draft.delivery}


@router.get("/{project_id}/chat/draft")
async def read_chat_draft(project: OwnedProject, session: Session, response: Response):
    response.headers["Cache-Control"] = "no-store"
    has_deferred = await session.scalar(select(DeferredProjectChatReceipt.id).where(
        DeferredProjectChatReceipt.project_id == project.id,
    ).limit(1)) is not None
    view = chat_draft_view(await session.get(ProjectChatDraft, project.id))
    if attachment_draft_enabled():
        view["local_attachment_outbox"] = True
        pending_files = await session.execute(select(
            ProjectComposerFile.request_id, ProjectComposerFile.name, ProjectComposerFile.size, ProjectComposerFile.sha256,
        ).where(ProjectComposerFile.project_id == project.id, ProjectComposerFile.expires_at > utc_now()
                ).order_by(ProjectComposerFile.expires_at, ProjectComposerFile.request_id).limit(5))
        view["composer_files"] = [queued_file_meta(row) for row in pending_files]
    if has_deferred:
        view["has_deferred"] = True
    return view


def attachment_draft_enabled():
    # Embedded mode may still be configured with a remote database. Only stage files
    # when the actual database is a SQLite file inside the local desktop data folder.
    url = db_engine.url
    if (os.environ.get("LOOMIS_DESKTOP_EMBEDDED") != "1" or url.get_backend_name() != "sqlite"
            or not url.database or url.database.startswith((":memory:", "file:", "//", "\\")) or url.query):
        return False
    try:
        path = Path(url.database).resolve()
        return not path.as_posix().startswith("//") and path.is_relative_to(DATA_ROOT.resolve())
    except (OSError, RuntimeError):
        return False


def check_attachment_draft_enabled():
    if not attachment_draft_enabled():
        raise HTTPException(404)


def queued_file_meta(row):
    return {"id": row.request_id, "name": row.name, "size": row.size, "sha256": row.sha256}


@router.put("/{project_id}/chat/draft/files/{request_id}")
async def cache_composer_file(request: Request, project: OwnedProject, request_id: UUID, session: Session):
    """Keep local, unsubmitted bytes separate from deliveries. No dispatch or provider parsing."""
    check_attachment_draft_enabled()
    async with request.form(max_files=1, max_fields=0) as form:
        upload = form.get("file")
        if not isinstance(upload, UploadFile) or not upload.filename or len(upload.filename) > 500:
            raise HTTPException(422, "Проверьте имя файла.")
        contents = await upload.read(MAX_MEDIA_BYTES + 1)
        if not contents or len(contents) > MAX_MEDIA_BYTES:
            raise HTTPException(422, "Проверьте размер файла.")
        name = upload.filename
    key = project.id, str(request_id)
    digest = sha256(contents).hexdigest()
    async with orchestrator.runtime(project.id).execution_lock:
        # A running desktop can outlive the retention period. Expired rows must
        # neither occupy the five slots nor acknowledge a retry as recoverable.
        await session.execute(delete(ProjectComposerFile).where(
            ProjectComposerFile.project_id == project.id, ProjectComposerFile.expires_at <= utc_now()))
        row = await session.get(ProjectComposerFile, key)
        if row:
            if row.name == name and row.sha256 == digest:
                return queued_file_meta(row)
            raise HTTPException(409, "Файл черновика уже изменён.")
        sent = await session.get(ProjectChatDraft, project.id)
        if ((sent and (sent.delivery or {}).get("request_id") == key[1])
                or await session.get(ProjectChatReceipt, key)):
            raise HTTPException(409, "Этот файл уже передан на отправку.")
        count = await session.scalar(select(func.count()).select_from(ProjectComposerFile).where(
            ProjectComposerFile.project_id == project.id))
        if count >= 5:
            raise HTTPException(409, "Можно восстановить до пяти вложений одного проекта.")
        row = ProjectComposerFile(project_id=key[0], request_id=key[1], name=name, size=len(contents),
                                  sha256=digest, data=contents, expires_at=utc_now() + timedelta(days=7))
        session.add(row)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise HTTPException(409, "Вложение изменено.") from None
        return queued_file_meta(row)


@router.get("/{project_id}/chat/draft/files/{request_id}")
async def read_composer_file(project: OwnedProject, request_id: UUID, session: Session):
    check_attachment_draft_enabled()
    row = await session.scalar(select(ProjectComposerFile).where(
        ProjectComposerFile.project_id == project.id, ProjectComposerFile.request_id == str(request_id),
        ProjectComposerFile.expires_at > utc_now()))
    if row is None:
        raise HTTPException(404)
    return Response(row.data, media_type="application/octet-stream", headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Content-Disposition": "attachment",
    })


@router.delete("/{project_id}/chat/draft/files/{request_id}", status_code=204)
async def drop_composer_file(project: OwnedProject, request_id: UUID, session: Session):
    check_attachment_draft_enabled()
    await session.execute(delete(ProjectComposerFile).where(
        ProjectComposerFile.project_id == project.id, ProjectComposerFile.request_id == str(request_id)))
    await session.commit()


async def finish_chat_draft(session, project_id, delivery, contents):
    if contents is not None:
        # Atomic transition from unsent draft to the existing, idempotent outgoing receipt.
        await session.execute(delete(ProjectComposerFile).where(
            ProjectComposerFile.project_id == project_id, ProjectComposerFile.request_id == str(delivery.request_id),
            ProjectComposerFile.sha256 == delivery.attachment.sha256))
        await session.execute(delete(ProjectChatAttachmentDraft).where(
            ProjectChatAttachmentDraft.project_id == project_id,
        ))
        session.add(ProjectChatAttachmentDraft(
            project_id=project_id, request_id=str(delivery.request_id), sha256=delivery.attachment.sha256,
            data=contents, expires_at=utc_now() + timedelta(days=7),
        ))
    else:
        cleanup = delete(ProjectChatAttachmentDraft).where(ProjectChatAttachmentDraft.project_id == project_id)
        if delivery is not None and delivery.attachment is not None:
            cleanup = cleanup.where(or_(
                ProjectChatAttachmentDraft.request_id != str(delivery.request_id),
                ProjectChatAttachmentDraft.sha256 != delivery.attachment.sha256,
            ))
        await session.execute(cleanup)
    await session.commit()


async def save_chat_draft_values(project_id, data, session, contents=None):
    if data.delivery is not None and await session.scalar(select(DeferredProjectChatReceipt.id).where(
        DeferredProjectChatReceipt.project_id == project_id,
        DeferredProjectChatReceipt.request_id == str(data.delivery.request_id),
    )) is not None:
        raise HTTPException(409, "Проверка этого запроса уже отложена.")
    values = {"text": data.text, "delivery": data.delivery.model_dump(mode="json", exclude_none=True) if data.delivery else None}
    draft = await session.get(ProjectChatDraft, project_id)
    previous = (draft.delivery or {}) if draft is not None else {}
    new_delivery = values["delivery"]
    if (new_delivery is not None and previous.get("skip_requested") is True
            and new_delivery["request_id"] == previous.get("request_id")):
        if new_delivery.get("attachment") != previous.get("attachment"):
            raise HTTPException(409, "Нельзя заменить файл с сохранённым отказом от отправки.")
        # An older UI can still save the caption but cannot erase the decision
        # for the same outgoing request by omitting the new field.
        new_delivery["skip_requested"] = True
    if draft is None and data.version == 0:
        session.add(ProjectChatDraft(project_id=project_id, version=1, **values))
        try:
            # Insert the parent first; a failed write must not leave the draft or bytes partially saved.
            await session.flush()
            await finish_chat_draft(session, project_id, data.delivery, contents)
        except IntegrityError:
            await session.rollback()
            draft = await session.get(ProjectChatDraft, project_id)
        else:
            return {"version": 1, **values}
    elif draft is not None and draft.version == data.version:
        changed = await session.execute(update(ProjectChatDraft).where(
            ProjectChatDraft.project_id == project_id, ProjectChatDraft.version == data.version,
        ).values(version=data.version + 1, **values))
        if changed.rowcount == 1:
            await finish_chat_draft(session, project_id, data.delivery, contents)
            return {"version": data.version + 1, **values}
        await session.rollback()
        draft = await session.get(ProjectChatDraft, project_id)
    # A PUT whose acknowledgement was lost can be repeated without a new draft.
    if draft is not None and draft.text == values["text"] and draft.delivery == values["delivery"]:
        if contents is not None:
            attachment = await session.get(ProjectChatAttachmentDraft, project_id)
            if (attachment is None or attachment.request_id != str(data.delivery.request_id)
                    or attachment.sha256 != data.delivery.attachment.sha256 or attachment.data != contents):
                raise HTTPException(409, "Не удалось подтвердить сохранение файла. Проверьте его отправку.")
        return chat_draft_view(draft)
    raise HTTPException(409, "Черновик изменён в другом окне. Его версия не перезаписана.")


@router.put("/{project_id}/chat/draft")
async def save_chat_draft(project: OwnedProject, data: ChatDraftUpdate, session: Session, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await save_chat_draft_values(project.id, data, session)


@router.put("/{project_id}/chat/draft/attachment")
async def stage_chat_attachment(request: Request, project: OwnedProject, session: Session, response: Response):
    check_attachment_draft_enabled()
    response.headers["Cache-Control"] = "no-store"
    async with request.form(max_files=1, max_fields=1) as form:
        upload, raw = form.get("file"), form.get("draft")
        if not isinstance(upload, UploadFile) or not upload.filename or not isinstance(raw, str):
            raise HTTPException(422, "Передайте черновик и исходный файл.")
        try:
            data = ChatDraftUpdate.model_validate_json(raw)
            attachment = data.delivery.attachment if data.delivery else None
            contents = await upload.read(MAX_MEDIA_BYTES + 1)
            media = make_media(project.id, upload.filename, contents)
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, "Проверьте размер и формат файла черновика.") from exc
        if (attachment is None or attachment.name != media.filename or attachment.size != len(contents)
                or attachment.sha256 != sha256(contents).hexdigest()):
            raise HTTPException(422, "Файл не совпадает с сохранённым вложением.")
    return await save_chat_draft_values(project.id, data, session, contents)


@router.get("/{project_id}/chat/draft/attachment/{request_id}")
async def read_chat_attachment(project: OwnedProject, request_id: UUID, session: Session):
    check_attachment_draft_enabled()
    draft = await session.get(ProjectChatDraft, project.id)
    metadata = draft.delivery if draft is not None else None
    if not metadata or metadata.get("request_id") != str(request_id) or not metadata.get("attachment"):
        raise HTTPException(404)
    attachment = await session.scalar(select(ProjectChatAttachmentDraft).where(
        ProjectChatAttachmentDraft.project_id == project.id,
        ProjectChatAttachmentDraft.request_id == str(request_id),
        ProjectChatAttachmentDraft.sha256 == metadata["attachment"]["sha256"],
        ProjectChatAttachmentDraft.expires_at > utc_now(),
    ))
    if attachment is None:
        raise HTTPException(404)
    return Response(attachment.data, media_type="application/octet-stream", headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Content-Disposition": "attachment",
    })


def chat_receipt_view(receipt):
    return {"receipt_state": receipt.state, **(receipt.result or {})}


@router.get("/{project_id}/chat/receipts/{request_id}")
async def project_chat_receipt(project: OwnedProject, request_id: UUID, session: Session, response: Response):
    response.headers["Cache-Control"] = "no-store"
    receipt = await session.get(ProjectChatReceipt, (project.id, str(request_id)))
    if receipt is None:
        return {"receipt_state": "not_found"}
    result = chat_receipt_view(receipt)
    if await session.scalar(select(DeferredProjectChatReceipt.id).where(
        DeferredProjectChatReceipt.project_id == project.id,
        DeferredProjectChatReceipt.request_id == str(request_id),
    )) is not None:
        result["deferred"] = True
    return result


class DeferChatDelivery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Annotated[int, Field(strict=True, ge=0, le=9007199254740990)]


@router.post("/{project_id}/chat/receipts/{request_id}/defer")
async def defer_chat_delivery(project: OwnedProject, request_id: UUID, data: DeferChatDelivery,
                              session: Session, response: Response):
    response.headers["Cache-Control"] = "no-store"
    project_id, rid = project.id, str(request_id)
    marker_query = select(DeferredProjectChatReceipt).where(
        DeferredProjectChatReceipt.project_id == project_id, DeferredProjectChatReceipt.request_id == rid,
    )
    existing = await session.scalar(marker_query)
    if existing is not None:
        return {"deferred": True, "draft": chat_draft_view(await session.get(ProjectChatDraft, project_id))}

    receipt = await session.get(ProjectChatReceipt, (project_id, rid))
    if receipt is None or receipt.state not in {"pending", "uncertain"}:
        raise HTTPException(409, "Проверьте состояние запроса перед тем, как отложить проверку.")
    draft = await session.get(ProjectChatDraft, project_id)
    if not draft or draft.version != data.version or (draft.delivery or {}).get("request_id") != rid:
        if await session.scalar(marker_query) is not None:
            current = await session.get(ProjectChatDraft, project_id, populate_existing=True)
            return {"deferred": True, "draft": chat_draft_view(current)}
        raise HTTPException(409, "Черновик изменён в другом окне. Его версия не перезаписана.")

    delivery = DraftDelivery.model_validate(draft.delivery)
    # Keep the original in the deferred list, not in the send box where Enter could replay it.
    text = "" if delivery.clear_on_complete and draft.text.strip() == delivery.question else draft.text
    changed = await session.execute(update(ProjectChatDraft).where(
        ProjectChatDraft.project_id == project_id, ProjectChatDraft.version == data.version,
    ).values(version=data.version + 1, text=text, delivery=None))
    if changed.rowcount != 1:
        await session.rollback()
        if await session.scalar(marker_query) is not None:
            return {"deferred": True, "draft": chat_draft_view(await session.get(ProjectChatDraft, project_id))}
        raise HTTPException(409, "Черновик изменён в другом окне. Его версия не перезаписана.")

    session.add(DeferredProjectChatReceipt(project_id=project_id, request_id=rid, question=delivery.question,
                                          filename=delivery.attachment.name if delivery.attachment else None))
    # Clear the binary outbox within this same transaction. The original model claim is untouched.
    await finish_chat_draft(session, project_id, None, None)
    return {"deferred": True, "draft": {"version": data.version + 1, "text": text, "delivery": None}}


@router.get("/{project_id}/chat/deferred")
async def list_deferred_chat(project: OwnedProject, session: Session, response: Response,
                             before_id: Annotated[int | None, Query(gt=0)] = None):
    response.headers["Cache-Control"] = "no-store"
    query = select(DeferredProjectChatReceipt, ProjectChatReceipt.state).join(ProjectChatReceipt).where(
        DeferredProjectChatReceipt.project_id == project.id,
    )
    if before_id is not None:
        query = query.where(DeferredProjectChatReceipt.id < before_id)
    rows = (await session.execute(query.order_by(DeferredProjectChatReceipt.id.desc()).limit(11))).all()
    return {"items": [
        {"request_id": row.request_id, "question": row.question, "filename": row.filename,
         "state": state, "created_at": row.created_at.isoformat()}
        for row, state in rows[:10]
    ], "next_before_id": rows[9][0].id if len(rows) > 10 else None}


def chat_fingerprint(payload):
    return sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


async def claim_chat_receipt(session, project_id, request_id, fingerprint):
    key = (project_id, str(request_id))
    receipt = ProjectChatReceipt(project_id=key[0], request_id=key[1], fingerprint=fingerprint)
    session.add(receipt)
    try:
        # Commit the unique claim before any execution, network call or charge.
        await session.commit()
    except IntegrityError:
        await session.rollback()
        previous = await session.get(ProjectChatReceipt, key)
        if previous is None:
            raise
        if previous.fingerprint != fingerprint:
            raise HTTPException(409, "Этот идентификатор уже использован для другого сообщения.") from None
        return previous, False
    return receipt, True


async def complete_chat_receipt(session, receipt, result):
    if receipt is None:
        return result
    receipt.state = "completed"
    receipt.result = result
    await session.commit()
    return chat_receipt_view(receipt)


@router.post("/{project_id}/chat/receipts/{request_id}/skip")
async def skip_missing_chat_receipt(project: OwnedProject, request_id: UUID, session: Session):
    # Reserve the unused ID atomically so a late original upload cannot start after skipping it.
    key = (project.id, str(request_id))
    fingerprint = chat_fingerprint(["skip"])
    row = ProjectChatReceipt(project_id=key[0], request_id=key[1], fingerprint=fingerprint,
                             state="completed", result={"skipped": True})
    session.add(row)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        row = await session.get(ProjectChatReceipt, key)
        if row is None:
            raise
        if row.fingerprint != fingerprint:
            raise HTTPException(409, "Сервер уже получил сообщение.") from None
    return chat_receipt_view(row)


async def mark_chat_uncertain(session, receipt):
    # Failure after reservation may follow partial progress or provider usage.
    if receipt is not None:
        receipt.state = "uncertain"
        await session.commit()


def chat_response_result(responses):
    result = {"responses": responses}
    project_status = next((item.get("project_status") for item in responses if item.get("project_status")), None)
    if project_status:
        result["status"] = project_status
    elif any(response["status"] == "queued" for response in responses):
        result["status"] = "running"
    elif any(response["status"] == "paused" for response in responses):
        result["status"] = "paused"
    return result


class Clarification(BaseModel):
    request_id: UUID
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32000)]


@router.post("/{project_id}/chat/clarify")
async def project_clarification(project: OwnedProject, data: Clarification, session: Session):
    project_id = project.id
    receipt, claimed = await claim_chat_receipt(session, project_id, data.request_id,
                                                chat_fingerprint(["clarification", data.question, None]))
    if not claimed:
        return chat_receipt_view(receipt)
    try:
        result = {"responses": await orchestrator.clarify(project_id, data.question)}
    except Exception as exc:
        await mark_chat_uncertain(session, receipt)
        if isinstance(exc, (ValueError, OSError, RuntimeError)):
            raise HTTPException(409, str(exc)) from exc
        raise
    return await complete_chat_receipt(session, receipt, result)


@router.post("/{project_id}/chat")
async def project_chat(project: OwnedProject, data: ChatMessage, session: Session):
    project_id = project.id
    receipt = None
    if data.request_id is not None:
        receipt, claimed = await claim_chat_receipt(session, project_id, data.request_id,
                                                   chat_fingerprint([data.question, data.target_agent_ids]))
        if not claimed:
            return chat_receipt_view(receipt)
    try:
        responses = await orchestrator.chat(project_id, data.question, data.target_agent_ids,
                                            initiated_from_telegram=False)
        result = chat_response_result(responses)
    except Exception as exc:
        await mark_chat_uncertain(session, receipt)
        if isinstance(exc, (ValueError, OSError, RuntimeError)):
            raise HTTPException(409, str(exc)) from exc
        raise
    return await complete_chat_receipt(session, receipt, result)


async def store_spec_media(session, project, media, *, upload_id=None):
    await require_draft(session, project)
    content = await media_spec_content(media)
    async with orchestrator.runtime(project.id).execution_lock:
        await require_draft(session, project)
        position = await session.scalar(select(func.max(SpecItem.position)).where(SpecItem.project_id == project.id))
        item = SpecItem(project_id=project.id, title=media.filename, content=content, position=(position or 0) + 1)
        session.add(item)
        await session.flush()
        media.spec_item_id = item.id
        if upload_id is not None:
            await consume_spec_upload(session, project.id, upload_id)
        session.add(media)
        await session.commit()
    await manager.publish_log(project.id, "Медиафайл добавлен в материалы ТЗ.")
    return item


@router.post("/{project_id}/media", status_code=201)
async def upload_media(request: Request, project: OwnedProject, session: Session):
    project_id = project.id
    async with request.form(max_files=1, max_fields=105) as form:
        upload = form.get("file")
        if not isinstance(upload, UploadFile) or not upload.filename:
            raise HTTPException(422, "Прикрепите медиафайл в поле file.")
        channel = form.get("channel", "spec" if project.status == "draft" else "team_chat")
        caption = form.get("caption", "")
        raw_ids = form.getlist("target_agent_ids")
        raw_request_ids = form.getlist("request_id")
        if not isinstance(caption, str) or len(caption) > 32000:
            raise HTTPException(422, "Подпись должна содержать до 32000 символов.")
        if not isinstance(channel, str):
            raise HTTPException(422, "Некорректный канал вложения.")
        try:
            if len(raw_request_ids) > 1:
                raise ValueError("Укажите один request_id.")
            request_id = UUID(raw_request_ids[0]) if raw_request_ids else None
            targets = [int(value) for value in raw_ids] if raw_ids else None
            media = make_media(project_id, upload.filename, await upload.read(MAX_MEDIA_BYTES + 1))
        except (ValueError, TypeError, AttributeError) as exc:
            raise HTTPException(422, str(exc)) from exc
    if channel == "spec":
        if request_id is not None:
            raise HTTPException(422, "request_id используется только для сообщений с вложением.")
        try:
            item = await store_spec_media(session, project, media)
        except (ValueError, RuntimeError, OSError) as exc:
            raise HTTPException(422, "Не удалось обработать медиафайл.") from exc
        return {"id": media.id, "spec_item_id": item.id}
    if channel not in {"team_chat", "direct"} or (channel == "direct" and (not targets or len(targets) != 1)):
        raise HTTPException(422, "Укажите channel=spec, team_chat или direct с одним target_agent_ids.")
    prompt = f"{caption.strip() or 'Проанализируй вложение.'}\n\nФайл: {media.filename}"
    receipt = None
    if request_id is not None:
        draft = await session.get(ProjectChatDraft, project_id)
        delivery = (draft.delivery or {}) if draft is not None else {}
        if delivery.get("request_id") == str(request_id) and delivery.get("skip_requested") is True:
            # The user selected "do not send"; do not put a new upload into
            # execution even if a stale window still offers to retry it.
            # An earlier accepted request is not canceled by this draft flag.
            raise HTTPException(409, "Сохранён отказ от отправки этого файла. Проверьте статус.")
        fingerprint = chat_fingerprint([
            "media", channel, caption.strip(), targets, media.filename, media.mime_type,
            len(media.data), sha256(media.data).hexdigest(),
        ])
        receipt, claimed = await claim_chat_receipt(session, project_id, request_id, fingerprint)
        if not claimed:
            return chat_receipt_view(receipt)
    try:
        if channel == "direct":
            result = await orchestrator.question(project_id, targets[0], prompt, media=media, initiated_from_telegram=False)
        else:
            responses = await orchestrator.chat(project_id, prompt, targets, media=media, initiated_from_telegram=False)
            result = chat_response_result(responses) if receipt is not None else {"responses": responses}
    except Exception as exc:
        await mark_chat_uncertain(session, receipt)
        if isinstance(exc, (ValueError, OSError)):
            raise HTTPException(409, str(exc)) from exc
        if receipt is not None and isinstance(exc, HTTPException) and exc.status_code < 500:
            raise HTTPException(409, exc.detail) from exc
        raise
    return await complete_chat_receipt(session, receipt, {"id": media.id, **result})


@router.get("/{project_id}/media/{media_id}")
async def get_media(media_id: int, project: OwnedProject, session: Session):
    media = await session.scalar(select(ProjectMedia).where(
        ProjectMedia.id == media_id, ProjectMedia.project_id == project.id
    ))
    if media is None:
        raise HTTPException(404, "Медиафайл не найден.")
    return Response(media.data, media_type=media.mime_type, headers={"X-Content-Type-Options": "nosniff"})
