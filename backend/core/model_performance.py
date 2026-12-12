import json
import re
from datetime import timedelta
from hashlib import sha256

from sqlalchemy import case, delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from backend.database.db import async_session_factory
from backend.database.models import ModelLeaderboard, ResponseCache, TaskLog, utc_now
from worker.adapters import CLI_PROVIDERS
from worker.adapters.api_adapter import api_model_key


def model_key(provider, model, settings):
    if provider.lower() in CLI_PROVIDERS:
        return f"{provider.lower()}::{model}"
    return api_model_key(model, settings, provider)


def upsert(session, table):
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    return insert(table)


async def record_model_result(session, config, success, latency_ms):
    row = ModelLeaderboard
    now = utc_now()
    insert = upsert(session, row).values(
        model_key=model_key(config.provider, config.model, config.settings), model_name=config.model,
        success_count=int(success), error_count=int(not success),
        avg_latency_ms=latency_ms if success else 0.0,
        reliability_score=100.0 if success else 80.0, updated_at=now,
    )
    await session.execute(insert.on_conflict_do_update(
        index_elements=[row.model_key],
        set_={
            "success_count": row.success_count + int(success),
            "error_count": row.error_count + int(not success),
            "avg_latency_ms": ((row.avg_latency_ms * row.success_count + latency_ms) /
                               (row.success_count + 1)) if success else row.avg_latency_ms,
            "reliability_score": row.reliability_score * 0.8 + (20.0 if success else 0.0),
            "updated_at": now,
        },
    ))


async def rank_configs(configs):
    if not configs:
        return []
    keys = {config.id: model_key(config.provider, config.model, config.settings) for config in configs}
    async with async_session_factory() as session:
        rows = await session.scalars(select(ModelLeaderboard).where(ModelLeaderboard.model_key.in_(set(keys.values()))))
        scores = {row.model_key: (-row.reliability_score, row.avg_latency_ms or float("inf")) for row in rows}
    return sorted(configs, key=lambda config: scores.get(keys[config.id], (-100.0, float("inf"))))


async def select_best_planner(agents, spec_length):
    candidates = [agent for agent in agents if agent.enabled and agent.agent_role_type != "image_gen"]
    if not candidates:
        return None
    keys = {agent.id: model_key(agent.provider, agent.model, agent.settings) for agent in candidates}
    async with async_session_factory() as session:
        rows = await session.scalars(select(ModelLeaderboard).where(ModelLeaderboard.model_key.in_(set(keys.values()))))
        history = {row.model_key: row for row in rows}
        errors = await session.execute(
            select(TaskLog.agent_id, func.count()).where(
                TaskLog.agent_id.in_(keys),
                TaskLog.started_at >= utc_now() - timedelta(hours=24),
                TaskLog.status.in_({"error", "rate_limit", "timeout", "network_error"}),
            ).group_by(TaskLog.agent_id)
        )
        recent = dict(errors.all())

    def score(agent):
        tags = set(re.findall(r"[a-z0-9]+", agent.model.lower()))
        fast = tags & {"flash", "mini", "nano", "lite", "haiku"}
        flagship = tags & {"sol", "codex", "opus", "sonnet", "pro", "o3", "o4"}
        flagship = flagship or re.search(r"\bgpt[-_. ]?[56](?!\d)", agent.model, re.I)
        priority = 10 if fast else 40 if flagship else 0
        if spec_length > 1500 and fast:
            priority -= 10
        row = history.get(keys[agent.id])
        if row:
            attempts = row.success_count + row.error_count
            priority += 20 * (row.success_count + 2) / (attempts + 4)
            priority += row.reliability_score / 10
        else:
            priority += 20
        return priority - min(30, 10 * recent.get(agent.id, 0))

    return max(candidates, key=score)


def prompt_digest(key, system_prompt, user_prompt, *, operation, temperature, max_tokens):
    payload = [key, operation, temperature, max_tokens, system_prompt, user_prompt]
    return sha256(json.dumps(payload, ensure_ascii=False).encode("utf-8")).hexdigest()


def saved_tokens():
    return func.coalesce(func.sum(case((TaskLog.operation == "cache_tokens_saved", TaskLog.tokens))), 0)


async def cached_response(session, digest, project_id, agent_id):
    hit = (await session.execute(select(ResponseCache.response_text, ResponseCache.response_tokens).where(
        ResponseCache.prompt_hash == digest, ResponseCache.created_at > utc_now() - timedelta(hours=24),
    ))).one_or_none()
    if hit is None:
        return None
    session.add(TaskLog(project_id=project_id, agent_id=agent_id, operation="cache_tokens_saved",
                        duration_seconds=0, status="success", tokens=hit.response_tokens))
    return hit.response_text


async def cache_response(session, digest, key, result):
    row = ResponseCache
    now = utc_now()
    expired = now - timedelta(hours=24)
    await session.execute(delete(row).where(row.created_at <= expired))
    insert = upsert(session, row).values(
        prompt_hash=digest, model_key=key, response_text=result.message,
        response_tokens=result.tokens, created_at=now,
    )
    await session.execute(insert.on_conflict_do_nothing(index_elements=[row.prompt_hash]))
