"""Owner intent through the desktop bridge, local API and engine writers.

Only responses and editor discovery are simulated; this checks routing, not LLM quality.
"""
import asyncio
import json
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree

import httpx
import pytest

from backend.api import game_plans, gamedev
from backend.main import app
from test_desktop_game_dev_bridge import desktop, ready_editors  # noqa: F401
from test_game_plans import BASE, headers, models
from test_game_source import FILES
from worker.adapters.base import AgentResult, TokenUsage


CASES = {
    "godot4": ("Соединяй трубы, чтобы вода дошла до цветов. Без очков.",
               "Вращай зеркала, соединяя лучи на гранях призмы. Без персонажа."),
    "roblox-studio": ("Карточная дипломатия с ритмическими переговорами. Только интерфейс.",
                      "Управляй смесителем на станции, меняя цвет воды. Без прыжков."),
    "unity": ("Собирай мелодию из пауз и нот. Нет победы или поражения.",
              "Управляй ветром, рисуя траектории облаков. Без таймера."),
    "unreal": ("Веди переписку и составляй улики в цепочки. Никаких боёв.",
               "Строй поселение, голосуя за законы в пошаговом совете. Без валюты."),
}


@pytest.mark.parametrize("engine", CASES)
@pytest.mark.parametrize("dimension", ["2D", "3D"])
def test_owner_intent_through_publication(monkeypatch, desktop, ready_editors, engine, dimension):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
    api, _ = desktop
    needs_reply = dimension == "3D"
    idea = CASES[engine][int(needs_reply)]
    initial = "Что-нибудь в тумане." if needs_reply else idea
    question = "Что делает игрок?"
    proposal = "План реализации и проверки: " + idea
    team = [1, 2]
    game = api.game_dev_create_workspace("Ideas", engine, team, None, dimension)["workspace"]["game_id"]
    assert api.game_dev_save_workspace(game, initial, team)["ok"]
    calls = []
    # Traceable fixture source, never executed. No template should replace these files.
    prefix = {"godot4": "#", "roblox-studio": "--"}.get(engine, "//")
    files = {name: text + "\n" + prefix + " " + idea for name, text in FILES[engine].items()}

    class Provider:
        async def complete_chat(self, messages, **kwargs):
            system, prompt = (item["content"] for item in messages)
            data = json.loads(prompt)
            calls.append((system, data))
            if data.get("role") == "lead":
                answer = "CLARIFY: " + question if needs_reply and not data["feedback"] else proposal
            elif data.get("role") == "advisor" or "Advise" in system:
                answer = "Проверьте ограничения владельца."
            else:
                answer = json.dumps({"title": "Ideas", "files": files})
            return AgentResult("success", answer, tokens=11, usage=TokenUsage(11))

    monkeypatch.setattr(gamedev, "game_agent", lambda *args, **kw: Provider())

    async def request(method, suffix, data=None, expected=200):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            response = await client.request(method, BASE + ("/" + suffix if suffix else ""),
                                            headers=headers(20), json=data)
            assert response.status_code == expected, response.text
            for task in [*game_plans.active.values(), *gamedev.active.values()]:
                await asyncio.wait_for(task, 6)
            return response.json()

    with asyncio.Runner() as loop:
        loop.run(models())
        monkeypatch.setattr(api, "_game_design_request", lambda token, method, suffix, data=None:
                            loop.run(request(method, suffix, data)))

        def plan(**extra):
            options = dict(request_id=str(uuid4()), brief=initial, model_ids=team, **extra)
            assert api.game_dev_plan_start(game, options)["ok"]
            result = api.game_dev_plan_get(game)["plan"]
            assert result["known_tokens"] == 22
            return result

        result = plan()
        if needs_reply:
            assert result["state"] == "ready" and result["question"] == question and result["digest"]
            ref = {"request_id": result["request_id"], "digest": "a" * 64}
            loop.run(request("POST", "plan/" + game + "/approve", ref, 409))
            loop.run(request("POST", "", dict(game_id=game, request_id=str(uuid4()), request=initial,
                     engine=engine, dimension=dimension, preset_id=1, reviewer_ids=[2],
                     source_project=True, approved_plan=ref), 409))
            assert len(calls) == 2
            result = plan(parent_request_id=result["request_id"], feedback=idea)
        assert result["state"] == "ready" and result["text"] == proposal
        ref = {key: result[key] for key in ("request_id", "digest")}
        assert api.game_dev_plan_approve(game, **ref)["plan"]["state"] == "approved"
        job = api.game_dev_generate(dict(game_id=game, request=initial, preset_id=1, reviewer_ids=[2],
                                        engine=engine, approved_plan=ref, source_project=True))
        assert job["state"] == "running", job
        saved = api.game_dev_resume_design()["revision"]

    assert len(calls) == (6 if needs_reply else 4)
    for system, data in calls:
        assert data.get("brief", data.get("request")) == initial
        assert data["dimension"] == dimension
        assert not any(token in system.lower() for token in ("parkour", "collectible", "return unsupported"))
        assert not {"genre", "universal", "prior_design", "source_kind"}.intersection(data)
    for system, data in calls[-4:]:
        if needs_reply:
            assert data["clarifications"] == [{"question": question, "answer": idea}]
            assert data.get("owner_feedback", [data.get("feedback")]) == [idea]
        else:
            assert "clarifications" not in data
        if data.get("role") == "lead":
            assert "Always proceed" in system and "A genre label is optional" in system
        elif "task" not in data:
            assert data["approved_plan"] == proposal and data["source_project"] is True
    assert saved["kind"] == "source" and saved["engine"] == engine
    entry = Path(saved["project_path"])
    if engine == "roblox-studio":
        assert {n.text for n in ElementTree.parse(entry).findall(".//ProtectedString")} == set(files.values())
    root = {"godot4": entry.parent, "unity": entry / "Assets/Scripts",
            "unreal": entry.parent / "Source/LoomisGame", "roblox-studio": entry.parent / "Scripts"}[engine]
    for name, content in files.items():
        assert (root / name).read_text(encoding="utf-8") == content
    assert not (root / "LoomisArcade.h").exists()


@pytest.mark.parametrize("raw,expected", [
    ("CLARIFY: Что делает игрок?\nREQUIRED_TOOLS: none", "Что делает игрок?"),
    ("clarify: 何をする？", "何をする？"),
    ("What should the player do in your game?", "What should the player do in your game?"),
    ("CLARIFY:", ""),
    ("**CLARIFY:** Как играть?", "Как играть?"),
    ("Что надо делать?\nREQUIRED_TOOLS: none", "Что надо делать?"),
    ("План: проверить повороты.\nПроверка: виден ли результат?", None),
])
def test_question_protocol(raw, expected):
    assert game_plans.clarification(raw) == expected


@pytest.mark.parametrize("engine", CASES)
def test_followup_answers_survive_revisions_and_legacy_output_is_rejected(monkeypatch, engine):
    from test_desktop_game_dev_bridge import design

    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
    requests = []
    replies = iter(["CLARIFY: Что меняет игрок?", "CLARIFY: Как влияет ритм?",
                    "Соединять реки ударами в такт. Проверить ритм.",
                    "Соединять реки ударами в такт без штрафа за ошибку.",
                    json.dumps({"kind": "parkour", "design": design("Wrong game")})])

    class Provider:
        async def complete_chat(self, messages, **kwargs):
            requests.append(json.loads(messages[-1]["content"]))
            return AgentResult("success", next(replies), tokens=9, usage=TokenUsage(9))

    monkeypatch.setattr(gamedev, "game_agent", lambda *args, **kw: Provider())

    async def verify():
        await models()
        url = BASE + "/plan/rivers"
        brief = "Музыка рек."
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis",
                                     headers=headers(20)) as client:
            parent = None
            for reply in [None, "Русла рек", "Соединяет их", "За ошибку нет штрафа"]:
                rid = str(uuid4())
                request = dict(request_id=rid, engine=engine, model_ids=[1], dimension="2D", brief=brief,
                               parent_request_id=parent, feedback=reply)
                assert (await client.post(url, json=request)).status_code == 200
                if task := game_plans.active.get((20, rid)):
                    await asyncio.wait_for(task, 6)
                plan = (await client.get(url)).json()["plan"]
                assert plan["state"] == "ready" and plan["digest"]
                assert (await client.post(url, json=request)).json()["plan"] == plan
                parent = rid
            ref = {"request_id": parent, "digest": plan["digest"]}
            assert (await client.post(url + "/approve", json=ref)).status_code == 200
            build_id = str(uuid4())
            build = dict(game_id="rivers", request_id=build_id, request=brief, preset_id=1,
                         engine=engine, dimension="2D", source_project=True, approved_plan=ref)
            assert (await client.post(BASE, json=build)).status_code == 200
            if task := gamedev.active.get((20, build_id)):
                await asyncio.wait_for(task, 6)
            result = (await client.post(BASE, json=build)).json()
            assert result["state"] == "invalid_design" and not result.get("design")
            assert len(requests) == 5
            assert requests[-1]["owner_feedback"] == ["Русла рек", "Соединяет их", "За ошибку нет штрафа"]
            assert requests[-1]["approved_plan"] == plan["text"]
            for data in requests[2:]:
                assert data["clarifications"] == [{"question": "Что меняет игрок?", "answer": "Русла рек"},
                                                  {"question": "Как влияет ритм?", "answer": "Соединяет их"}]

    asyncio.run(verify())


@pytest.mark.parametrize("engine", CASES)
@pytest.mark.parametrize("reply", ["Какой жанр?", "CLARIFY: Укажите жанр игры.", "What genre?", "Укажите жанр.", "Pick a genre."])
def test_unprecedented_idea_builds_without_answering_a_genre_question(monkeypatch, engine, reply):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
    idea = "Мир слушает тишину. Каждый звук стирает один из прошлых закатов. Без очков."
    prompts = []

    class Provider:
        async def complete_chat(self, messages, **kwargs):
            data = json.loads(messages[-1]["content"])
            prompts.append(data)
            text = reply if "task" in data else json.dumps({"title": "Silence", "files": FILES[engine]})
            return AgentResult("success", text, tokens=4, usage=TokenUsage(4))

    monkeypatch.setattr(gamedev, "game_agent", lambda *args, **kw: Provider())

    async def verify():
        await models()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis",
                                     headers=headers(20)) as client:
            url = BASE + "/plan/silence"
            rid = str(uuid4())
            spec = dict(request_id=rid, engine=engine, model_ids=[1], dimension="3D", brief=idea)
            assert (await client.post(url, json=spec)).status_code == 200
            if task := game_plans.active.get((20, rid)):
                await asyncio.wait_for(task, 6)
            plan = (await client.get(url)).json()["plan"]
            assert plan["state"] == "ready" and plan["question"] and plan["digest"]
            assert plan["question"] not in plan["text"]
            ref = {"request_id": rid, "digest": plan["digest"]}
            assert (await client.post(url + "/approve", json=ref)).status_code == 200
            job = str(uuid4())
            data = dict(game_id="silence", request_id=job, request=idea, preset_id=1,
                        engine=engine, dimension="3D", source_project=True, approved_plan=ref)
            assert (await client.post(BASE, json=data)).status_code == 200
            if task := gamedev.active.get((20, job)):
                await asyncio.wait_for(task, 6)
            built = (await client.post(BASE, json=data)).json()
            assert built["state"] == "ready" and built["design"]["files"] == FILES[engine]
            assert len(prompts) == 2 and prompts[1]["request"] == idea
            assert plan["question"] not in json.dumps(prompts[1], ensure_ascii=False)
            assert not {"genre", "owner_feedback", "clarifications", "prior_design"}.intersection(prompts[1])

    asyncio.run(verify())
