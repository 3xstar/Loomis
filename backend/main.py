import asyncio
import errno
import logging
import os
import socket
import sys
from contextlib import asynccontextmanager, contextmanager, suppress
from pathlib import Path
from uuid import uuid4

import uvicorn
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramConflictError
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.methods import GetUpdates
from aiogram.types import ErrorEvent
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import delete, func, inspect, select, update
from sqlalchemy.schema import CreateTable

from backend.api.messages import install_error_handlers
from backend.api import auth, connectivity, game_plans, gamedev, hub, projects, ws
from backend.bot.i18n import LocalizeTelegram
from backend.bot.handlers import identify_update, router as bot_router
from backend.bot.runner import clear_global_commands, log_update_error
from backend.core.context_manager import migrate_project_metadata
from backend.core.orchestrator import ACTIVE_STATUSES, orchestrator
from backend.database.db import Base, async_session_factory, engine
from backend.database.models import AgentConfig, AgentMessage, HubChatDraft, Project, ProjectChatAttachmentDraft, ProjectComposerFile, ProjectSpecUpload, TaskLog, UserModelPreset, project_revision, utc_now
from backend.services.project_sync import desktop_sync_enabled, run_project_sync
from backend.services.tool_paths import saved_tool_paths
from backend.core.chat_files import prune_expired_files
from backend.settings import ASSET_ROOT, DATA_ROOT, ROOT, WINDOWS_DESKTOP, settings
from backend.release import RELEASE
from worker.diagnostics import configure_diagnostics
from worker.tools import HOST_TOOL_PATHS


logger = logging.getLogger(__name__)
dispatcher = Dispatcher(events_isolation=SimpleEventIsolation())
dispatcher.update.outer_middleware(identify_update)
dispatcher.include_router(bot_router)


@dispatcher.errors()
async def telegram_update_error(event: ErrorEvent) -> bool:
    return await log_update_error(event)


def initialize_schema(connection) -> None:
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    elif connection.dialect.name == "postgresql":
        connection.exec_driver_sql("SELECT pg_advisory_xact_lock(274184326)")
    Base.metadata.create_all(connection)
    inspector = inspect(connection)
    if connection.dialect.name == "postgresql" and any(
        column["name"] == "token" and getattr(column["type"], "length", None) == 128
        for column in inspector.get_columns("desktop_auth_sessions")
    ):
        connection.exec_driver_sql("ALTER TABLE desktop_auth_sessions ALTER COLUMN token TYPE TEXT")
    upgrades = {
        "users": {"email": "VARCHAR(254)", "email_verified": "BOOLEAN NOT NULL DEFAULT FALSE",
                  "central_account_id": "INTEGER",
                  "central_has_password": "BOOLEAN NOT NULL DEFAULT FALSE",
                  "language_sync_pending": "BOOLEAN NOT NULL DEFAULT FALSE",
                  "email_otp_hash": "VARCHAR(64)", "email_otp_expires_at": "TIMESTAMP",
                  "login_name": "VARCHAR(255)", "password_hash": "VARCHAR(255)",
                  "tg_logs_enabled": "BOOLEAN NOT NULL DEFAULT TRUE",
                  "github_account_id": "BIGINT", "github_token": "TEXT", "github_username": "VARCHAR(100)",
                  "github_avatar_url": "VARCHAR", "telegram_username": "VARCHAR",
                  "telegram_avatar_url": "VARCHAR",
                  "telegram_signed_out": "BOOLEAN NOT NULL DEFAULT FALSE",
                  "telegram_onboarded": "BOOLEAN NOT NULL DEFAULT FALSE",
                  "default_projects_dir": "VARCHAR(1024)",
                  "mobile_download_dir": "VARCHAR(1024) NOT NULL DEFAULT 'Downloads/Loomis'",
                  "language": "VARCHAR(5) NOT NULL DEFAULT 'ru' "
                              "CONSTRAINT ck_users_language CHECK (language IN ('ru', 'en'))"},
        "agent_messages": {
            "is_ui_cleared": "BOOLEAN NOT NULL DEFAULT FALSE",
            "step_title": "TEXT",
            "agent_id": "INTEGER REFERENCES agent_configs(id) ON DELETE CASCADE",
            "media_id": "INTEGER REFERENCES project_media(id) ON DELETE SET NULL",
        },
        "game_plan_receipts": {"dimension": "VARCHAR(2)", "base_request_id": "VARCHAR(36)"},
        "link_tokens": {"rejected": "BOOLEAN NOT NULL DEFAULT FALSE"},
        "task_logs": {
            "sender_name": "VARCHAR(100)", "is_ui_cleared": "BOOLEAN NOT NULL DEFAULT FALSE",
            "input_tokens": "INTEGER", "output_tokens": "INTEGER", "cache_read_tokens": "INTEGER",
            "cache_write_tokens": "INTEGER", "usage_unknown": "BOOLEAN",
        },
        "user_model_presets": {
            "total_tokens_used": "BIGINT NOT NULL DEFAULT 0",
            "agent_role_type": "VARCHAR(20) NOT NULL DEFAULT 'conversational'",
        },
        "projects": {
            "sync_id": "VARCHAR(36)",
            "revision": "BIGINT NOT NULL DEFAULT 0",
            "agents_revision": "BIGINT NOT NULL DEFAULT 0",
            "deleted_at": "TIMESTAMP" if connection.dialect.name == "sqlite" else "TIMESTAMP WITH TIME ZONE",
            "initiated_from_telegram": "BOOLEAN NOT NULL DEFAULT FALSE",
            "delivery_mode": "VARCHAR(10) NOT NULL DEFAULT 'desktop'",
            "commit_mode": "VARCHAR(20) NOT NULL DEFAULT 'sequential'",
            "auto_commit": "BOOLEAN NOT NULL DEFAULT TRUE",
            "target_commit_count": "INTEGER NOT NULL DEFAULT 5",
            "auto_push_mode": "VARCHAR(20) NOT NULL DEFAULT 'after_each'",
            "history_state": "JSON",
            "team_slots": "JSON",
            "session_snapshot": "JSON",
            "head_commit": "VARCHAR(64)",
            "git_repo_url": "VARCHAR(500)",
            "status": "VARCHAR(50) NOT NULL DEFAULT 'draft'",
            "test_command": "TEXT",
            "separate_review": "BOOLEAN NOT NULL DEFAULT FALSE",
            "meeting_interval_minutes": "INTEGER NOT NULL DEFAULT 15",
            "deadline_minutes": "INTEGER NOT NULL DEFAULT 10",
            "autonomy_mode": "VARCHAR(20) NOT NULL DEFAULT 'autonomous'",
            "failover_mode": "VARCHAR(10) NOT NULL DEFAULT 'auto'",
            "spec_content": "TEXT",
            "plan_content": "TEXT",
            "context_content": "TEXT",
            "plan_digest": "VARCHAR(64)",
            "approved_plan_digest": "VARCHAR(64)",
            "turn_state": "JSON",
            "verbosity_level": "VARCHAR(10) NOT NULL DEFAULT 'concise'",
        },
        "agent_configs": {
            "sync_id": "VARCHAR(36)",
            "preset_sync_id": "VARCHAR(36)",
            "agent_role_type": "VARCHAR(20) NOT NULL DEFAULT 'conversational'",
            "saved_context_json": "JSON",
            "project_id": "INTEGER REFERENCES projects(id) ON DELETE CASCADE",
            "cooldown_until": "TIMESTAMP",
            "traffic_state": "VARCHAR(10) NOT NULL DEFAULT 'waiting'",
            "last_error": "TEXT",
            "tested_at": "TIMESTAMP",
            "preset_id": "INTEGER REFERENCES user_model_presets(id) ON DELETE SET NULL",
            "total_tokens_used": "BIGINT NOT NULL DEFAULT 0",
        },
    }
    legacy_messages = "agent_id" not in {column["name"] for column in inspector.get_columns("agent_messages")}
    backfill_presets = "total_tokens_used" not in {
        column["name"] for column in inspector.get_columns("user_model_presets")
    }
    upgrade_agent_roster = "sync_id" not in {column["name"] for column in inspector.get_columns("agent_configs")}
    for table, fields in upgrades.items():
        columns = {column["name"] for column in inspector.get_columns(table)}
        for field, definition in fields.items():
            if field not in columns:
                connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {field} {definition}")
                if table == "agent_configs" and field == "total_tokens_used":
                    connection.exec_driver_sql("""
                        UPDATE agent_configs SET total_tokens_used = COALESCE((
                            SELECT SUM(tokens) FROM task_logs WHERE task_logs.agent_id = agent_configs.id
                            AND operation != 'cache_tokens_saved'
                        ), 0)
                    """)

    from backend.database.account_migration import enforce_account_uniqueness

    for project_id in connection.scalars(select(Project.id).where(Project.sync_id.is_(None))).all():
        connection.execute(update(Project).where(Project.id == project_id).values(
            sync_id=str(uuid4()), revision=project_revision(), updated_at=Project.updated_at,
        ))
    connection.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS ix_projects_sync_id ON projects (sync_id)")

    if upgrade_agent_roster:
        for agent_id in connection.scalars(select(AgentConfig.id).where(AgentConfig.sync_id.is_(None))).all():
            connection.execute(update(AgentConfig).where(AgentConfig.id == agent_id).values(sync_id=str(uuid4())))
        connection.execute(update(Project).where(Project.id.in_(
            select(AgentConfig.project_id).where(AgentConfig.project_id.is_not(None))
        )).values(agents_revision=project_revision(), updated_at=Project.updated_at))

    enforce_account_uniqueness(connection)
    connection.exec_driver_sql(
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_central_account_id ON users (central_account_id)"
    )

    if backfill_presets:
        historical_usage = (select(func.coalesce(func.sum(AgentConfig.total_tokens_used), 0))
                            .join(Project, AgentConfig.project_id == Project.id)
                            .where(Project.owner_id == UserModelPreset.owner_id,
                                   func.lower(AgentConfig.provider) == func.lower(UserModelPreset.adapter_type),
                                   func.lower(AgentConfig.model) ==
                                   func.lower(UserModelPreset.config_json["model"].as_string()))
                            .scalar_subquery())
        connection.execute(update(UserModelPreset).values(total_tokens_used=historical_usage))

    connection.exec_driver_sql(
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_login_name ON users (login_name)"
    )
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_agent_configs_project_id ON agent_configs (project_id)"
    )
    connection.exec_driver_sql(
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_agent_configs_project_name "
        "ON agent_configs (project_id, name)"
    )
    connection.exec_driver_sql("DROP INDEX IF EXISTS ix_agent_configs_name")
    if connection.dialect.name == "postgresql":
        target = next(column for column in inspector.get_columns("agent_messages")
                      if column["name"] == "target_name")
        if getattr(target["type"], "length", None) is not None:
            connection.exec_driver_sql("ALTER TABLE agent_messages ALTER COLUMN target_name TYPE TEXT")
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_agent_messages_agent_id ON agent_messages (agent_id)"
    )
    if legacy_messages:
        connection.exec_driver_sql("""
            UPDATE agent_messages SET agent_id = (
                SELECT id FROM agent_configs WHERE agent_configs.project_id = agent_messages.project_id
                AND (
                    (agent_messages.sender_name <> 'User' AND agent_configs.name = agent_messages.sender_name)
                    OR (agent_messages.sender_name = 'User' AND agent_messages.channel = 'direct'
                        AND '@' || agent_configs.name = agent_messages.target_name)
                )
            )
        """)
    connection.exec_driver_sql("""
        UPDATE task_logs SET sender_name = (
            SELECT name FROM agent_configs WHERE agent_configs.id = task_logs.agent_id
        ) WHERE sender_name IS NULL AND agent_id IS NOT NULL
    """)
    foreign_key = next(key for key in inspector.get_foreign_keys("task_logs")
                       if key["constrained_columns"] == ["agent_id"])
    legacy_task_fk = foreign_key["options"].get("ondelete") != "CASCADE"
    if connection.dialect.name == "sqlite":
        for name, model in (("agent_messages", AgentMessage), ("task_logs", TaskLog)):
            definition = connection.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
            ).scalar_one()
            if "AUTOINCREMENT" in definition.upper() and not (name == "task_logs" and legacy_task_fk):
                continue
            table = model.__table__
            ddl = str(CreateTable(table).compile(connection)).replace(f"CREATE TABLE {name} (",
                                                                      f"CREATE TABLE {name}_new (", 1)
            columns = ", ".join(table.columns.keys())
            connection.exec_driver_sql(ddl)
            connection.exec_driver_sql(
                f"INSERT INTO {name}_new ({columns}) SELECT {columns} FROM {name}"
            )
            connection.exec_driver_sql(f"DROP TABLE {name}")
            connection.exec_driver_sql(f"ALTER TABLE {name}_new RENAME TO {name}")
            for index in table.indexes:
                index.create(connection)
    elif legacy_task_fk:
        name = connection.dialect.identifier_preparer.quote(foreign_key["name"])
        connection.exec_driver_sql(f"ALTER TABLE task_logs DROP CONSTRAINT {name}")
        connection.exec_driver_sql(
            "ALTER TABLE task_logs ADD FOREIGN KEY (agent_id) REFERENCES agent_configs(id) ON DELETE CASCADE"
        )


async def poll_telegram(bot: Bot, dp: Dispatcher = dispatcher) -> None:
    while True:
        try:
            await clear_global_commands(bot)
            await dp.start_polling(
                bot, handle_signals=False, close_bot_session=False, handle_as_tasks=True
            )
            return
        except TelegramConflictError:
            return
        except Exception as exc:
            logger.warning("Telegram polling setup or run failed (%s). Retrying in 5 seconds.",
                           type(exc).__name__)
            await asyncio.sleep(5)


async def stop_conflicting_polling(make_request, bot, method):
    try:
        return await make_request(bot, method)
    except TelegramConflictError:
        if isinstance(method, GetUpdates):
            # Aiogram retries Exception in its update reader. Cancel that reader
            # so the dispatcher can shut down polling through its normal path.
            raise asyncio.CancelledError from None
        raise


async def prepare_projects():
    async with async_session_factory() as session:
        ids = list(await session.scalars(select(Project.id).where(Project.deleted_at.is_(None))))
    # An interrupted restore can modify the ORM instance before the manifest
    # write fails. Never commit those changes while restoring a different game or project.
    for project_id in ids:
        async with async_session_factory() as session:
            project = await session.get(Project, project_id)
            if project is None or project.deleted_at is not None:
                continue
            try:
                await projects.reconcile_workspace(project, session)
            except (HTTPException, OSError, ValueError, RuntimeError):
                logger.warning("Could not restore the workspace for project %s", project_id)
    async with async_session_factory() as session:
        await migrate_project_metadata(session)
    await orchestrator.recover_active_projects()


async def prepare_desktop_projects():
    try:
        await prepare_projects()
    except Exception:
        logger.exception("Desktop project startup failed.")
    if desktop_sync_enabled():
        await run_project_sync()


async def prune_desktop_attachment_drafts():
    while True:
        try:
            async with async_session_factory() as session:
                await session.execute(delete(ProjectSpecUpload).where(ProjectSpecUpload.expires_at <= utc_now()))
                await session.execute(delete(HubChatDraft).where(HubChatDraft.expires_at <= utc_now()))
                await session.execute(delete(ProjectComposerFile).where(ProjectComposerFile.expires_at <= utc_now()))
                await session.execute(delete(ProjectChatAttachmentDraft).where(
                    ProjectChatAttachmentDraft.expires_at <= utc_now(),
                ))
                await session.commit()
        except Exception:
            logger.warning("Could not prune expired local attachment drafts.", exc_info=True)
        await asyncio.sleep(15 * 60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_diagnostics(DATA_ROOT if DATA_ROOT != ROOT else ROOT / "data")
    logging.getLogger("loomis.diagnostics").info("Backend starting")
    desktop_embedded = os.environ.get("LOOMIS_DESKTOP_EMBEDDED") == "1"
    bot = None
    polling = None
    relay = getattr(app.state, "relay", None)
    polling_dispatcher = relay.dispatcher if relay else dispatcher
    project_sync = None
    draft_cleanup = None
    chat_file_cleanup = asyncio.create_task(prune_expired_files())
    try:
        async with engine.begin() as connection:
            await connection.run_sync(initialize_schema)
            if WINDOWS_DESKTOP and desktop_embedded and os.environ.get("LOOMIS_DESKTOP_CHILD") == "1":
                # We hold the profile lock. A previous process can no longer
                # finish these claims. Keep their IDs to prevent double dispatch.
                await connection.exec_driver_sql(
                    "UPDATE project_chat_receipts SET state='uncertain' WHERE state='pending'"
                )
            await connection.exec_driver_sql(
                "UPDATE agent_configs SET traffic_state='waiting' WHERE traffic_state='working'"
            )
        HOST_TOOL_PATHS.update(await saved_tool_paths())
        if settings.bot_token.strip():
            try:
                bot = Bot(token=settings.bot_token.strip())
                bot.session.middleware(LocalizeTelegram())
                orchestrator.bot = bot
            except Exception as exc:
                logger.warning("Telegram bot initialization failed (%s).", type(exc).__name__)
        if desktop_embedded:
            if projects.attachment_draft_enabled():
                draft_cleanup = asyncio.create_task(prune_desktop_attachment_drafts())
            project_sync = asyncio.create_task(prepare_desktop_projects())
        else:
            await prepare_projects()
            if desktop_sync_enabled():
                project_sync = asyncio.create_task(run_project_sync())
        if relay:
            relay.app.state.bot = bot
        if bot and settings.relay_enable_bot_polling and not desktop_embedded:
            bot.session.middleware(stop_conflicting_polling)
            polling = asyncio.create_task(poll_telegram(bot, polling_dispatcher))
        yield
    finally:
        if relay:
            relay.app.state.bot = None
        cleanup_tasks = [task for task in (chat_file_cleanup, draft_cleanup) if task is not None]
        for task in cleanup_tasks:
            task.cancel()
        await asyncio.gather(*cleanup_tasks, return_exceptions=True)
        if project_sync is not None:
            project_sync.cancel()
            await asyncio.gather(project_sync, return_exceptions=True)
        try:
            if polling is not None:
                if not polling.done():
                    with suppress(RuntimeError, TimeoutError):
                        await asyncio.wait_for(polling_dispatcher.stop_polling(), timeout=5)
                    polling.cancel()
                with suppress(asyncio.CancelledError):
                    await polling
        finally:
            try:
                await game_plans.shutdown()
                await gamedev.shutdown()
                await orchestrator.shutdown()
            finally:
                orchestrator.bot = None
                try:
                    if bot is not None:
                        await bot.session.close()
                finally:
                    await engine.dispose()


app = FastAPI(title="Loomis", lifespan=lifespan)
install_error_handlers(app)
avatar_dir = DATA_ROOT / "temp_uploads" / "avatars"
avatar_dir.mkdir(parents=True, exist_ok=True)


_desktop_writes = set()


@app.middleware("http")
async def track_desktop_work_and_disable_cache(request: Request, call_next):
    path = request.url.path
    # A chat, setup or probe can incur costs before a project changes status.
    tracked = request.method in {"POST", "PUT", "PATCH", "DELETE"} and path.startswith(
        ("/api/projects", "/api/hub/", "/api/desktop/game-designs"))
    if tracked:
        _desktop_writes.add(request)
    try:
        response = await call_next(request)
    finally:
        if tracked:
            _desktop_writes.discard(request)
    if path == "/" or path.startswith("/static/") or path.endswith((".js", ".css", ".html")):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response


app.include_router(auth.router)
app.include_router(connectivity.router)
app.include_router(game_plans.router)
app.include_router(gamedev.router)
app.include_router(projects.router)
app.include_router(projects.hub_router)
app.include_router(hub.router)
app.include_router(hub.files_router)
app.include_router(ws.router)


@app.get("/api/desktop/workspace-owner", include_in_schema=False)
async def desktop_workspace_owner(user: auth.CurrentUser):
    # Validate the bearer through the existing local auth/deletion checks. Do
    # not refresh Relay or accept an owner supplied by the renderer.
    if os.environ.get("LOOMIS_DESKTOP_EMBEDDED") != "1":
        raise HTTPException(404)
    account_id = user.central_account_id
    if type(account_id) is not int or account_id <= 0:
        raise HTTPException(403, "Войдите в подтверждённый аккаунт Loomis.")
    return JSONResponse({"account_id": account_id}, headers={"Cache-Control": "no-store"})


@app.get("/health")
async def health():
    async with async_session_factory() as session:
        active = await session.scalar(select(Project.id).where(Project.status.in_(ACTIVE_STATUSES), Project.deleted_at.is_(None)).limit(1))
    result = {"status": "ok", "active_work": active is not None or bool(_desktop_writes or gamedev.active or game_plans.active)}
    if WINDOWS_DESKTOP:
        result["desktop_version"] = RELEASE
    return result


class DesktopAssets(StaticFiles):
    # Windows MIME registrations vary by machine. Preserve Starlette's range
    # and cache handling, but serve bundled lesson media consistently.
    def file_response(self, full_path, stat_result, scope, status_code=200):
        response = super().file_response(full_path, stat_result, scope, status_code)
        media_type = {".webp": "image/webp", ".webm": "video/webm"}.get(Path(full_path).suffix)
        if media_type and response.status_code == 200:
            response.headers["content-type"] = media_type
        return response


app.mount("/static/avatars", StaticFiles(directory=avatar_dir), name="avatars")
desktop_ui = ASSET_ROOT / "desktop" / "ui"
app.mount("/static", DesktopAssets(directory=desktop_ui), name="desktop-assets")
app.mount("/", DesktopAssets(
    directory=desktop_ui,
    html=True,
), name="desktop")


def bind_desktop_socket(start_port: int) -> socket.socket:
    listener = socket.socket()
    try:
        if sys.platform == "win32":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        for port in range(start_port, 65536):
            try:
                listener.bind(("127.0.0.1", port))
            except OSError as exc:
                if exc.errno not in {errno.EADDRINUSE, errno.EACCES, 10048, 10013}:
                    raise
            else:
                return listener
        raise RuntimeError("Нет свободного локального порта для Loomis.")
    except BaseException:
        listener.close()
        raise


@contextmanager
def desktop_profile_lock(directory):
    """Only one embedded Windows server may recover a profile, even after the GUI exits."""
    if sys.platform != "win32":
        yield
        return
    import msvcrt

    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".desktop-server.lock").open("a+b") as stream:
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EDEADLK):
                raise
            raise SystemExit(73) from None
        # Closing the handle releases the OS lock, including on abnormal exit.
        yield


def run() -> None:
    desktop_child = os.environ.get("LOOMIS_DESKTOP_CHILD") == "1"
    host = os.getenv("LOOMIS_HOST") or "127.0.0.1"
    port = int(os.getenv("LOOMIS_PORT") or os.getenv("PORT") or "8000")
    server = uvicorn.Server(uvicorn.Config(
        app, host=host, port=port,
        proxy_headers=not desktop_child, timeout_graceful_shutdown=5,
    ))
    if desktop_child:
        from threading import Thread

        def watch_desktop():
            try:
                if sys.platform == "win32" and sys.stdin is None:
                    from ctypes import WinDLL, byref, c_char, wintypes

                    kernel = WinDLL("kernel32")
                    kernel.GetStdHandle.restype = wintypes.HANDLE
                    kernel.ReadFile.argtypes = (wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                                                wintypes.LPDWORD, wintypes.LPVOID)
                    pipe = kernel.GetStdHandle(-10)
                    byte = c_char()
                    read = wintypes.DWORD()
                    while kernel.ReadFile(pipe, byref(byte), 1, byref(read), None) and read.value:
                        pass
                else:
                    sys.stdin.buffer.read()
            finally:
                server.should_exit = True

        with desktop_profile_lock(DATA_ROOT), bind_desktop_socket(port) as listener:
            listener.listen()
            port_file = Path(os.environ["LOOMIS_DESKTOP_PORT_FILE"])
            temporary_port_file = port_file.with_suffix(".tmp")
            temporary_port_file.write_text(str(listener.getsockname()[1]), encoding="ascii")
            temporary_port_file.replace(port_file)
            # Do not start a blocking stdin reader in a rejected second process.
            Thread(target=watch_desktop, daemon=True).start()
            server.run(sockets=[listener])
    else:
        server.run()


if __name__ == "__main__":
    run()
