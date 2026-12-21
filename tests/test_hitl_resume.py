import asyncio
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.core import orchestrator as module
from backend.database.models import ProjectGuidance, ProjectMedia, SpecItem
from backend.services import project_sync
from worker.git_bridge import GitBridge


@pytest.mark.parametrize(("text", "intent"), [
    ("Что остановило работу", "question"),
    ("Почему не исправил?", "question"),
    ("Статус?", "question"),
    ("@Architect почему пауза?", "question"),
    ("Готово, исправил ошибку. Давай дальше", "continue"),
    ("Продолжай", "continue"),
    ("Нет, не продолжай", "question"),
    ("Вместо этого обнови страницу", "pivot"),
    ("Сделай новую страницу?", "pivot"),
    ("Починил, но теперь измени цвет", "pivot"),
])
def test_paused_chat_intent(text, intent):
    assert module.paused_chat_intent(text) == intent


@pytest.mark.parametrize("text", [
    "Завершай разработку", "@Architect, переводи в финал!", "Все задачи выполнены, закрывай.",
])
def test_finalize_chat_intent(text):
    assert module.FINALIZE_REQUEST.fullmatch(text)


@pytest.mark.parametrize("text", [
    "Не завершай разработку", "Можно перевести проект в финал?", "Переводи в финал?",
    "Переводи в финал после того, как исправишь тесты",
])
def test_finalize_chat_intent_ignores_questions_and_conditions(text):
    assert not module.FINALIZE_REQUEST.fullmatch(text)


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    factory = async_sessionmaker(db, expire_on_commit=False)

    async def setup():
        async with db.begin() as conn:
            for model in (module.Project, module.AgentConfig, module.AgentMessage, module.TaskLog,
                          module.CommitState, module.RecoveryDelivery, module.User, SpecItem, ProjectMedia, ProjectGuidance):
                await conn.run_sync(model.__table__.create)

    asyncio.run(setup())
    monkeypatch.setattr(module, "async_session_factory", factory)
    monkeypatch.setattr(module, "require_environment", AsyncMock())
    monkeypatch.setattr(module.manager, "publish_status", AsyncMock())
    monkeypatch.setattr(module.manager, "broadcast", AsyncMock())
    yield factory
    asyncio.run(db.dispose())


async def seed(engine, sessions, workspace, status):
    plan = (
        "- [loomis] @Architect | - | Завершённый шаг\n"
        "- [loomis] @Architect | app.py | Старый шаг\n"
        "- [loomis] @Architect | - | Последующий шаг"
    )
    async with sessions() as session:
        project = module.Project(id=17, owner_id=1, name="HITL", workspace_path=str(workspace),
                                 status=status, plan_content=plan)
        project.plan_digest = project.approved_plan_digest = engine.plan_digest(project)
        config = module.AgentConfig(project_id=17, name="Architect", provider="openai",
                                    model="model", settings={}, traffic_state="waiting")
        session.add_all([project, config])
        await session.flush()
        runtime = engine.runtime(17)
        runtime.plan_step = 1
        runtime.handoff = (config.id, "Старый контекст")
        runtime.pending_failover = "Подтвердите передачу"
        runtime.continuations = 3
        runtime.continuation_note = "Устаревший вывод"
        runtime.recovery = {
            "phase": "turn", "pause_reason": "Docker недоступен",
            "tool_state": {str(config.id): {"read_only_streak": 28, "file_hashes": {"app.py": "old"}}},
        }
        project.turn_state = runtime.snapshot()
        await session.commit()
    engine.ask = AsyncMock(side_effect=AssertionError("Unexpected model call"))
    engine.wake = Mock()
    return project


@pytest.mark.parametrize(("source", "expected"), [
    ("paused", "review_pending"), ("blocked", "review_pending"),
    ("review_pending", "review_pending"), ("completed", "completed"),
])
def test_team_chat_finalize_bypasses_agents(sessions, tmp_path, source, expected):
    async def run():
        engine = module.Orchestrator()
        project = await seed(engine, sessions, tmp_path, source)
        engine.announce_review = AsyncMock()
        engine.start_chat_patch = AsyncMock()
        if source == "blocked":
            async with sessions() as session:
                legacy = await session.get(module.Project, project.id)
                legacy.approved_plan_digest = None
                await session.commit()

        [response] = await engine.chat(project.id, "Все задачи выполнены, закрывай", telegram_reply=True)

        assert response["status"] == "success"
        assert response["project_status"] == expected
        assert response["tokens"] == 0
        async with sessions() as session:
            row = await session.get(module.Project, project.id)
            messages = list(await session.scalars(module.select(module.AgentMessage).order_by(module.AgentMessage.id)))
        assert row.status == expected
        assert row.turn_state["plan_step"] == 1
        assert row.turn_state["verification_status"] is None
        assert [(msg.sender_name, msg.content) for msg in messages] == [
            ("User", "Все задачи выполнены, закрывай"),
            ("Loomis", response["message"]),
        ]
        if source in {"paused", "blocked"}:
            assert row.turn_state["recovery"] is None
            assert row.turn_state["handoff"] is None
            engine.announce_review.assert_awaited_once()
        else:
            engine.announce_review.assert_not_awaited()
        engine.ask.assert_not_awaited()
        engine.start_chat_patch.assert_not_awaited()
        engine.wake.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize("bypass_loop_handler", [False, True])
def test_background_step_failure_posts_reason_before_pause(sessions, tmp_path, monkeypatch, bypass_loop_handler):
    async def run():
        engine = module.Orchestrator()
        project = await seed(engine, sessions, tmp_path, "running")
        runtime = engine.runtime(project.id)
        paused = asyncio.Event()
        monkeypatch.setenv("TEST_API_KEY", "dummy-secret")

        async def fail(*args):
            raise LookupError("continuation failed with dummy-secret")

        async def publish_status(project_id, status):
            assert (project_id, status) == (project.id, "paused")
            async with sessions() as session:
                [message] = list(await session.scalars(module.select(module.AgentMessage)))
                assert message.channel == "team_chat" and message.sender_name == "Loomis"
                assert "LookupError: continuation failed with [redacted]" in message.content
                assert "dummy-secret" not in message.content
            paused.set()

        module.manager.publish_status.side_effect = publish_status
        if bypass_loop_handler:
            monkeypatch.setattr(engine, "loop", fail)
        else:
            monkeypatch.setattr(engine, "begin_turn", AsyncMock())
            monkeypatch.setattr(engine, "turn", fail)
        module.Orchestrator.wake(engine, project.id, runtime)
        task = runtime.task
        assert task in module.project_tasks
        await asyncio.wait_for(paused.wait(), 5)
        # A completed task can still have its cleanup callback queued.
        async def wait_for_cleanup(finished):
            cleaned = asyncio.Event()
            finished.add_done_callback(lambda _: cleaned.set())
            await asyncio.wait_for(cleaned.wait(), 5)
            assert finished not in module.project_tasks

        await wait_for_cleanup(task)
        assert (runtime.task is not task) == bypass_loop_handler
        if bypass_loop_handler:
            assert isinstance(task.exception(), LookupError)
            await wait_for_cleanup(runtime.task)
        await runtime.task
        assert not runtime.ready.is_set()
        updated, _ = await engine.load(project.id)
        assert updated.status == "paused"
        assert "LookupError" in updated.turn_state["recovery"]["pause_reason"]

    asyncio.run(run())


def test_background_step_cancellation_does_not_publish_failure(sessions, tmp_path):
    async def run():
        engine = module.Orchestrator()
        project = await seed(engine, sessions, tmp_path, "running")
        runtime = engine.runtime(project.id)
        engine.spawn_project_task(project.id, runtime, "task", asyncio.Event().wait())
        task = runtime.task
        await engine.stop(project.id)
        assert task.cancelled()
        assert task not in module.project_tasks
        module.manager.broadcast.assert_not_awaited()
        module.manager.publish_status.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize(("status", "telegram"), [("paused", False), ("interrupted", True), ("blocked", True)])
def test_continue_chat_restarts_same_step_with_payload(sessions, tmp_path, status, telegram):
    async def run():
        engine = module.Orchestrator()
        project = await seed(engine, sessions, tmp_path / "repo", status)
        workspace = tmp_path / "repo"
        workspace.mkdir()
        bridge = GitBridge(workspace, project.id)
        await bridge.prepare()
        (workspace / "app.py").write_text("print('live')\n", encoding="utf-8")
        runtime = engine.runtime(project.id)
        runtime.gate = asyncio.create_task(asyncio.Event().wait())
        gate = runtime.gate

        payload = "Готово, запустил Docker. Давай дальше"
        [reply] = await engine.chat(project.id, payload, initiated_from_telegram=telegram, telegram_reply=telegram)

        updated, _ = await engine.load(project.id)
        state = updated.turn_state
        context = state["recovery"]["resume_context"]
        assert reply["status"] == "queued"
        assert updated.status == "running"
        assert updated.initiated_from_telegram == telegram
        assert updated.plan_content == project.plan_content and state["plan_step"] == 1
        assert payload in context and "git status --short" in context and "?? app.py" in context
        assert "git diff --stat" in context and "Docker недоступен" not in context
        assert "tool_state" not in state["recovery"]
        assert state["continuations"] == 0 and state["continuation_note"] == ""
        assert state["pending_failover"] is None and gate.cancelled()
        module.manager.publish_status.assert_awaited_once_with(project.id, "running")
        engine.wake.assert_called_once_with(project.id, runtime)

    asyncio.run(run())


def test_pivot_restores_original_step_checkpoint_and_replaces_only_that_step(sessions, tmp_path):
    async def run():
        engine = module.Orchestrator()
        workspace = tmp_path / "repo"
        workspace.mkdir()
        project = await seed(engine, sessions, workspace, "paused")
        bridge = GitBridge(workspace, project.id)
        await bridge.prepare()
        source = workspace / "app.py"
        source.write_text("baseline\n", encoding="utf-8")
        step_checkpoint = await bridge.checkpoint()
        source.write_text("partial\n", encoding="utf-8")
        (workspace / "scratch.py").write_text("unfinished\n", encoding="utf-8")
        latest = await bridge.checkpoint()
        runtime = engine.runtime(project.id)
        runtime.recovery.update(checkpoint=latest, step_checkpoint=step_checkpoint, head=await bridge.head(),
                                decomposed_steps=[{"files": ["app.py"], "task": "old"}])
        await engine.save_turn(project.id, runtime)

        payload = "Вместо этого измени отчёт\nДобавь выгрузку CSV."
        [reply] = await engine.chat(project.id, payload)
        updated, _ = await engine.load(project.id)
        state = updated.turn_state
        old = module.scheduled_steps(project.plan_content)
        new = module.scheduled_steps(updated.plan_content)

        assert reply["status"] == "queued" and updated.status == "running"
        assert updated.plan_digest == updated.approved_plan_digest == engine.plan_digest(updated)
        assert new[0] == old[0] and new[2] == old[2]
        assert new[1] == ("Architect", "-", " ".join(payload.split()))
        assert state["plan_step"] == 1 and state["superseded_steps"][0]["status"] == "superseded"
        assert state["superseded_steps"][0]["step"][-1].strip() == "Старый шаг"
        assert source.read_text(encoding="utf-8") == "baseline\n"
        assert not (workspace / "scratch.py").exists()
        assert "decomposed_steps" not in state["recovery"] and "tool_state" not in state["recovery"]
        assert payload in state["recovery"]["resume_context"]
        engine.wake.assert_called_once_with(project.id, runtime)

    asyncio.run(run())


def test_question_reports_pause_without_waking_worker(sessions, tmp_path):
    async def run():
        engine = module.Orchestrator()
        project = await seed(engine, sessions, tmp_path, "blocked")

        before, _ = await engine.load(project.id)
        [reply] = await engine.chat(project.id, "Почему остановился?")

        updated, _ = await engine.load(project.id)
        assert reply["status"] == "success"
        assert "Старый шаг" in reply["message"] and "Docker недоступен" in reply["message"]
        assert updated.status == "blocked" and updated.turn_state == before.turn_state
        engine.wake.assert_not_called()
        module.manager.publish_status.assert_not_awaited()
        async with sessions() as session:
            messages = list(await session.scalars(module.select(module.AgentMessage).order_by(module.AgentMessage.id)))
            assert [message.sender_name for message in messages] == ["User", "Loomis"]

    asyncio.run(run())


def test_button_and_chat_cannot_claim_same_stopped_project(sessions, tmp_path):
    async def run():
        button, chat = module.Orchestrator(), module.Orchestrator()
        project = await seed(button, sessions, tmp_path, "paused")
        both_loaded = asyncio.Event()
        arrivals = 0

        def simultaneous_load(load):
            async def call(*args):
                nonlocal arrivals
                rows = await load(*args)
                arrivals += 1
                if arrivals == 2:
                    both_loaded.set()
                await asyncio.wait_for(both_loaded.wait(), 5)
                return rows
            return call

        for engine in (button, chat):
            engine.load = simultaneous_load(engine.load)
            engine.restore_checkpoint = AsyncMock()
            engine.prepare_resume = AsyncMock()
            engine.wake = Mock()

        results = await asyncio.gather(button.action(project.id, "resume"),
                                       chat.chat(project.id, "Продолжай"), return_exceptions=True)
        rejected = [result for result in results if isinstance(result, Exception)]
        assert len(rejected) == 1 and isinstance(rejected[0], ValueError)
        assert str(rejected[0]) == module.RESUME_CONFLICT
        assert sum(engine.wake.call_count for engine in (button, chat)) == 1
        assert sum(engine.restore_checkpoint.await_count for engine in (button, chat)) == 1
        module.manager.publish_status.assert_awaited_once_with(project.id, "running")

    asyncio.run(run())


def test_failed_resume_preparation_releases_claim(sessions, tmp_path):
    async def run():
        engine = module.Orchestrator()
        project = await seed(engine, sessions, tmp_path, "interrupted")
        engine.restore_checkpoint = AsyncMock()
        engine.prepare_resume = AsyncMock(side_effect=OSError("Git unavailable"))

        with pytest.raises(OSError, match="Git unavailable"):
            await engine.action(project.id, "resume")

        updated, _ = await engine.load(project.id)
        assert updated.status == "interrupted"
        assert updated.turn_state["continuations"] == 3
        engine.wake.assert_not_called()

        engine.prepare_resume.side_effect = None
        assert await engine.action(project.id, "resume") == "running"
        engine.wake.assert_called_once()

    asyncio.run(run())

@pytest.mark.parametrize("second_status", ["success", "timeout", "outcome_unknown", "exhausted", "pause", "budget", "guidance"])
def test_directory_step_continuation_preserves_edits(sessions, tmp_path, monkeypatch, second_status):
    async def run():
        engine = module.Orchestrator()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        project = await seed(engine, sessions, workspace, "running")
        runtime = engine.runtime(project.id)
        project.plan_content = project.plan_content.replace("| app.py |", "| static/categories/ |")
        project.deadline_minutes = 2
        project.autonomy_mode = "autonomous"
        project.commit_mode = "sequential"
        project.auto_push_mode = "manual_finish"
        runtime.recovery = None
        runtime.continuations = 0
        runtime.continuation_note = ""
        runtime.handoff = None
        _, configs = await engine.load(project.id)
        engine.require_plan = Mock()
        engine.spec_images = AsyncMock(return_value=[])
        engine.traffic = AsyncMock()
        engine.notify = AsyncMock()
        engine.save_commit_state = AsyncMock()
        monkeypatch.setattr(module, "record_step_result", AsyncMock())

        output = workspace / "static" / "categories"
        calls = 0
        started, stopping, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        elapsed = 0
        if second_status == "budget":
            loop = asyncio.get_running_loop()
            real_time = loop.time
            monkeypatch.setattr(loop, "time", lambda: real_time() + elapsed)
            monkeypatch.setattr(module, "step_budget", lambda seconds: seconds + 30)

        async def execute(agent, operation, prompt, context, **options):
            nonlocal calls, elapsed
            calls += 1
            assert options["timeout"] == 120
            if second_status == "budget":
                elapsed += 85
            assert options["api_step"]["target_path"] is None
            if calls == 1:
                if second_status == "guidance":
                    assert "Keep the original SVG" not in prompt
                    started.set()
                    await release.wait()
                output.mkdir(parents=True)
                (output / "first.svg").write_text("<svg/>", encoding="utf-8")
                return module.AgentResult("success", f"{module.WORKSPACE_ROUND_EXHAUSTED}\nОсталась вторая иконка",
                                          tool_state={"written_files": ["static/categories/first.svg"]})
            assert (output / "first.svg").is_file()
            if second_status == "guidance":
                assert prompt.count("Keep the original SVG") == 1
                return_status = "success"
            else:
                return_status = second_status
            (output / "second.svg").write_text(f"<svg>{calls}</svg>", encoding="utf-8")
            if second_status == "budget":
                await asyncio.sleep(0)
                await asyncio.sleep(0)
            if second_status == "pause":
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    stopping.set()
                    await release.wait()
            if second_status == "exhausted":
                return module.AgentResult("success", f"{module.WORKSPACE_ROUND_EXHAUSTED}\nРабота не завершена",
                                          tool_state={"written_files": ["static/categories/second.svg"]})
            return module.AgentResult(return_status, "Истёк дедлайн воркера." if second_status == "timeout"
                                      else module.OUTCOME_UNKNOWN if second_status == "outcome_unknown"
                                      else "Сделано: обе иконки готовы.",
                                      tool_state={"written_files": ["static/categories/second.svg"]})

        monkeypatch.setattr(module.ProjectAgent, "run_with_spec_images", execute)
        if second_status == "pause":
            monkeypatch.setattr("worker.git_bridge.preflight_check_tool", AsyncMock())
            async with sessions() as session:
                session.add(project)
                await session.commit()
            module.Orchestrator.wake(engine, project.id, runtime)
            await asyncio.wait_for(started.wait(), 15)
            bridge = GitBridge(workspace, project.id)
            before = await bridge.head()
            engine.save_commit_state.reset_mock()
            pause = asyncio.create_task(engine.action(project.id, "pause"))
            try:
                await asyncio.wait_for(stopping.wait(), 1)
                assert not pause.done() and runtime.execution_lock.locked()
                with pytest.raises(ValueError, match="Ожидается подтверждение"):
                    await engine.action(project.id, "resume")
            finally:
                release.set()
            assert await asyncio.wait_for(pause, 10) == "paused"
            assert runtime.task.done()
            engine.save_commit_state.assert_not_awaited()
            assert await bridge.head() == before
            row, _ = await engine.load(project.id)
            assert row.status == "paused"
            assert "in_flight" not in row.turn_state["recovery"]
            assert "static/categories/second.svg" in row.turn_state["pending_files"]
            return
        if second_status == "exhausted":
            monkeypatch.setattr("worker.git_bridge.preflight_check_tool", AsyncMock())
            async with sessions() as session:
                session.add(project)
                await session.commit()
            timer = asyncio.Event()
            restart = Mock()

            async def delayed_restart():
                await timer.wait()
                restart()

            engine.spawn_project_task(project.id, runtime, "gate", delayed_restart())
            module.Orchestrator.wake(engine, project.id, runtime)
            await asyncio.wait_for(runtime.task, timeout=60)
            assert runtime.gate.cancelled()
            assert not runtime.ready.is_set()
            timer.set()
            async with sessions() as session:
                [snapshot] = await project_sync.snapshots(session, project.owner_id)
                incoming = snapshot.model_copy(update={"status": "running", "revision": snapshot.revision + 1})
                changed = await project_sync.apply_snapshots(session, project.owner_id, [incoming])
                await session.commit()
            assert changed[project.id].status == "paused"
            await engine.recover_active_projects()
            engine.wake.assert_not_called()
            runtime.ready.set()
            await asyncio.wait_for(engine.loop(project.id, runtime), timeout=2)
            assert not runtime.ready.is_set()
            restart.assert_not_called()
            await engine.shutdown()
        else:
            await engine.begin_turn(project, runtime, "turn")
            if second_status == "guidance":
                async def run_turn():
                    async with runtime.execution_lock:
                        await engine.turn(project, configs, runtime)
                turn = asyncio.create_task(run_turn())
                try:
                    await asyncio.wait_for(started.wait(), 10)
                    assert runtime.execution_lock.locked()
                    async with sessions() as session:
                        session.add(ProjectGuidance(project_id=project.id, request_id=str(uuid4()),
                                                    scope=runtime.guidance_scope, text="Keep the original SVG"))
                        await session.commit()
                    assert calls == 1 and runtime.plan_step == 1
                finally:
                    release.set()
                    await asyncio.wait_for(turn, 20)
                async with sessions() as session:
                    note = await session.scalar(module.select(ProjectGuidance))
                    assert note.delivered_step == 1
            else:
                await engine.turn(project, configs, runtime)

        assert calls == (module.MAX_STEP_CONTINUATIONS + module.MAX_PROGRESS_CONTINUATIONS + 1 if second_status == "exhausted" else 2)
        assert (output / "first.svg").is_file() and (output / "second.svg").is_file()
        async with sessions() as session:
            row = await session.get(module.Project, project.id)
            messages = list(await session.scalars(module.select(module.AgentMessage)))
        assert any("Продолжение шага 1 из 3." in message.content for message in messages)
        if second_status == "budget":
            assert row.status == "paused"
            assert row.turn_state["recovery"]["pause_code"] == "step_timeout"
            assert "static/categories/second.svg" in row.turn_state["pending_files"]
        elif second_status == "outcome_unknown":
            assert row.status == "paused"
            assert row.turn_state["plan_step"] == 1
            assert row.turn_state["recovery"]["pause_code"] == "provider_outcome_unknown"
            assert "static/categories/second.svg" in row.turn_state["pending_files"]
            assert not runtime.ready.is_set()
            await engine.restore_checkpoint(project, runtime)
            assert (output / "second.svg").read_text(encoding="utf-8") == "<svg>2</svg>"
        elif second_status == "timeout":
            assert row.status == "paused"
            assert any(message.channel == "team_chat" and "failover_unavailable, шаг 2" in message.content
                       and "Истёк дедлайн воркера" in message.content for message in messages)
            await engine.restore_checkpoint(project, runtime)
            assert (output / "second.svg").is_file()
        elif second_status == "exhausted":
            assert row.status == "paused"
            assert "Исчерпаны автопродолжения шага" in row.turn_state["recovery"]["pause_reason"]
        else:
            assert row.status == "running"
            assert runtime.plan_step == 2

    asyncio.run(run())


@pytest.mark.parametrize(("separate_review", "exact", "build_error"), [
    (False, False, None), (True, False, None), (False, True, None),
    (False, False, "failed"), (False, False, "unavailable"),
])
def test_verified_development_exits_or_sends_diff_to_explicit_reviewer(
    sessions, tmp_path, monkeypatch, separate_review, exact, build_error,
):
    async def run():
        engine = module.Orchestrator()
        project = await seed(engine, sessions, tmp_path, "running")
        project.plan_content = (
            "- [loomis] @Architect | app.py | Создать приложение\n"
            "- [loomis] @Reviewer | - | Проверить результат, без правок файлов."
        )
        project.separate_review = separate_review
        if exact:
            project.commit_mode = "exact_count"
            project.target_commit_count = 2
        async with sessions() as session:
            session.add(module.AgentConfig(project_id=project.id, name="Reviewer", provider="openai",
                                           model="review-model", settings={}, traffic_state="waiting"))
            await session.commit()
        _, configs = await engine.load(project.id)
        runtime = engine.runtime(project.id)
        runtime.plan_step = 0
        runtime.handoff = None
        runtime.recovery = None
        runtime.continuations = 0
        runtime.ready.set()
        engine.require_plan = Mock()
        engine.spec_images = AsyncMock(return_value=[])
        engine.traffic = AsyncMock()
        engine.notify = AsyncMock()
        engine.announce_review = AsyncMock()
        engine.save_commit_state = AsyncMock()
        monkeypatch.setattr(module, "record_step_result", AsyncMock())
        async def check(command, workspace, timeout):
            if command == "npm run build":
                if build_error == "unavailable":
                    raise FileNotFoundError("npm")
                return 1, "", "broken build"
            return 0, "", ""

        if build_error:
            (tmp_path / "package.json").write_text('{"scripts":{"build":"node build.js"}}')
            (tmp_path / "test_app.py").touch()
        runner = AsyncMock(side_effect=check)
        monkeypatch.setattr("worker.quality_gate.run_shell", runner)
        calls = []

        async def execute(agent, operation, prompt, context, **options):
            calls.append(prompt)
            if options["reviewing"]:
                assert "Git diff" in prompt and "+ready = True" in prompt
                assert "Python syntax" in prompt and "Автопроверка пройдена" in prompt
                assert not context
            else:
                (tmp_path / "app.py").write_text("ready = True\n", encoding="utf-8")
            return module.AgentResult("success", "Сделано: готово.\nСледующий шаг: @Reviewer",
                                      tool_state={"last_check": {"command": "node --check x.js", "passed": True}})

        monkeypatch.setattr(module.ProjectAgent, "run_with_spec_images", execute)
        await engine.begin_turn(project, runtime, "turn")
        await engine.turn(project, configs, runtime)
        if build_error:
            assert runtime.verification_status == build_error
            assert [item["scope"] for item in runtime.verification_results] == ["build", "python_syntax", "pytest"]
            assert len(calls) == (1 if build_error == "unavailable" else 1 + module.MAX_QUALITY_REPAIRS)
            assert runtime.plan_step == 0 and not runtime.ready.is_set()
            engine.announce_review.assert_not_awaited()
            engine.save_commit_state.assert_not_awaited()
            return
        if separate_review:
            assert runtime.handoff[0] == configs[1].id
            await engine.begin_turn(project, runtime, "turn")
            await engine.turn(project, configs, runtime)

        assert len(calls) == (2 if separate_review else 1)
        assert runtime.plan_step == 2
        assert runtime.verification_status == "passed"
        assert runner.await_count >= 1
        assert runtime.verification_results[0]["scope"] == "python_syntax"
        assert runtime.snapshot()["verification_results"][0]["tree_id"]
        assert runtime.handoff is None
        assert not runtime.ready.is_set()
        engine.save_commit_state.assert_awaited()
        assert engine.save_commit_state.await_args.args[3] is True
        engine.announce_review.assert_awaited_once()
        if exact:
            bridge = GitBridge(tmp_path, project.id)
            assert len((await bridge.git("log", "--format=%s")).splitlines()) == 2

    asyncio.run(run())


@pytest.mark.parametrize("filename", ["app.ts", "report.md", "picture.png"])
def test_delivery_without_applicable_check(sessions, tmp_path, monkeypatch, filename):
    async def run():
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        engine = module.Orchestrator()
        project = await seed(engine, sessions, workspace, "running")
        project.plan_content = f"- [loomis] @Architect | {filename} | Создать файл"
        _, configs = await engine.load(project.id)
        runtime = engine.runtime(project.id)
        runtime.plan_step = runtime.continuations = 0
        runtime.handoff = runtime.recovery = None
        runtime.skip_commit = True
        runtime.ready.set()
        engine.require_plan = Mock()
        engine.spec_images = AsyncMock(return_value=[])
        engine.traffic = AsyncMock()
        engine.notify = AsyncMock()
        engine.announce_review = AsyncMock()
        monkeypatch.setattr(module, "record_step_result", AsyncMock())
        monkeypatch.setattr(GitBridge, "system_git", AsyncMock(return_value=None))

        async def execute(*args, **kwargs):
            (workspace / filename).write_text("const value: = ;")
            if filename == "app.ts":
                (workspace / "backend").mkdir()
                (workspace / "backend" / "app.py").write_text("value = 1")
            return module.AgentResult("success", "Сделано: готово.")

        agent = AsyncMock(side_effect=execute)
        monkeypatch.setattr(module.ProjectAgent, "run_with_spec_images", agent)
        await engine.begin_turn(project, runtime, "turn")
        await engine.turn(project, configs, runtime)
        row, _ = await engine.load(project.id)
        agent.assert_awaited_once()
        assert row.turn_state["verification_status"] == "not_run"
        if filename == "app.ts":
            assert row.status == "paused" and runtime.plan_step == 0
            assert "команд" in row.turn_state["recovery"]["pause_reason"]
            assert "app.ts" in row.turn_state["recovery"]["pause_reason"]
            assert any(item["scope"] == "python_syntax" and item["status"] == "passed"
                       for item in runtime.verification_results)
            engine.announce_review.assert_not_awaited()
        else:
            assert row.status == "review_pending"
            engine.announce_review.assert_awaited_once()

    asyncio.run(run())


def test_restored_queue_requires_check_before_delivery(sessions, tmp_path, monkeypatch):
    async def run():
        engine = module.Orchestrator()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        project = await seed(engine, sessions, workspace, "running")
        runtime = engine.runtime(project.id)
        runtime.plan_step = 3
        runtime.verification_status = "passed"
        engine.announce_review = AsyncMock()
        runner = AsyncMock(return_value=(0, "", ""))
        monkeypatch.setattr("worker.quality_gate.run_shell", runner)
        (workspace / "app.ts").write_text("const value: = ;")
        await engine.turn(project, [], runtime)
        row, _ = await engine.load(project.id)
        assert row.status == "paused" and row.turn_state["verification_status"] == "not_run"
        assert "команд" in row.turn_state["recovery"]["pause_reason"]
        engine.announce_review.assert_not_awaited()
        runner.assert_not_awaited()

        restored = module.Runtime()
        restored.restore(row)
        row.test_command = "tsc --noEmit"
        (workspace / "app.ts").write_text("const value: number = 1;")
        await engine.turn(row, [], restored)
        runner.assert_awaited_once()
        assert runner.await_args.args[0] == row.test_command
        assert restored.verification_status == "passed"
        engine.announce_review.assert_awaited_once()

    asyncio.run(run())


def test_restored_queue_rechecks_new_build(sessions, tmp_path, monkeypatch):
    async def run():
        engine = module.Orchestrator()
        project = await seed(engine, sessions, tmp_path, "running")
        runtime = engine.runtime(project.id)
        runtime.plan_step = 3
        runtime.ready.set()
        engine.announce_review = AsyncMock()
        runner = AsyncMock(return_value=(0, "", ""))
        monkeypatch.setattr("worker.quality_gate.run_shell", runner)
        (tmp_path / "app.js").write_text("let ready = true")
        await engine.verify_result(project, runtime, 30)
        assert runtime.verification_status == "passed"
        (tmp_path / "package.json").write_text('{"scripts":{"build":"node build.js"}}')
        runner.reset_mock()

        def run_check(command, *args, **kwargs):
            if command == "npm run build":
                return 1, "", "broken build"
            return 0, "", ""

        runner.side_effect = run_check
        await engine.turn(project, [], runtime)
        row, _ = await engine.load(project.id)
        assert row.status == "paused"
        assert row.turn_state["verification_status"] == "failed"
        assert [call.args[0] for call in runner.await_args_list].count("npm run build") == 1
        assert {(item["scope"], item["status"]) for item in row.turn_state["verification_results"]} == {
            ("build", "failed"), ("javascript_syntax", "passed"),
        }
        engine.announce_review.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize(("evidence", "expected"), [("passed", "review_pending"), (None, "paused")])
def test_restored_empty_queue_requires_passed_verification(sessions, tmp_path, evidence, expected):
    async def run():
        engine = module.Orchestrator()
        project = await seed(engine, sessions, tmp_path, "running")
        runtime = engine.runtime(project.id)
        runtime.plan_step = 3
        (tmp_path / "app.py").write_text("ready = True")
        runtime.verification_status = evidence
        runtime.ready.set()
        engine.announce_review = AsyncMock()
        await engine.turn(project, [], runtime)

        row, _ = await engine.load(project.id)
        assert row.status == expected
        assert not runtime.ready.is_set()
        if evidence:
            assert row.turn_state["handoff"] is None
            engine.announce_review.assert_awaited_once()
        else:
            engine.announce_review.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("text", [
    "Исправь тесты, не коммить", "Без коммита.", "Не делай коммит",
    "не комить", "не коммитить", "Do not commit", "No commits, please",
])
def test_explicit_no_commit_phrases(text):
    assert module.NO_COMMIT_REQUEST.search(text)


@pytest.mark.parametrize("text", ["Можешь коммитить", "Please commit", "No commit message was provided"])
def test_ordinary_commit_mentions(text):
    assert not module.NO_COMMIT_REQUEST.search(text)


@pytest.mark.parametrize("from_chat", [False, True])
def test_step_without_autocommit_keeps_files_through_continuation_and_recovery(
    sessions, tmp_path, monkeypatch, from_chat,
):
    async def run():
        engine = module.Orchestrator()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        project = await seed(engine, sessions, workspace, "completed" if from_chat else "running")
        bridge = GitBridge(workspace, project.id)
        await bridge.prepare()
        initial = await bridge.work_tree()
        (workspace / "user.txt").write_text("original", encoding="utf-8")
        await bridge.commit("test: initial state", results=await bridge.step_results(initial, ["user.txt"], {}))
        original_head = await bridge.head()
        (workspace / "user.txt").write_text("user edits", encoding="utf-8")
        async with sessions() as session:
            row = await session.get(module.Project, project.id)
            row.auto_commit = from_chat
            row.plan_content = None if from_chat else "- [loomis] @Architect | app.py | Изменить приложение"
            await session.commit()

        engine.require_plan = Mock()
        engine.spec_images = AsyncMock(return_value=[])
        engine.traffic = AsyncMock()
        engine.notify = AsyncMock()
        engine.announce_review = AsyncMock()
        engine.chat_patch_steps = AsyncMock(return_value=[])
        engine.save_commit_state = AsyncMock()
        engine.publish_github_step = AsyncMock()
        monkeypatch.setattr(module, "record_step_result", AsyncMock())
        verify = AsyncMock(return_value=(0, "", ""))
        monkeypatch.setattr("worker.quality_gate.run_shell", verify)
        if from_chat:
            result = await engine.chat(project.id, "Обнови app.py, не коммить")
            assert result[0]["status"] == "queued"

        project, configs = await engine.load(project.id)
        runtime = module.Runtime()
        runtime.restore(project)
        if from_chat:
            assert runtime.skip_commit is True and project.auto_commit is True
        else:
            runtime.plan_step = 0
            runtime.handoff = runtime.recovery = None
            runtime.continuations = 0
        assert runtime.commits_disabled(project)

        calls = 0

        async def execute(agent, operation, prompt, context, **options):
            nonlocal calls
            calls += 1
            assert options["skip_commit"] is True
            assert (workspace / "user.txt").read_text(encoding="utf-8") == "user edits"
            if calls == 1:
                (workspace / "app.py").write_text("ready = False\n", encoding="utf-8")
                return module.AgentResult("success", f"{module.WORKSPACE_ROUND_EXHAUSTED}\nПродолжить")
            (workspace / "app.py").write_text("ready = True\n", encoding="utf-8")
            return module.AgentResult("success", "Сделано: приложение обновлено.")

        monkeypatch.setattr(module.ProjectAgent, "run_with_spec_images", execute)
        await engine.begin_turn(project, runtime, "turn")
        await engine.turn(project, configs, runtime)

        assert calls == 2
        assert await bridge.head() == original_head
        verify.assert_awaited()
        engine.save_commit_state.assert_not_awaited()
        engine.publish_github_step.assert_not_awaited()

        async with sessions() as session:
            row = await session.get(module.Project, project.id)
            messages = list(await session.scalars(module.select(module.AgentMessage)))
            assert row.status == "review_pending"
            assert any(module.NO_COMMIT_REPORT in message.content for message in messages)
            row.auto_commit = True
            await session.commit()

        next_project, _ = await engine.load(project.id)
        next_runtime = module.Runtime()
        next_runtime.restore(next_project)
        assert next_runtime.uncommitted_step and not next_runtime.skip_commit
        assert not await engine.restore_checkpoint(next_project, next_runtime, legacy=True)
        await engine.begin_turn(next_project, next_runtime, "turn")
        (workspace / "user.txt").write_text("new user edits", encoding="utf-8")
        assert not await engine.restore_checkpoint(next_project, next_runtime)
        assert (workspace / "app.py").read_text(encoding="utf-8") == "ready = True\n"
        assert (workspace / "user.txt").read_text(encoding="utf-8") == "new user edits"
        assert await bridge.head() == original_head

    asyncio.run(run())

def test_worker_patch_round_trip_without_git_commits(tmp_path):
    async def run():
        local_path = tmp_path / "local"
        remote_path = tmp_path / "remote"
        local_path.mkdir()
        remote_path.mkdir()
        local = GitBridge(local_path, 1)
        remote = GitBridge(remote_path, 1)
        if await local.system_git() is None:
            pytest.skip("System Git is required for binary patch transport")
        await local.git("init")
        await remote.git("init")
        (local_path / "data.bin").write_bytes(b"\x00\x01\xff")
        (local_path / "remove.txt").write_text("old", encoding="utf-8")
        await remote.apply_worktree_patch(await local.export_worktree_patch())
        baseline = await remote.work_tree()
        assert (remote_path / "data.bin").read_bytes() == b"\x00\x01\xff"
        (remote_path / "data.bin").write_bytes(b"\x00\x02\xfe")
        (remote_path / "remove.txt").unlink()
        (remote_path / "new.txt").write_text("new ", encoding="utf-8")

        await local.apply_worktree_patch(await remote.export_worktree_patch(baseline))
        assert (local_path / "data.bin").read_bytes() == b"\x00\x02\xfe"
        assert not (local_path / "remove.txt").exists()
        assert (local_path / "new.txt").read_text(encoding="utf-8") == "new "
        assert not await local.head()
        assert not await remote.head()

    asyncio.run(run())


@pytest.mark.parametrize("status,phase,started,expected", [
    ("council", "plan", False, "awaiting_approval"),
    ("council", "plan", True, "paused"),
    ("planning", None, False, "planning"),
    ("paused", "turn", False, "paused"),
    ("running", "turn", True, "paused"),
    ("finalizing", "turn", True, "paused"),
])
def test_double_restart_generation(sessions, tmp_path, status, phase, started, expected):
    async def run():
        project = await seed(module.Orchestrator(), sessions, tmp_path, status)
        project.turn_state = {"recovery": {"phase": phase, "in_flight": "generation" if started else None}}
        async with sessions() as session:
            session.add(project)
            await session.commit()
        calls = []

        async def generate(project_id, runtime):
            calls.append(project_id)
            await engine.status(project_id, "awaiting_approval", turn_state={})

        for _ in range(2):
            engine = module.Orchestrator()
            engine.plan_with_recovery = generate
            engine.wake = Mock()
            engine.deliver_recovery_notices = AsyncMock()
            await engine.recover_active_projects()
            if engine.runtime(17).council:
                await engine.runtime(17).council
            engine.wake.assert_not_called()
            await engine.shutdown()
        row, _ = await engine.load(17)
        assert row.status == expected
        assert calls == ([17] if expected == "awaiting_approval" else [])
        if started:
            assert row.turn_state["recovery"]["pause_code"] == "recovery_uncertain"

    asyncio.run(run())


@pytest.mark.parametrize("boundary,exact", [
    ("generated", False), ("before_commit", True), ("committed", False), ("committed", True),
    ("recorded", True), ("before_push", True), ("pushing", True), ("published", True),
    ("before_push", False), ("pushing", False), ("foreign_edit", True), ("second_commit", True),
    ("intermediate", True), ("generating", False), ("foreign_head", True),
])
def test_double_restart_result(sessions, tmp_path, monkeypatch, boundary, exact):
    async def run():
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        monkeypatch.setattr(GitBridge, "system_git", AsyncMock(return_value=None))
        monkeypatch.setattr("worker.quality_gate.run_shell", AsyncMock(return_value=(0, "", "")))
        stats = AsyncMock()
        monkeypatch.setattr(module, "record_step_result", stats)
        calls = []

        async def execute(*args, **kwargs):
            calls.append("generate")
            if boundary == "generating":
                raise asyncio.CancelledError
            (workspace / "app.py").write_text("ready = True\n", encoding="utf-8")
            return module.AgentResult("success", "Сделано: готово.")

        monkeypatch.setattr(module.ProjectAgent, "run_with_spec_images", execute)

        def make_engine():
            engine = module.Orchestrator()
            engine.spec_images = AsyncMock(return_value=[])
            engine.notify = AsyncMock()
            engine.announce_review = AsyncMock()
            engine.deliver_recovery_notices = AsyncMock()
            engine.push_linked_repo = push
            engine.select_host_port = Mock()
            return engine

        push = AsyncMock(return_value="https://example.invalid/result")
        engine = make_engine()
        project = await seed(engine, sessions, workspace, "running")
        project.plan_content = "- [loomis] @Architect | app.py | Создать приложение"
        project.plan_digest = project.approved_plan_digest = engine.plan_digest(project)
        project.turn_state = {"plan_step": 0}
        if boundary == "second_commit":
            project.plan_content += "\n- [loomis] @Architect | - | Проверить результат, без правок файлов."
            project.plan_digest = project.approved_plan_digest = engine.plan_digest(project)
        if boundary == "intermediate":
            project.autonomy_mode = "step_by_step"
            project.plan_content += "\n- [loomis] @Architect | other.py | Добавить модуль"
            project.plan_digest = project.approved_plan_digest = engine.plan_digest(project)
        if exact:
            project.commit_mode = "exact_count"
            project.target_commit_count = 2 if boundary in ("second_commit", "intermediate") else 1
        linked = exact or boundary in ("before_push", "pushing")
        if linked:
            project.git_repo_url = "https://example.invalid/repo"
        async with sessions() as session:
            session.add(project)
            await session.commit()
        engine = make_engine()
        runtime = engine.runtime(17)
        runtime.restore(project)
        await engine.save_turn(17, runtime, save_progress=True)
        await engine.begin_turn(project, runtime, "turn")
        _, configs = await engine.load(17)
        commit = GitBridge.commit

        async def interrupted_commit(*args, **kwargs):
            if boundary == "before_commit":
                raise asyncio.CancelledError
            value = await commit(*args, **kwargs)
            if boundary in ("committed", "foreign_edit", "second_commit"):
                raise asyncio.CancelledError
            return value

        save = engine.save_turn

        async def interrupted_save(*args, **kwargs):
            await save(*args, **kwargs)
            if runtime.recovery.get("generated"):
                raise asyncio.CancelledError

        if boundary == "generated":
            engine.save_turn = interrupted_save
        if boundary == "recorded":
            engine.save_commit_state = AsyncMock(side_effect=asyncio.CancelledError)
        if boundary in ("before_push", "intermediate", "foreign_head"):
            setattr(engine, "finish_exact_push" if exact else "finish_auto_push",
                    AsyncMock(side_effect=asyncio.CancelledError))
        if boundary == "pushing":
            push.side_effect = asyncio.CancelledError
        if boundary == "published":
            engine.announce_review = AsyncMock(side_effect=asyncio.CancelledError)
        with monkeypatch.context() as patch:
            patch.setattr(GitBridge, "commit", interrupted_commit)
            with pytest.raises(asyncio.CancelledError):
                await engine.turn(project, configs, runtime)
        await engine.shutdown()
        push.side_effect = None
        if boundary == "foreign_head":
            async with sessions() as session:
                row = await session.get(module.Project, 17)
                row.head_commit = "1" * 40
                await session.commit()
        if boundary == "foreign_edit":
            (workspace / "app.py").write_bytes(b"local edit")
        for _ in range(2):
            engine = make_engine()
            await engine.recover_active_projects()
            if task := engine.runtime(17).task:
                await asyncio.wait_for(task, 30)
            await engine.shutdown()
        row, _ = await engine.load(17)
        if boundary in ("foreign_edit", "foreign_head", "generating"):
            assert row.status == "paused"
            assert row.turn_state["recovery"]["pause_code"] == "recovery_uncertain"
            if boundary == "foreign_edit":
                assert (workspace / "app.py").read_bytes() == b"local edit"
            assert calls == ["generate"]
            push.assert_not_awaited()
            return
        paused = boundary in ("pushing", "intermediate")
        assert row.status == ("paused" if paused else "review_pending"), row.turn_state
        if boundary == "pushing":
            assert row.turn_state["recovery"]["pause_code"] == "recovery_uncertain"
            restored = module.Project(sync_id=row.sync_id, status="planning")
            assert module.recover_session(workspace, restored)
            assert restored.status == "paused"
            assert restored.turn_state["recovery"]["in_flight"] == "push"
        count = 2 if boundary == "second_commit" else 1
        assert row.turn_state["plan_step"] == count
        assert calls == ["generate"]
        assert push.await_count == int(linked)
        assert stats.await_count == 1
        assert len(await GitBridge(workspace, 17).commits()) == count
        async with sessions() as session:
            assert len(list(await session.scalars(module.select(module.TaskLog)))) == 1
            reports = module.select(module.AgentMessage).where(module.AgentMessage.content.like("Сделано:%"))
            assert len(list(await session.scalars(reports))) == 1

    asyncio.run(run())


@pytest.mark.parametrize("boundary", ["generating", "generated", "recorded"])
def test_double_restart_council(sessions, tmp_path, monkeypatch, boundary):
    async def run():
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        monkeypatch.setattr(GitBridge, "system_git", AsyncMock(return_value=None))
        monkeypatch.setattr(module, "spec_materials", AsyncMock(return_value="spec"))
        monkeypatch.setattr(module, "project_tree_map", AsyncMock(return_value=""))
        monkeypatch.setattr("backend.bot.keyboards.project_notification_keyboard", AsyncMock())
        calls = []

        async def generate(path, agents, feedback, **options):
            calls.append(feedback)
            if boundary == "generating":
                raise asyncio.CancelledError
            await options["publish"](agents[0][1], "План готов", "План")
            return "План готов"

        monkeypatch.setattr(module, "starting_council", generate)

        def make_engine():
            engine = module.Orchestrator()
            engine.deliver_recovery_notices = AsyncMock()
            engine.select_host_port = Mock()
            engine.notify = AsyncMock()
            return engine

        project = await seed(make_engine(), sessions, workspace, "planning")
        project.autonomy_mode = "consultative"
        async with sessions() as session:
            session.add(project)
            await session.commit()
        engine = make_engine()
        _, configs = await engine.load(17)
        runtime = engine.runtime(17)
        if boundary == "generated":
            engine.message = AsyncMock(side_effect=asyncio.CancelledError)
        if boundary == "recorded":
            original = engine.status

            async def interrupt(project_id, status, **kwargs):
                if status == "awaiting_approval":
                    raise asyncio.CancelledError
                return await original(project_id, status, **kwargs)

            engine.status = interrupt
        await engine.start_plan(project, runtime, configs)
        with pytest.raises(asyncio.CancelledError):
            await runtime.council
        await engine.shutdown()
        for _ in range(2):
            engine = make_engine()
            await engine.recover_active_projects()
            if task := engine.runtime(17).council:
                await task
            await engine.shutdown()
        row, _ = await engine.load(17)
        assert calls == [None]
        assert row.status == ("paused" if boundary == "generating" else "awaiting_approval")
        if boundary != "generating":
            assert row.plan_content == "План готов"
            async with sessions() as session:
                reports = module.select(module.AgentMessage).where(module.AgentMessage.content == "План готов")
                assert len(list(await session.scalars(reports))) == 1

    asyncio.run(run())


@pytest.mark.parametrize("waiting", [True, False])
def test_restart_during_build_requires_fresh_permission(sessions, tmp_path, waiting):
    async def run():
        project = await seed(module.Orchestrator(), sessions, tmp_path, "finalizing")
        recovery = {"phase": "turn", "in_flight": "verification"}
        if waiting:
            recovery["awaiting_dotnet"] = True
        project.turn_state = {"recovery": recovery}
        async with sessions() as session:
            session.add(project)
            await session.commit()
        for _ in range(2):
            engine = module.Orchestrator()
            engine.wake = Mock()
            engine.deliver_recovery_notices = AsyncMock()
            await engine.recover_active_projects()
            engine.wake.assert_not_called()
            assert not engine.approvals
            await engine.shutdown()
        row, _ = await engine.load(17)
        assert row.status == "paused"
        data = row.turn_state["recovery"]
        if waiting:
            assert data["pause_code"] == "verification_not_run"
            assert data["repeat_verification"] and data["awaiting_dotnet"]
            assert "in_flight" not in data
        else:
            assert data["pause_code"] == "recovery_uncertain"

    asyncio.run(run())


def test_invalid_step_does_not_prevent_another_project_from_restarting(sessions, tmp_path):
    async def run():
        engine = module.Orchestrator()
        engine.wake = Mock()
        engine.deliver_recovery_notices = AsyncMock()
        await seed(engine, sessions, tmp_path, "running")
        broken = {"pending_files": ["bad"], "plan_step": "unknown"}
        async with sessions() as session:
            session.add(module.Project(id=12, owner_id=1, name="Damaged", workspace_path=str(tmp_path / "other"),
                                       status="running", turn_state=broken))
            await session.commit()
        await engine.recover_active_projects()
        engine.wake.assert_called_once_with(17, engine.runtime(17))
        async with sessions() as session:
            damaged = await session.get(module.Project, 12)
            assert damaged.status == "paused"
            assert damaged.turn_state["unreadable_state"] == broken
            with pytest.raises(ValueError, match="Состояние шага"):
                engine.runtime(12).restore(damaged)
            assert damaged.turn_state["recovery"]["pause_code"] == "recovery_uncertain"
        await engine.shutdown()

    asyncio.run(run())
