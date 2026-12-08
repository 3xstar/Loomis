"""Required team slots and portable development progress."""

import asyncio
import re
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select

from backend.core.council import STEP_LINE, scheduled_steps
from backend.database.models import AgentConfig, TaskLog


class TeamSlot(BaseModel):
    slot: int = Field(ge=1)
    category: Literal["universal", "image"]
    requires_tools: bool
    original_name: str
    current_name: str | None = None


def roster_locked(project):
    return bool(project.approved_plan_digest or project.team_slots or project.status in {
        "running", "finalizing", "review_pending", "completed",
    })


def category(model):
    return "image" if model.agent_role_type == "image_gen" else "universal"


def supports_tools(model):
    config = getattr(model, "config_json", None)
    if config is None:
        config = model.settings or {}
    # Both CLI agents and the API adapter (including its JSON fallback) execute tools.
    declared = config.get("supports_tools")
    return category(model) == "universal" and (declared is None or declared is True)


def compatible(slot, model):
    return category(model) == slot["category"] and (not slot["requires_tools"] or supports_tools(model))


def team_slot(index, name, kind, tools):
    return TeamSlot(slot=index, category=kind, requires_tools=tools, original_name=name).model_dump()


def capture_slots(configs):
    enabled = [agent for agent in configs if agent.enabled is not False]
    return [team_slot(index, agent.name, category(agent), supports_tools(agent))
            for index, agent in enumerate(enabled, 1)]


def missing_slots(slots, configs):
    active = {agent.name: agent for agent in configs if agent.enabled is not False}
    missing = []
    for slot in slots:
        agent = active.get(slot.get("current_name") or slot["original_name"])
        if agent is None or not compatible(slot, agent):
            missing.append(slot)
    return missing


async def project_agents(session, project_id):
    return list(await session.scalars(select(AgentConfig).where(
        AgentConfig.project_id == project_id,
    ).order_by(AgentConfig.id)))


async def legacy_plan(project):
    if project.plan_content:
        return project.plan_content
    if project.workspace_path:
        path = Path(project.workspace_path).resolve() / "PLAN.md"
        if path.resolve() == path and path.is_file():
            try:
                return await asyncio.to_thread(path.read_text, encoding="utf-8-sig")
            except (OSError, UnicodeError):
                pass
    return ""


async def required_slots(session, project, configs):
    if project.team_slots or not roster_locked(project):
        return project.team_slots or []
    plan = await legacy_plan(project)
    steps = scheduled_steps(plan)
    kinds = {}
    for name, target, task in steps:
        image_task = re.search(r"(?:изображени|иллюстраци|image|illustration)", task, re.I)
        image_file = Path(target).suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif"}
        kinds.setdefault(name, "image" if image_task and image_file else "universal")
    if not kinds:
        history = await session.scalars(select(TaskLog.sender_name).where(
            TaskLog.project_id == project.id, TaskLog.operation == "completed_step",
            TaskLog.sender_name.is_not(None),
        ).order_by(TaskLog.id))
        kinds.update(dict.fromkeys(history, "universal"))
    agents = {agent.name: agent for agent in configs}
    if not kinds:
        universal = next((agent.name for agent in configs if agent.enabled and category(agent) == "universal"), "")
        kinds[universal] = "universal"
    return [
        team_slot(index, name, category(agents[name]) if name in agents else kind,
                  supports_tools(agents[name]) if name in agents else kind == "universal")
        for index, (name, kind) in enumerate(kinds.items(), 1)
    ]


def replace_slot(project, slots, slot, agent):
    old_name = slot.get("current_name") or slot["original_name"]
    plan = project.plan_content
    if old_name and old_name != agent.name and plan:
        aliases = {item.get("current_name") or item["original_name"] for item in slots}
        names = "|".join(re.escape(name) for name in sorted(filter(None, aliases), key=len, reverse=True))
        mention = re.compile(rf"(?<![\w@])@({names})(?![\w-])")

        def replace(match):
            assignee, path, task = match.groups()
            if assignee.strip() == old_name:
                assignee = agent.name + " "
            task = mention.sub(lambda ref: "@" + agent.name if ref[1] == old_name else ref[0], task)
            return f"- [loomis] @{assignee}|{path}|{task}"

        changed = STEP_LINE.sub(replace, plan)
        if changed != plan:
            digest = sha256(changed.encode("utf-8")).hexdigest()
            project.plan_content = changed
            project.plan_digest = digest
            if project.approved_plan_digest:
                project.approved_plan_digest = digest
            state = dict(project.turn_state or {})
            steps = scheduled_steps(plan)
            index = state.get("plan_step", 0)
            if state and index < len(steps) and steps[index][0] == old_name:
                recovery = dict(state.get("recovery") or {})
                for key in ("worker_dispatch", "failed_agents", "resume_context", "tool_state"):
                    recovery.pop(key, None)
                if handoff := state.get("handoff"):
                    state["handoff"] = [agent.id, handoff[1]]
                state.update(retry_agent=None, pending_question=None,
                             pending_failover=None, recovery=recovery or None)
                project.turn_state = state
    project.team_slots = [
        {**item, "current_name": agent.name} if item["slot"] == slot["slot"] else item for item in slots
    ]


def read_slots(value):
    if not isinstance(value, list) or not value:
        return None
    try:
        slots = [TeamSlot.model_validate(item, strict=True).model_dump() for item in value]
    except ValidationError:
        raise ValueError("Некорректные слоты команды в манифесте проекта.") from None
    if [item["slot"] for item in slots] != list(range(1, len(slots) + 1)):
        raise ValueError("Некорректные слоты команды в манифесте проекта.")
    return slots
