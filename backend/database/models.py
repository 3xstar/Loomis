"""SQLAlchemy models for Loomis users, projects, and agent settings."""

from datetime import datetime, timezone
from time import time_ns
from uuid import uuid4

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Column, DateTime, Float, ForeignKey, ForeignKeyConstraint, Index, Integer, JSON, LargeBinary, String, Table, Text, UniqueConstraint, false, func, true
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.settings import DATA_ROOT

from .db import Base

DEFAULT_MOBILE_DOWNLOAD_DIR = "Downloads/Loomis"
DEFAULT_PROJECTS_DIR = str(DATA_ROOT / "workspaces")

def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class ModelLeaderboard(Base):
    __tablename__ = "model_leaderboard"

    id: Mapped[int] = mapped_column(primary_key=True)
    model_key: Mapped[str] = mapped_column(Text, unique=True)
    model_name: Mapped[str] = mapped_column(String(255))
    success_count: Mapped[int] = mapped_column(Integer, default=0)
    error_count: Mapped[int] = mapped_column(Integer, default=0)
    avg_latency_ms: Mapped[float] = mapped_column(Float, default=0.0)
    reliability_score: Mapped[float] = mapped_column(Float, default=100.0, server_default="100.0")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ModelStepStats(Base):
    __tablename__ = "model_step_stats"

    model_key: Mapped[str] = mapped_column(Text, primary_key=True)
    runs: Mapped[int] = mapped_column(Integer, default=0)
    clean_successes: Mapped[int] = mapped_column(Integer, default=0)


class ResponseCache(Base):
    __tablename__ = "response_cache"

    id: Mapped[int] = mapped_column(primary_key=True)
    prompt_hash: Mapped[str] = mapped_column(String(64), unique=True)
    model_key: Mapped[str] = mapped_column(Text)
    response_text: Mapped[str] = mapped_column(Text)
    tokens_saved: Mapped[int] = mapped_column(BigInteger, default=0)
    response_tokens: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)


class HostToolPath(Base):
    __tablename__ = "host_tool_paths"

    tool: Mapped[str] = mapped_column(String(64), primary_key=True)
    path: Mapped[str] = mapped_column(Text)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint("language IN ('ru', 'en')", name="ck_users_language"),)

    language: Mapped[str] = mapped_column(String(5), default="ru", server_default="ru")
    language_sync_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    central_account_id: Mapped[int | None] = mapped_column(Integer, unique=True, index=True)
    central_has_password: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, unique=True, index=True)
    telegram_signed_out: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    telegram_onboarded: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    telegram_username: Mapped[str | None] = mapped_column(String, nullable=True)
    telegram_avatar_url: Mapped[str | None] = mapped_column(String, nullable=True)
    username: Mapped[str | None] = mapped_column(String(255))
    login_name: Mapped[str | None] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str | None] = mapped_column(String(255))
    email: Mapped[str | None] = mapped_column(String(254), unique=True, index=True)
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    email_otp_hash: Mapped[str | None] = mapped_column(String(64))
    email_otp_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    github_token: Mapped[str | None] = mapped_column(Text)
    github_account_id: Mapped[int | None] = mapped_column(BigInteger, unique=True, index=True)
    github_username: Mapped[str | None] = mapped_column(String(100))
    github_avatar_url: Mapped[str | None] = mapped_column(String, nullable=True)
    mobile_download_dir: Mapped[str] = mapped_column(
        String(1024), default=DEFAULT_MOBILE_DOWNLOAD_DIR, server_default=DEFAULT_MOBILE_DOWNLOAD_DIR,
    )
    default_projects_dir: Mapped[str | None] = mapped_column(String(1024), default=DEFAULT_PROJECTS_DIR)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    tg_logs_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())

    projects: Mapped[list["Project"]] = relationship(back_populates="owner")

    @property
    def github_linked(self) -> bool:
        return self.github_account_id is not None or bool(self.github_token)

    @property
    def has_password(self) -> bool:
        if self.central_account_id is not None:
            return self.central_has_password
        return self.password_hash is not None


Index("ux_users_email_normalized", func.lower(User.email), unique=True)


class ArchivedAccountIdentity(Base):
    __tablename__ = "archived_account_identities"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    reason: Mapped[str] = mapped_column(String(32))
    fields: Mapped[dict] = mapped_column(JSON)


class DesktopAuthSession(Base):
    __tablename__ = "desktop_auth_sessions"

    key: Mapped[str] = mapped_column(String(43), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RefreshSession(Base):
    __tablename__ = "refresh_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    family: Mapped[str] = mapped_column(String(43), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)


class AuthChallenge(Base):
    __tablename__ = "auth_challenges"

    slot: Mapped[str] = mapped_column(String(64), primary_key=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    purpose: Mapped[str] = mapped_column(String(16))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    payload: Mapped[dict] = mapped_column(JSON)
    otp_hash: Mapped[str | None] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(Integer)
    approved: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class UserModelPreset(Base):
    __tablename__ = "user_model_presets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    adapter_type: Mapped[str] = mapped_column(String(100))
    agent_role_type: Mapped[str] = mapped_column(String(20), default="conversational", server_default="conversational")
    config_json: Mapped[dict] = mapped_column(JSON)
    supports_vision: Mapped[bool] = mapped_column(Boolean, default=False)
    supports_audio: Mapped[bool] = mapped_column(Boolean, default=False)
    total_tokens_used: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


model_group_members = Table(
    "model_group_members",
    Base.metadata,
    Column("group_id", ForeignKey("model_groups.id", ondelete="CASCADE"), primary_key=True),
    Column("model_id", ForeignKey("user_model_presets.id", ondelete="CASCADE"), primary_key=True, index=True),
)


class ModelGroup(Base):
    __tablename__ = "model_groups"
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    models: Mapped[list[UserModelPreset]] = relationship(
        secondary=model_group_members, lazy="selectin", passive_deletes=True, order_by=UserModelPreset.id,
    )


class ModelLibraryRevision(Base):
    __tablename__ = "model_library_revisions"
    __table_args__ = (Index("ix_model_library_entry", "owner_id", "kind", "local_id", unique=True),)

    sync_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(8))
    local_id: Mapped[int | None] = mapped_column(Integer)
    identity: Mapped[str | None] = mapped_column(String(40))
    digest: Mapped[str | None] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(BigInteger)


class HubChatDraft(Base):
    """Versioned, unsent desktop conversation. No parsing or provider dispatch."""
    __tablename__ = "hub_chat_drafts"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    preset_id: Mapped[int] = mapped_column(ForeignKey("user_model_presets.id", ondelete="CASCADE"), primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger)
    text: Mapped[str] = mapped_column(Text)
    request_id: Mapped[str | None] = mapped_column(String(36))
    files: Mapped[list] = mapped_column(JSON)
    data: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class HubChatReceipt(Base):
    """Reserve a client request before dispatch. Reset clears the fingerprint and reply."""
    __tablename__ = "hub_chat_receipts"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    preset_id: Mapped[int] = mapped_column(ForeignKey("user_model_presets.id", ondelete="CASCADE"), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    fingerprint: Mapped[str | None] = mapped_column(String(64))
    reply_id: Mapped[int | None] = mapped_column(ForeignKey("hub_chat_messages.id", ondelete="SET NULL"), index=True)


class HubChatMessage(Base):
    __tablename__ = "hub_chat_messages"
    __table_args__ = (
        Index("ix_hub_chat_messages_session", "user_id", "preset_id", "id"),
        CheckConstraint("role IN ('user', 'assistant')", name="ck_hub_chat_role"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    preset_id: Mapped[int] = mapped_column(ForeignKey("user_model_presets.id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(String(10))
    content: Mapped[str] = mapped_column(Text)
    attachments_json: Mapped[list] = mapped_column(JSON, default=list)
    token_usage: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class LinkToken(Base):
    __tablename__ = "link_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used: Mapped[bool] = mapped_column(Boolean, default=False)
    rejected: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class TelegramSignIn(Base):
    __tablename__ = "telegram_sign_ins"

    code: Mapped[str] = mapped_column(String(64), primary_key=True)
    poll_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    telegram_id: Mapped[int | None] = mapped_column(BigInteger)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class GitHubSignUp(Base):
    __tablename__ = "github_sign_ups"

    ticket: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_id: Mapped[int] = mapped_column(BigInteger)
    username: Mapped[str] = mapped_column(String(100))
    avatar_url: Mapped[str | None] = mapped_column(String)
    encrypted_token: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


def project_revision() -> int:
    return time_ns() // 1_000


class TelegramProjectAction(Base):
    """At-most-once receipt. Never replay an interrupted external operation."""
    __tablename__ = "telegram_project_actions"

    operation_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    project_id: Mapped[int] = mapped_column(Integer)
    revision: Mapped[int] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(String(32))
    result: Mapped[str] = mapped_column(String(50))


class ProjectSetup(Base):
    """Local reservations, excluded from project lists and synchronization."""
    __tablename__ = "project_setups"

    request_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    project_id: Mapped[int] = mapped_column(Integer, unique=True)
    sync_id: Mapped[str] = mapped_column(String(36))
    workspace: Mapped[str] = mapped_column(String(1024), unique=True)
    repo_url: Mapped[str | None] = mapped_column(String(500))
    stage: Mapped[str] = mapped_column(String(12), default="reserved")


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    sync_id: Mapped[str] = mapped_column(String(36), unique=True, index=True, default=lambda: str(uuid4()))
    revision: Mapped[int] = mapped_column(BigInteger, default=project_revision)
    agents_revision: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    workspace_path: Mapped[str | None] = mapped_column(String(1024))
    git_repo_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    initiated_from_telegram: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    delivery_mode: Mapped[str] = mapped_column(String(10), default="desktop", server_default="desktop")
    status: Mapped[str] = mapped_column(String(50), default="draft", server_default="draft")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    auto_commit: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    commit_mode: Mapped[str] = mapped_column(String(20), default="sequential", server_default="sequential")
    target_commit_count: Mapped[int] = mapped_column(Integer, default=5, server_default="5")
    auto_push_mode: Mapped[str] = mapped_column(String(20), default="after_each", server_default="after_each")
    history_state: Mapped[dict | None] = mapped_column(JSON)
    team_slots: Mapped[list[dict] | None] = mapped_column(JSON)
    session_snapshot: Mapped[dict | None] = mapped_column(JSON)
    head_commit: Mapped[str | None] = mapped_column(String(64))

    test_command: Mapped[str | None] = mapped_column(Text)
    separate_review: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    meeting_interval_minutes: Mapped[int] = mapped_column(Integer, default=15, server_default="15")
    deadline_minutes: Mapped[int] = mapped_column(Integer, default=10, server_default="10")
    autonomy_mode: Mapped[str] = mapped_column(String(20), default="autonomous", server_default="autonomous")
    failover_mode: Mapped[str] = mapped_column(String(10), default="auto", server_default="auto")
    spec_content: Mapped[str | None] = mapped_column(Text)
    plan_content: Mapped[str | None] = mapped_column(Text)
    context_content: Mapped[str | None] = mapped_column(Text)
    verbosity_level: Mapped[str] = mapped_column(String(10), default="concise", server_default="concise")
    plan_digest: Mapped[str | None] = mapped_column(String(64))
    approved_plan_digest: Mapped[str | None] = mapped_column(String(64))
    turn_state: Mapped[dict | None] = mapped_column(JSON)

    @property
    def team_editable(self) -> bool:
        return self.status == "draft" or (
            self.status in {"planning", "ready_to_plan"} and not self.plan_content and not self.turn_state
        )

    owner: Mapped["User"] = relationship(back_populates="projects")
    spec_items: Mapped[list["SpecItem"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    agents: Mapped[list["AgentConfig"]] = relationship(cascade="all, delete-orphan")


class SpecItem(Base):
    __tablename__ = "spec_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(500))
    content: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(50), default="pending")
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    project: Mapped["Project"] = relationship(back_populates="spec_items")


class ProjectMedia(Base):
    __tablename__ = "project_media"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    spec_item_id: Mapped[int | None] = mapped_column(ForeignKey("spec_items.id", ondelete="CASCADE"), index=True)
    filename: Mapped[str] = mapped_column(String(500))
    mime_type: Mapped[str] = mapped_column(String(50))
    data: Mapped[bytes] = mapped_column(LargeBinary)


class AgentConfig(Base):
    __tablename__ = "agent_configs"
    __table_args__ = (Index("ix_agent_configs_project_name", "project_id", "name", unique=True),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    sync_id: Mapped[str | None] = mapped_column(String(36), default=lambda: str(uuid4()))
    preset_sync_id: Mapped[str | None] = mapped_column(String(36))
    name: Mapped[str] = mapped_column(String(100))
    provider: Mapped[str] = mapped_column(String(100))
    model: Mapped[str] = mapped_column(String(255))
    agent_role_type: Mapped[str] = mapped_column(String(20), default="conversational", server_default="conversational")
    settings: Mapped[dict] = mapped_column(JSON, default=dict)
    preset_id: Mapped[int | None] = mapped_column(ForeignKey("user_model_presets.id", ondelete="SET NULL"))
    total_tokens_used: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    traffic_state: Mapped[str] = mapped_column(String(10), default="waiting", server_default="waiting")
    last_error: Mapped[str | None] = mapped_column(Text)
    saved_context_json: Mapped[dict | None] = mapped_column(JSON)
    tested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def can_retry(self) -> bool:
        return self.traffic_state == "error" and self.saved_context_json is not None


class ProjectChatReceipt(Base):
    """Durable per-project claim for a chat message submitted by the desktop."""

    __tablename__ = "project_chat_receipts"
    __table_args__ = (
        CheckConstraint("state IN ('pending', 'completed', 'uncertain')", name="ck_project_chat_receipt_state"),
    )

    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(12), default="pending")
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class DeferredProjectChatReceipt(Base):
    """Owner-visible reminder for a claimed request, never a new send."""

    __tablename__ = "deferred_project_chat_receipts"
    __table_args__ = (
        ForeignKeyConstraint(["project_id", "request_id"],
                             ["project_chat_receipts.project_id", "project_chat_receipts.request_id"],
                             ondelete="CASCADE"),
        UniqueConstraint("project_id", "request_id"),
        Index("ix_deferred_receipts_project_id", "project_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(Integer)
    request_id: Mapped[str] = mapped_column(String(36))
    question: Mapped[str] = mapped_column(Text)
    filename: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ProjectSpecDraft(Base):
    """Local unsent text, excluded from plan input and synchronization."""
    __tablename__ = "project_spec_drafts"

    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger)
    content: Mapped[dict] = mapped_column(JSON)


class ProjectChatDraft(Base):
    """Owner-visible composer snapshot; writing it does not dispatch chat."""

    __tablename__ = "project_chat_drafts"

    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger)
    text: Mapped[str] = mapped_column(Text)
    delivery: Mapped[dict | None] = mapped_column(JSON)


class ProjectSpecUpload(Base):
    """Local bytes awaiting explicit import into the project's brief."""
    __tablename__ = "project_spec_uploads"

    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(500))
    data: Mapped[bytes] = mapped_column(LargeBinary)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ProjectComposerFile(Base):
    """Unsent local Desktop files, before a chat delivery is created."""
    __tablename__ = "project_composer_files"

    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(500))
    size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    data: Mapped[bytes] = mapped_column(LargeBinary)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ProjectChatAttachmentDraft(Base):
    """One local outgoing attachment per project, bound to its draft delivery."""

    __tablename__ = "project_chat_attachment_drafts"

    project_id: Mapped[int] = mapped_column(ForeignKey("project_chat_drafts.project_id", ondelete="CASCADE"), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(36))
    sha256: Mapped[str] = mapped_column(String(64))
    data: Mapped[bytes] = mapped_column(LargeBinary)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class GameDesignReceipt(Base):
    """A model attempt is claimed before dispatch and never silently replayed."""

    __tablename__ = "game_design_receipts"

    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    preset_id: Mapped[int] = mapped_column(Integer)
    fingerprint: Mapped[str] = mapped_column(String(64))
    brief: Mapped[dict] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(20), default="running")
    design: Mapped[dict | None] = mapped_column(JSON)
    known_tokens: Mapped[int] = mapped_column(Integer, default=0)
    usage_unknown: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class GamePlanReceipt(Base):
    """Immutable discussion input/result plus separately recorded explicit approval."""

    __tablename__ = "game_plan_receipts"
    __table_args__ = (
        UniqueConstraint("owner_id", "game_id", "revision", name="uq_game_plan_revision"),
    )

    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    game_id: Mapped[str] = mapped_column(String(48))
    revision: Mapped[int] = mapped_column(Integer)
    fingerprint: Mapped[str] = mapped_column(String(64))
    engine: Mapped[str] = mapped_column(String(20))
    dimension: Mapped[str | None] = mapped_column(String(2))
    base_request_id: Mapped[str | None] = mapped_column(String(36))
    brief: Mapped[str] = mapped_column(Text)
    team: Mapped[list] = mapped_column(JSON)
    parent_request_id: Mapped[str | None] = mapped_column(String(36))
    feedback: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(24), default="running")
    text: Mapped[str | None] = mapped_column(Text)
    digest: Mapped[str | None] = mapped_column(String(64))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    responses: Mapped[list] = mapped_column(JSON, default=list)
    calls: Mapped[list] = mapped_column(JSON, default=list)
    runtime: Mapped[dict] = mapped_column(JSON, default=dict)
    known_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    usage_unknown: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ProjectGuidance(Base):
    """Owner guidance for the current run, independent of chat and approvals."""

    __tablename__ = "project_guidance"
    __table_args__ = (
        UniqueConstraint("project_id", "request_id", name="uq_project_guidance_request"),
        Index("ix_project_guidance_scope", "project_id", "scope", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    request_id: Mapped[str] = mapped_column(String(36))
    scope: Mapped[str] = mapped_column(String(36))
    text: Mapped[str] = mapped_column(Text)
    delivered_step: Mapped[int | None] = mapped_column(Integer)


class AgentMessage(Base):
    __tablename__ = "agent_messages"
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("agent_configs.id", ondelete="CASCADE"), index=True)
    media_id: Mapped[int | None] = mapped_column(ForeignKey("project_media.id", ondelete="SET NULL"))
    sender_name: Mapped[str] = mapped_column(String(100))
    target_name: Mapped[str] = mapped_column(Text)
    channel: Mapped[str] = mapped_column(String(10))
    content: Mapped[str] = mapped_column(Text)
    is_ui_cleared: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    step_title: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class TaskLog(Base):
    __tablename__ = "task_logs"
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("agent_configs.id", ondelete="CASCADE"), index=True)
    sender_name: Mapped[str | None] = mapped_column(String(100))
    is_ui_cleared: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    operation: Mapped[str] = mapped_column(String(30))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    duration_seconds: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(20))
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cache_read_tokens: Mapped[int | None] = mapped_column(Integer)
    cache_write_tokens: Mapped[int | None] = mapped_column(Integer)
    usage_unknown: Mapped[bool | None] = mapped_column(Boolean)



class RecoveryDelivery(Base):
    __tablename__ = "recovery_deliveries"

    message_id: Mapped[int] = mapped_column(ForeignKey("agent_messages.id", ondelete="CASCADE"), primary_key=True)
    event: Mapped[str] = mapped_column(String(32))


class CommitState(Base):
    __tablename__ = "commit_states"

    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    commit_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    state: Mapped[dict] = mapped_column(JSON)
