"""Offline regression cases for the Windows final acceptance loop."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.core import desktop_acceptance as acceptance
from backend.core import orchestrator as core
from test_first_step import desktop, write

TASK = ("Финальная приёмка: развернуть базу через sqlcmd, выполнить dotnet build, запустить WPF. "
        "Пройти сценарии, устранить выявленные дефекты и проверить ссылку на GitHub.")
EXTERNAL = "Отсутствует доступный экземпляр SQL Server. Проверка сценариев и GitHub не подтверждена."
PLAN = "- [loomis] @Builder | - | Подготовить приложение\n- [loomis] @Builder | - | " + TASK


def evidence(tree="current"):
    return [dict(scope="dotnet_build", status="passed", tree_id=tree,
                 evidence="dotnet_release", release_dir=".loomis/builds/0123456789ab"),
            dict(scope="sql_review", status="passed", tree_id=tree, evidence="localdb",
                 tables=1, rows=2, files=["database/schema.sql"])]


@pytest.mark.parametrize("problem", ["manual", "failed", "no_sql", "no_release", "stale", "empty"])
def test_no_inferred_acceptance(problem):
    records = evidence()
    if problem == "manual":
        records[1]["evidence"] = "user_confirmed"
    elif problem == "failed":
        records.append({"scope": "configured", "status": "failed"})
    elif problem == "no_sql":
        records.pop()
    elif problem == "no_release":
        records[0].pop("release_dir")
    elif problem == "stale":
        records[0]["tree_id"] = "other"
    else:
        records[1]["tables"] = 0
    assert not acceptance.local_report(records)


@pytest.mark.parametrize("reason,allowed", [
    (EXTERNAL, True), ("Исчерпаны автопродолжения шага.", True),
    ("Не найден GitHub, приложение падает.", False), ("SQL Server вернул ошибку 547.", False),
    ("[input] Нет ключа GitHub", False), ("SQL Server отклонил вход", False),
    ("Не удалось подключиться к SQL Server. Не работает сохранение.", False),
])
def test_resume_filters(reason, allowed):
    state = dict(plan_step=1, recovery=dict(pause_code="failover_unavailable", pause_reason=reason))
    project = SimpleNamespace(separate_review=False, turn_state=state, plan_content=PLAN)
    assert acceptance.resume_candidate(project) is allowed
    for change in [" Добавить модель.", " Реализовать окно.", " Исправить расчёт."]:
        project.plan_content = PLAN + change
        assert not acceptance.resume_candidate(project)
    project.plan_content = PLAN
    state["recovery"]["pause_code"] = "provider_outcome_unknown"
    assert not acceptance.resume_candidate(project)


@pytest.mark.parametrize("case", ["blocked", "limit", "resume", "confirm_only", "failed", "defect", "missing",
                                  "outside", "manual", "unknown", "stale", "probe"])
def test_host_verification_controls_final_step(desktop, monkeypatch, case):
    d = desktop
    d.project.plan_content = PLAN
    d.project.autonomy_mode = "autonomous"
    monkeypatch.setattr(core, "autonomous_desktop", lambda project: case != "outside")
    calls = []

    async def verify(command, workspace, *args, results, **kwargs):
        tree = core.workspace_snapshot(workspace)[0]
        results.extend(evidence(tree if case != "stale" else "old"))
        calls.append(tree)
        if case == "confirm_only":
            results[1]["evidence"] = "user_confirmed"
        if case == "failed":
            results[0].update(status="unavailable")
            return "Release", "SDK unavailable"
        return "Release", None

    monkeypatch.setattr(core, "verify_workspace", verify)

    async def run():
        await d.start(False)
        for name in ["App.xaml", "App.csproj", "database/schema.sql"]:
            if case == "missing" and name.endswith(".sql"):
                continue
            path = d.tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("test")
        d.runtime.plan_step = 1
        d.runtime.recovery = None
        await d.engine.begin_turn(d.project, d.runtime, "turn")
        reason = EXTERNAL if case != "defect" else "Отсутствует SQL Server. Приложение падает."
        response = "Сделано: подготовлен отчёт.\nLOOMIS_BLOCKED: " + reason
        d.script[:] = [write("docs/testing.md", "journal"), response]
        if case == "resume":
            d.runtime.recovery.update(pause_code="failover_unavailable", pause_reason=EXTERNAL)
            d.project.turn_state = d.runtime.snapshot()
            await d.engine.prepare_resume(d.project, d.runtime)
            d.script.clear()
        if case == "limit":
            d.runtime.continuations = core.MAX_STEP_CONTINUATIONS
            d.script[:] = ["STEP_CONTINUE: проверить SQL Server и GitHub"]
        if case == "manual":
            d.project.separate_review = True
        if case == "probe":
            msg = "Клиент sqlcmd запустился, но подключиться к SQL Server не удалось."
            d.script.clear()
            monkeypatch.setattr(core.ProjectAgent, "run_with_spec_images",
                                AsyncMock(return_value=core.AgentResult("tool_blocked", msg)))
        if case == "unknown":
            monkeypatch.setattr(core.ProjectAgent, "run_with_spec_images",
                                AsyncMock(return_value=core.AgentResult("outcome_unknown", "unknown")))
        await d.engine.turn(d.project, [d.agent], d.runtime)
        if case in ("blocked", "limit", "resume", "probe"):
            assert len(calls) == 1 and not d.script, d.engine.status.call_args
            d.engine.announce_review.assert_awaited_once()
            assert d.runtime.plan_step == 2 and d.runtime.verification_results[-1]["local_acceptance"]
            assert "Полная приёмка не подтверждена" in d.engine.message.await_args.args[4]
        else:
            assert len(calls) == int(case in {"confirm_only", "failed", "stale"})
            assert d.runtime.plan_step == 1 and not d.engine.announce_review.called
            assert d.engine.status.await_args.args[1] == "paused"
        if case not in {"limit", "resume", "unknown", "probe"}:
            assert (d.tmp_path / "docs/testing.md").read_text() == "journal"
    asyncio.run(run())



@pytest.mark.parametrize("case", ["metadata", "incomplete", "password", "stalled"])
def test_readme_pending_owner_facts(desktop, monkeypatch, case):
    d = desktop
    d.project.plan_content = PLAN.replace("| - |", "| README.md |", 1)
    d.project.autonomy_mode = "autonomous"
    monkeypatch.setattr(core, "autonomous_desktop", lambda project: True)
    doc = "Нет скриншотов и сведений об авторе."
    if case != "incomplete":
        doc += " Запуск через dotnet run. Установить SQL Server."

    async def run():
        await d.start(False)
        response = "LOOMIS_BLOCKED: [input] Укажите автора и предоставьте скриншоты."
        if case == "password":
            response += " Не хватает пароля."
        if case == "stalled":
            d.runtime.continuations = core.MAX_STEP_CONTINUATIONS - 1
            response = "STEP_CONTINUE: Скриншоты и автор"
            d.script[:] = [write("README.md", doc), response, response]
        else:
            d.script[:] = [write("README.md", doc), response]
        await d.engine.turn(d.project, [d.agent], d.runtime)
        if case in ("metadata", "stalled"):
            assert d.runtime.plan_step == 1 and await d.bridge.head()
        else:
            assert d.engine.status.await_args.kwargs["pause_code"] == "input_required"
        assert (d.tmp_path / "README.md").read_text(encoding="utf-8") == doc
    asyncio.run(run())


def test_missing_posix_command_is_not_a_sql_verdict():
    text = "STEP_CONTINUE: [лимит команд]\n- run_command uname -s: Tool error: Tool not found: uname"
    assert acceptance.acceptance_impasse(text, True)
    assert not acceptance.acceptance_impasse(text, False)
    assert not acceptance.acceptance_impasse(text + "\nОшибка SQL 547", True)
