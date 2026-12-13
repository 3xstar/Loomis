from pathlib import Path

from sqlalchemy import case, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.model_performance import saved_tokens
from backend.database.models import AgentConfig, Project, TaskLog
from worker.git_bridge import GitBridge


def history_visible(project, model):
    ranges = (project.history_state or {}).get(model.__tablename__, [])
    if not ranges:
        return true()
    return ~or_(*(model.id.between(start, end) for start, end in ranges))


def project_workspace(project):
    if not project.workspace_path:
        raise ValueError("Рабочая папка не задана.")
    return Path(project.workspace_path).resolve(strict=True)


async def project_git_history(project: Project):
    return await GitBridge(project_workspace(project), project.id).commits()


async def project_statistics(project: Project, session: AsyncSession):
    logs = (select(
        TaskLog.agent_id, func.sum(TaskLog.tokens).label("tokens"),
        func.sum(case((or_(
            TaskLog.operation == "completed_step",
            (TaskLog.operation == "execute") & (TaskLog.status == "success"),
        ), 1), else_=0)).label("completed"),
    ).where(TaskLog.project_id == project.id, history_visible(project, TaskLog),
            TaskLog.operation != "cache_tokens_saved")
        .group_by(TaskLog.agent_id).subquery())
    logged_tokens = func.coalesce(logs.c.tokens, 0)
    rows = (await session.execute(select(
        AgentConfig.id, AgentConfig.name,
        case((AgentConfig.total_tokens_used > logged_tokens, AgentConfig.total_tokens_used), else_=logged_tokens),
        func.coalesce(logs.c.completed, 0), AgentConfig.model,
    ).outerjoin(logs, logs.c.agent_id == AgentConfig.id).where(
        AgentConfig.project_id == project.id
    ).order_by(AgentConfig.id))).all()
    unassigned_tokens = await session.scalar(select(func.coalesce(func.sum(logs.c.tokens), 0)).where(
        logs.c.agent_id.is_(None)
    ))
    total = unassigned_tokens + sum(row[2] for row in rows)
    completed = sum(row[3] for row in rows)
    duration, steps, savings = (await session.execute(select(
        func.coalesce(func.sum(TaskLog.duration_seconds), 0),
        func.coalesce(func.sum(case((TaskLog.operation == "completed_step", 1), else_=0)), 0),
        saved_tokens(),
    ).where(TaskLog.project_id == project.id, history_visible(project, TaskLog)))).one()
    return {
        "total_tokens": total,
        "duration_seconds": duration,
        "completed_steps": steps,
        "tokens_saved": savings,
        "agents": [
            {"agent_id": agent_id, "name": name, "model": model, "tokens": tokens, "completed_tasks": tasks,
             "contribution_percent": round(100 * tasks / completed, 2) if completed else 0}
            for agent_id, name, tokens, tasks, model in rows
        ],
    }


COMPLETION_SUMMARY_KEY = "completion_summary"


async def collect_completion_summary(project: Project, session: AsyncSession):
    stats = await project_statistics(project, session)
    commits = None
    try:
        if (project_workspace(project) / ".git").exists():
            commits = len(await project_git_history(project))
    except (ValueError, OSError, RuntimeError, TimeoutError):
        pass
    return {
        "name": project.name,
        "duration_seconds": round(stats["duration_seconds"]),
        "total_tokens": stats["total_tokens"],
        "commits": commits,
        "local_url": (project.turn_state or {}).get("result_local_url"),
    }
