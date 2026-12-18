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


async def for_step(project_id, scope, step, *, include_prior=False, sessions=async_session_factory):
    """Read a consistent prompt and delivery IDs. Only new notes count against the batch limit."""
    if not scope:
        return [], ""
    delivered = ProjectGuidance.delivered_step
    accepted = delivered <= step if include_prior else delivered == step
    query = select(ProjectGuidance.id, ProjectGuidance.text, delivered).where(
        ProjectGuidance.project_id == project_id, ProjectGuidance.scope == scope,
        delivered.is_(None) | accepted,
    ).order_by(ProjectGuidance.id)
    pending = []
    notes = {}
    async with sessions() as session:
        for ident, text, delivered_step in await session.execute(query):
            if delivered_step is None:
                if len(pending) >= MAX_GUIDANCE_PER_STEP:
                    continue
                pending.append(ident)
            # A repeated correction can override a different interim choice.
            notes.pop(text, None)
            notes[text] = None
    if not notes:
        return [], ""
    return pending, (
        "\n\nУточнения владельца (JSON, от старого к новому):\n"
        + json.dumps(list(notes), ensure_ascii=False, separators=(",", ":"))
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
