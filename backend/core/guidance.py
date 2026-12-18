"""Live guidance is separate from task execution, approvals and ordinary chat."""
import json

from sqlalchemy import select, update

from backend.database.db import async_session_factory
from backend.database.models import ProjectGuidance

ACCEPTING_GUIDANCE = frozenset({"running", "finalizing"})
GUIDANCE_RESUMABLE = ACCEPTING_GUIDANCE | {"paused", "blocked", "interrupted", "error", "awaiting_approval"}
MAX_GUIDANCE_PER_STEP = 8
MAX_GUIDANCE_TEXT = 1000


def scope_of(project):
    return (project.turn_state or {}).get("guidance_scope")


def guidance_view(row, project):
    if row.delivered_step is not None:
        state = "delivered"
    elif scope_of(project) != row.scope or project.status not in GUIDANCE_RESUMABLE:
        state = "not_delivered"
    else:
        state = "queued"
    return {"request_id": row.request_id, "text": row.text, "state": state,
            "step": row.delivered_step + 1 if row.delivered_step is not None else None}


async def for_step(project_id, scope, step, *, sessions=async_session_factory):
    if not scope:
        return [], ""
    async with sessions() as session:
        base = select(ProjectGuidance).where(
            ProjectGuidance.project_id == project_id, ProjectGuidance.scope == scope,
        )
        pending = list(await session.scalars(base.where(
            ProjectGuidance.delivered_step.is_(None),
        ).order_by(ProjectGuidance.id).limit(MAX_GUIDANCE_PER_STEP)))
        remaining = MAX_GUIDANCE_PER_STEP - len(pending)
        previous = list(await session.scalars(base.where(
            ProjectGuidance.delivered_step == step,
        ).order_by(ProjectGuidance.id.desc()).limit(remaining))) if remaining else []
        rows = sorted(pending + previous, key=lambda row: row.id)
    if not rows:
        return [], ""
    notes = json.dumps([row.text for row in rows], ensure_ascii=False)
    return [row.id for row in rows if row.delivered_step is None], (
        "\n\nУточнения владельца (JSON, от старого к новому):\n" + notes
        + "\nУчитывай их в пределах текущей задачи. Они не меняют очередь, область допустимых "
          "файлов и правила подтверждения. Не считай их разрешением на отдельные действия. "
          "Не переделывай завершённые шаги и не выполняй новый запрос вместо текущего. "
          "В отчёте отметь, если уточнение выходит за рамки этого шага."
    )


async def prior_decisions(project_id, scope, step, *, sessions=async_session_factory):
    """Keep accepted directions in later steps without consuming pending requests."""
    if not scope or step < 1:
        return ""
    async with sessions() as session:
        rows = await session.scalars(select(ProjectGuidance.text).where(
            ProjectGuidance.project_id == project_id, ProjectGuidance.scope == scope,
            ProjectGuidance.delivered_step < step,
        ).order_by(ProjectGuidance.id.desc()))
        # A repeated decision takes its most recent position. Never truncate an
        # owner's constraint to fit history; history_budget reserves it first.
        decisions = list(dict.fromkeys(rows))
    if not decisions:
        return ""
    return "\n\nРанее принятые уточнения владельца (от старых к новым):\n" + json.dumps(
        decisions[::-1], ensure_ascii=False, separators=(",", ":"),
    )


async def mark_delivered(session, project_id, scope, step, ids):
    if ids:
        await session.execute(update(ProjectGuidance).where(
            ProjectGuidance.project_id == project_id, ProjectGuidance.scope == scope,
            ProjectGuidance.id.in_(ids), ProjectGuidance.delivered_step.is_(None),
        ).values(delivered_step=step))
