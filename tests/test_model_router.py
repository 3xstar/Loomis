import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.core.council import COMPACT_PLAN, scheduled_steps, starting_council
from backend.core.model_router import (
    assign_plan_steps, estimate_step_complexity, record_step_result, route_plan, score_model_capability,
)
from backend.database.models import ModelStepStats


@pytest.mark.parametrize(("title", "description", "paths", "expected"), [
    ("Спроектировать БД", "Добавить миграции", ["backend/models.py"], "high"),
    ("Изменить слой хранения", "", [r"backend\alembic\versions\001.py"], "high"),
    ("Авторизация", "Добавить CSS для формы", [], "high"),
    ("Изменить страницу", "", ["static/app.js"], "routine"),
    ("Разработать UI", "Управлять состоянием формы и таймерами", ["static/app.js"], "high"),
    ("Связать страницу с сервером", "Подключить WebSocket", ["static/client.mjs"], "high"),
    ("Загрузить данные", "Вызвать API", "static/data.js", "high"),
    ("Базовый CRUD", "", [], "routine"),
    ("Подготовить импорт CSV", "Нормализовать поля", [], "standard"),
    ("Финальная приёмка", "Запустить интеграционные тесты", [], "review"),
])
def test_estimate_step_complexity(title, description, paths, expected):
    assert estimate_step_complexity(title, description, paths) == expected


def profile(model, runs=0, clean=0, provider="openai_api"):
    return score_model_capability(model, provider, ModelStepStats(runs=runs, clean_successes=clean))


def owners(plan):
    return [name for name, _, _ in scheduled_steps(plan)]


@pytest.mark.parametrize("runs,fast_clean,strong_clean,expected", [
    (0, 0, 0, ["Fast", "Strong", "Strong", "Fast"]),
    (1, 0, 1, ["Fast", "Strong", "Strong", "Fast"]),
    (4, 0, 4, ["Fast", "Strong", "Strong", "Fast"]),
    (5, 2, 5, ["Strong"] * 4),
    (5, 3, 5, ["Fast", "Strong", "Strong", "Fast"]),
    (50, 0, 50, ["Strong"] * 4),
    (50, 50, 0, ["Fast"] * 4),
])
def test_history_by_task_class(runs, fast_clean, strong_clean, expected):
    profiles = {"Fast": profile("flash", runs, fast_clean), "Strong": profile("o3", runs, strong_clean)}
    tasks = ["app.css | Оформить таблицу", "- | Импорт CSV", "- | Миграция БД", "- | Финальная приёмка"]
    assert [owners(assign_plan_steps(f"- [loomis] @Fast | {task}", profiles))[0] for task in tasks] == expected


@pytest.mark.parametrize("case", ["valid", "empty", "exact", "criteria", "check", "artist"])
def test_small_edit_plan(tmp_path, case):
    (tmp_path / ".loomis").mkdir()
    (tmp_path / ".gitignore").touch()
    if case != "empty":
        (tmp_path / "app.css").touch()
    plan = (f"{COMPACT_PLAN}\nКритерии: заголовок синий.\n"
            "- [loomis] @Dev | app.css | Изменить цвет заголовка.\n"
            "- [loomis] @Dev | - | Финальная приёмка. Проверить цвет заголовка.")
    if case == "criteria":
        plan = plan.replace("Критерии: заголовок синий.", "")
    if case == "check":
        plan = plan.replace("Проверить цвет заголовка.", "")
    if case == "artist":
        plan = plan.replace("@Dev | app.css", "@Artist | icon.png")
    calls = []

    async def ask(prompt, context):
        calls.append(prompt)
        return SimpleNamespace(status="success", message=plan)

    council = starting_council(
        tmp_path, [("Dev", SimpleNamespace(ask_question=ask)), ("Artist", None)],
        spec="Изменить цвет заголовка в app.css.", autonomy_mode="manual",
        artists={"Artist"}, target_commit_count=2 if case == "exact" else 1,
    )
    if case == "valid":
        assert asyncio.run(council).endswith(plan)
        assert len(calls) == 1 and COMPACT_PLAN in calls[0]
    else:
        with pytest.raises(ValueError, match="Исправь план"):
            asyncio.run(council)
        assert (COMPACT_PLAN in calls[0]) == (case not in {"empty", "exact"})


def test_capability_priors_and_exploration():
    assert profile("gpt-6.2-sol").base == 0.85
    fast = profile("gpt-5-mini")
    assert (fast.tier, fast.base, fast.routine_base) == (3, 0.45, 0.90)
    assert profile("o1", provider="ollama").tier == 2
    assert profile("new-model").base == 0.65
    assert profile("new-model").exploration_bonus > profile("new-model", 4, 0).exploration_bonus > 0
    assert profile("new-model", 5, 0).exploration_bonus == 0
    assert profile("new-model", 5, 4).adjustment > profile("new-model", 5, 1).adjustment


def test_routes_high_standard_routine_and_final_review():
    profiles = {"Strong": profile("o3"), "Custom": profile("new-model"), "Fast": profile("gemini-flash")}
    plan = (
        "- [loomis] @Fast | - | Спроектировать архитектуру проекта.\n"
        "- [loomis] @Fast | - | Подготовить импорт CSV.\n"
        "- [loomis] @Strong | static/app.css | Оформить таблицу.\n"
        "- [loomis] @Image | illustration.png | Иллюстрация.\n"
        "- [loomis] @Fast | - | Финальная приёмка. Запустить тесты и исправить дефекты."
    )
    assert owners(assign_plan_steps(plan, profiles, {"Image"})) == ["Strong", "Custom", "Fast", "Image", "Strong"]
    del profiles["Strong"]
    assert owners(assign_plan_steps(plan, profiles, {"Image"})) == ["Custom", "Custom", "Fast", "Image", "Custom"]


def test_adds_separate_review_when_needed_and_balances_same_tier():
    routine = "- [loomis] @Fast | docs/readme.md | Документация."
    strong = profile("o4")
    assert owners(assign_plan_steps(routine, {"Fast": profile("flash"), "Strong": strong})) == ["Fast", "Strong"]
    plan = f"{COMPACT_PLAN}\n{routine}"
    assert owners(assign_plan_steps(plan, {"Fast": strong, "Other": strong})) == ["Fast", "Other"]
    assert owners(assign_plan_steps("\n".join([routine] * 4), {"Fast": strong, "Other": strong})) == [
        "Fast", "Other", "Fast", "Other",
    ]
    assert assign_plan_steps(plan, {"Fast": profile("flash")}) == plan


def test_routes_using_persisted_clean_success_rate():
    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as connection:
                await connection.run_sync(ModelStepStats.__table__.create)
            sessions = async_sessionmaker(engine)
            agents = [SimpleNamespace(name=name, model=model, provider="openai_api", settings={},
                                      agent_role_type="conversational") for name, model in (
                ("First", "gpt-5-mini"), ("Second", "gpt-5-nano"), ("Strong", "o3"),
            )]
            async with sessions.begin() as session:
                await record_step_result(session, agents[0], clean=False)
                await record_step_result(session, agents[1], clean=True)
                await record_step_result(session, agents[1], clean=True)
            async with sessions() as session:
                plan = "- [loomis] @First | static/app.css | Оформить таблицу."
                assert owners(await route_plan(session, plan, agents, {agent.name for agent in agents})) == [
                    "Second", "Strong",
                ]
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_two_commit_project_accepts_two_implementation_steps(tmp_path):
    plan = ("Критерии: собирается WPF, запись читается после изменения.\n"
            "- [loomis] @Dev | - | Создать WPF и решение.\n"
            "- [loomis] @Dev | - | Финальная приёмка. Добавить SQL и проверить проект.")
    prompts = []

    async def ask(prompt, context):
        prompts.append(prompt)
        return SimpleNamespace(status="success", message=plan)

    result = asyncio.run(starting_council(
        tmp_path, [("Dev", SimpleNamespace(ask_question=ask))],
        spec="Учебный склад за два шага.", autonomy_mode="step_by_step", target_commit_count=2,
    ))
    assert result.endswith(plan) and len(prompts) == 1
