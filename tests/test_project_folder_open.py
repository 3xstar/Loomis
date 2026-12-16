"""Project Explorer entry reaches the same desktop shell path as GameDev."""

import asyncio
import json
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest

from backend.api.auth import _access_token
from backend.database.db import async_session_factory
from backend.database.models import Project, User
from backend.main import app as backend
from backend.services.project_workspace import write_manifest
from desktop import app, game_dev
from test_desktop_game_dev_bridge import ORIGIN, PAGE, desktop, ready_editors  # noqa: F401


def test_project_and_game_share_foreground_shell_launch(desktop, ready_editors, tmp_path, monkeypatch):
    api, _ = desktop
    monkeypatch.setattr(app, "sys", SimpleNamespace(platform="win32"))
    calls = []
    monkeypatch.setattr(app.os, "startfile", calls.append, raising=False)
    project = tmp_path / "Проект [test]"
    project.mkdir()
    requested = []

    class Response(BytesIO):
        status = 200

    class Connection:
        def __init__(self, host, port, *, timeout):
            assert host == "127.0.0.1" and port == 8123

        def request(self, method, path, headers):
            requested.append((method, path, headers))

        def getresponse(self):
            return Response(json.dumps({"path": str(project)}).encode())

        def close(self):
            pass

    monkeypatch.setattr(app, "HTTPConnection", Connection)
    monkeypatch.setattr(game_dev, "_windows_desktop", lambda: True)
    game = api.game_dev_create_workspace("Game", "godot4", [])
    assert api.project_open_local_folder(21) == {"ok": True}
    assert api.game_dev_workspace_action(game["workspace"]["game_id"], "reveal") == {"ok": True}
    assert calls == [str(project), game["folder_path"]]
    assert requested == [("GET", "/api/projects/21/folder-location", {"Authorization": "Bearer fixture-account"})]


@pytest.mark.parametrize("reply", ["remote-path", "switched-account", "wrong-origin", "malformed-id"])
def test_project_shell_is_never_called_for_untrusted_folder_requests(desktop, monkeypatch, tmp_path, reply):
    api, _ = desktop
    monkeypatch.setattr(app, "sys", SimpleNamespace(platform="win32"))
    calls = []
    monkeypatch.setattr(app.os, "startfile", calls.append, raising=False)
    requested = []

    class Response(BytesIO):
        status = 200

    class Connection:
        def __init__(self, *_args, **_kwargs):
            pass

        def request(self, *args, **kwargs):
            requested.append(args)

        def getresponse(self):
            path = "https://example.invalid/path" if reply == "remote-path" else str(tmp_path)
            if reply == "switched-account":
                monkeypatch.setattr(api, "load_session", lambda: {"access_token": "new-account"})
            return Response(json.dumps({"path": path}).encode())

        def close(self):
            pass

    monkeypatch.setattr(app, "HTTPConnection", Connection)
    if reply == "wrong-origin":
        api._window.url = "https://example.invalid/?desktop=1"
    result = api.project_open_local_folder("../arbitrary" if reply == "malformed-id" else 21)
    assert result["ok"] is False
    assert not calls
    assert bool(requested) == (reply in {"remote-path", "switched-account"})


def test_project_explorer_requires_a_trusted_webview_sender():
    msg = json.dumps(["project_open_local_folder", "[1]", "call"])
    assert app.game_dev_message_allowed(msg, PAGE, ORIGIN)
    assert not app.game_dev_message_allowed(msg, "https://example.invalid/?desktop=1", ORIGIN)
    assert not app.game_dev_message_allowed(json.dumps({"project_open_local_folder": []}), PAGE, ORIGIN)


def test_folder_location_resolves_owned_bound_directory_without_launching(tmp_path, monkeypatch):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
    folder = tmp_path / "Привязанный проект"
    folder.mkdir()
    external = []
    monkeypatch.setattr(app.os, "startfile", external.append, raising=False)

    async def verify():
        async with async_session_factory() as session:
            session.add_all((User(id=20), User(id=21)))
            await session.flush()
            project = Project(id=21, name="Example", owner_id=20, workspace_path=str(folder))
            session.add(project)
            await session.flush()
            write_manifest(folder, project)
            await session.commit()
        own = {"Authorization": "Bearer " + _access_token(20)}
        other = {"Authorization": "Bearer " + _access_token(21)}
        route = "/api/projects/21/folder-location"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=backend), base_url="http://127.0.0.1") as client:
            response = await client.get(route, headers=own)
            assert response.headers["Cache-Control"] == "no-store"
            assert response.json() == {"path": str(folder)}
            assert (await client.get(route, headers=other)).status_code == 404
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=backend, client=("192.0.2.10", 123)),
                                     base_url="http://127.0.0.1") as client:
            assert (await client.get(route, headers=own)).status_code == 403
        monkeypatch.delenv("LOOMIS_DESKTOP_EMBEDDED")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=backend), base_url="http://127.0.0.1") as client:
            assert (await client.get(route, headers=own)).status_code == 404

    asyncio.run(verify())
    assert not external
