"""Accounting, final review and UI labels: no live provider calls."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
import yaml

from backend.api.projects import dashboard_usage
from backend.bot.delivery import completion_summary
from backend.core.model_router import estimate_step_complexity
from backend.core.orchestrator import count_tokens, is_review_step
from backend.database.db import async_session_factory
from backend.database.models import AgentConfig, Project, User, UserModelPreset
from worker.adapters import cli_adapter


@pytest.mark.parametrize("aliases,explicit,expected", [
    (1, None, [110]), (2, None, [0, 0]), (2, 1, [110, 0]), (2, 2, [0, 110]),
])
def test_one_charge_has_at_most_one_preset(aliases, explicit, expected):
    async def run():
        async with async_session_factory() as session:
            user = User(id=1)
            session.add_all([user, User(id=2)])
            await session.flush()
            session.add(Project(id=1, name="test", owner_id=1))
            await session.flush()
            for idx in range(1, aliases + 2):
                session.add(UserModelPreset(
                    id=idx, name=f"model {idx}", owner_id=1 if idx <= aliases else 2,
                    adapter_type="openai_api", config_json={
                        "model": "demo", "base_url": f"http://127.0.0.1:{7900+idx}/v1"},
                ))
            await session.flush()
            agent = AgentConfig(id=1, project_id=1, provider="openai_api", name="Maker",
                                model="demo", settings={}, preset_id=explicit)
            session.add(agent)
            await session.flush()
            await count_tokens(session, 1, agent, 110)
            await session.commit()
            values = list(await session.scalars(select(UserModelPreset.total_tokens_used)
                                                .order_by(UserModelPreset.id)))
            assert values == expected + [0]
            assert (await dashboard_usage(session, user))["total_tokens"] == 110

    asyncio.run(run())


def turn(key, usage=None):
    event = {"type": "turn.completed", "request_id": key}
    if usage is not None:
        event["usage"] = {"total_tokens": usage}
    return event


@pytest.mark.parametrize("events,total,unknown", [
    ([turn("a", 110), turn("b")], 110, True),
    ([turn("a"), turn("b", 110)], 110, True),
    ([turn("a", 110), turn("a")], 110, False),
    ([turn("a"), turn("a", 110), turn("a", 110)], 110, False),
    ([turn("a", 110), turn("b"), {"type": "result", "usage": {"total_tokens": 320}}], 320, False),
    ([turn("a", 110), turn("b"), {"type": "usage.updated", "usage": {"total_tokens": 110}}], 110, True),
    ([turn("a", 110), turn("b"), {"type": "usage.cumulative", "usage": {"total_tokens": 210}}], 210, True),
    ([turn("a", 110), turn("b"), {"type": "usage.updated", "usage": {"total_tokens": 95}}], 110, True),
    ([turn("a", 110), turn("b"), {"type": "usage.updated", "usage": {"total_tokens": 110}},
      turn("b", 100)], 210, False),
    ([turn("a", 110), turn("b"), {"type": "usage.updated", "usage": {"total_tokens": 110}},
      {"type": "result", "usage": {"total_tokens": 210}}], 210, False),
    ([turn("a", 110), turn("b"), {"type": "result", "usage": {"total_tokens": 95}}], 110, True),
    ([turn("a", 110), {"type": "item.completed", "item": {"type": "agent_message", "text": "OK"}}],
     110, False),
    ([turn("a", 110), {"type": "turn.completed"}], 110, True),
    ([turn("a"), turn("b")], 0, True),
])
def test_unknown_turn_does_not_turn_partial_usage_into_an_exact_charge(
        monkeypatch, tmp_path, events, total, unknown):
    lines = "\n".join(map(json.dumps, events))
    monkeypatch.setattr(cli_adapter, "run_shell", AsyncMock(return_value=(0, lines, "")))
    result = asyncio.run(cli_adapter.CliAgent("mock").execute_task("test", tmp_path, 10))
    assert result.status == "success"
    assert result.tokens == total and result.accounting().usage_unknown is unknown


@pytest.mark.parametrize("title", [
    "Финальная приёмка: проверь запуск по ТЗ",
    "Финальная приемка. Сверить критерии по ТЗ",
    "Финальная приёмка: проверь запуск без правок файлов",
])
def test_final_acceptance_means_review_when_no_edits_requested(title):
    assert estimate_step_complexity(title, "", []) == "review"
    assert is_review_step([("Dev", "-", title)], 0, False)


@pytest.mark.parametrize("action", ["исправить дефекты", "устрани ошибки", "обнови файл"])
def test_acceptance_with_repairs_is_not_a_read_only_task(action):
    title = "Финальная приёмка: проверить запуск и " + action
    assert not is_review_step([("Dev", "-", title)], 0, False)


def test_duration_label_describes_sum_of_calls():
    ui = Path(__file__).resolve().parents[1] / "desktop" / "ui"
    for filename in ("app.js", "index.html", "i18n.js"):
        text = (ui / filename).read_text(encoding="utf-8")
        assert "Время вызовов агентов" in text
    assert "Agent call time" in (ui / "i18n.js").read_text(encoding="utf-8")
    summary = completion_summary(dict(name="test", duration_seconds=71, commits=2,
                                      total_tokens=1, local_url=None))
    assert "Время вызовов агентов: 00:01:11" in summary


def test_compose_log_examples_only_use_services():
    project = Path(__file__).resolve().parents[1]
    services = yaml.safe_load((project / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    for filename in ("README.ru.md", "README.md"):
        lines = (project / filename).read_text(encoding="utf-8").splitlines()
        examples = [line.split()[4:] for line in lines if line.startswith("docker compose logs -f ")]
        assert examples and all(s and set(s) <= services.keys() for s in examples)
