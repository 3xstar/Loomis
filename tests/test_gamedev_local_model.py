"""S02: real loopback HTTP contract, model double only, no Ollama or paid API required."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import threading
import wave
import zlib

import pytest

from worker.gamedev import build_godot_parkour, generate_godot_parkour


REPO = Path(__file__).resolve().parents[1]
EXAMPLE = REPO / "docs" / "examples" / "godot-parkour.json"
GAME_ID = "user-selected-parkour"
MODEL = "fixture:latest"
PATHS = ["/api/status", "/api/tags", "/api/show", "/api/chat"]


def json_file(path):
    return json.loads(path.read_text(encoding="utf-8"))


def design():
    spec = json_file(EXAMPLE)
    return {key: value for key, value in spec.items() if key not in {"version", "game_id", "assets"}}


def model_answer(value=None, **extra):
    return {
        "done": True,
        "message": {"role": "assistant", "content": json.dumps(value or design(), ensure_ascii=False)},
        **extra,
    }


def answer(value, status=200, **headers):
    body = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode("utf-8")
    return status, headers, body


def ollama_reply(path, chat=None):
    if path == "/api/status":
        return answer({"cloud": {"disabled": True, "source": "env"}})
    if path == "/api/tags":
        return answer({"models": [{
            "name": MODEL, "model": MODEL, "size": 4096,
            "details": {"format": "gguf"},
        }]})
    if path == "/api/show":
        return answer({"details": {"format": "gguf"}, "model_info": {"general.architecture": "llama"}})
    if path == "/api/chat":
        return answer(chat if chat is not None else model_answer())
    return answer({"error": "Unexpected test-double path"}, status=404)


@contextmanager
def local_server(reply=ollama_reply):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self._reply()

        def do_POST(self):
            self._reply()

        def _reply(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            calls.append((self.command, self.path, json.loads(raw) if raw else None, dict(self.headers)))
            status, headers, body = reply(self.path)
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                # The tested client may reject a response before reading its body.
                pass

        def log_message(self, _format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            thread.join(timeout=5)


def requests_to(calls):
    return [path for _, path, _, _ in calls]


def snapshot(directory):
    return {
        item.relative_to(directory).as_posix(): item.read_bytes() if item.is_file() else None
        for item in directory.rglob("*")
    }


def cli(url, output, *arguments, env=None):
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "worker.gamedev", "generate",
         "--ollama-url", url, "--output-root", str(output), "--timeout", "4", *map(str, arguments)],
        cwd=REPO, env=env, stdin=subprocess.DEVNULL, capture_output=True,
        encoding="utf-8", errors="replace", timeout=15,
    )


def cli_project(result, parent):
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) == 1, result.stdout
    revision = Path(lines[0])
    assert revision.is_absolute() and revision.parent == parent.resolve()
    assert (revision / "project.godot").is_file()
    return revision


def png():
    def chunk(tag, payload):
        content = tag + payload
        return struct.pack(">I", len(payload)) + content + struct.pack(">I", zlib.crc32(content))

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(b"\0\x33\x55\x99"))
            + chunk(b"IEND", b""))


def wav(path, frame):
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 22050, 0, "NONE", "not compressed"))
        stream.writeframes(frame * 2205)
    return path


def model_prompt(calls):
    assert requests_to(calls) == PATHS, calls
    assert [method for method, _, _, _ in calls] == ["GET", "GET", "POST", "POST"]
    assert all(call[2] is None for call in calls[:2])
    assert calls[2][2] == {"model": MODEL}
    settings = calls[-1][2]
    assert settings["model"] == MODEL and settings["stream"] is False
    assert settings["format"]["type"] == "object"
    assert not settings.get("tools")
    assert not any(key.casefold() == "authorization" for key in calls[-1][3])
    return "\n".join(message["content"] for message in settings["messages"])


@pytest.fixture
def model_built_revision(tmp_path):
    output = tmp_path / "сборки Godot"
    materials = tmp_path / "материалы"
    materials.mkdir()
    background = materials / "изначальный фон.png"
    background.write_bytes(png())
    sound = wav(materials / "изначальный звук.wav", b"\0\0")
    replacement = wav(materials / "новый звук.wav", b"\1\0")
    brief = materials / "игровое ТЗ.txt"
    brief.write_text("Собери паркур из трёх платформ с чекпоинтом.", encoding="utf-8-sig")

    before_design = design()
    before_design["title"] = "Башня Марса"
    env = {**os.environ, "OLLAMA_API_KEY": "test-key-not-for-model"}
    with local_server(lambda path: ollama_reply(path, model_answer(before_design))) as (url, calls):
        first = cli_project(cli(
            url, output, "--request-file", brief, "--model", "fixture", "--game-id", GAME_ID,
            "--background", background, "--checkpoint-sound", sound, env=env,
        ), output / GAME_ID)
    initial = snapshot(first)
    first_source = first / "source" / "game-spec.json"
    first_spec = json_file(first_source)
    assert first_spec["game_id"] == GAME_ID and first_spec["title"] == before_design["title"]
    assert (first_source.parent / first_spec["assets"]["background"]).read_bytes() == background.read_bytes()
    assert (first_source.parent / first_spec["assets"]["checkpoint_sound"]).read_bytes() == sound.read_bytes()
    original_prompt = model_prompt(calls)
    assert brief.read_text(encoding="utf-8-sig") in original_prompt

    after_design = design()
    after_design["title"] = "Башня Марса II"
    after_design["platforms"][-1].update(x=565, y=300)
    # The revision can use the copy of the PNG in its previous snapshot,
    # even after the original materials' files have moved.
    background.unlink()
    sound.unlink()
    instructions = "Подними финишную площадку и увеличь последний пролёт."
    with local_server(lambda path: ollama_reply(path, model_answer(after_design))) as (url, revise_calls):
        revised = cli_project(cli(
            url, output, "--request", instructions, "--model", MODEL,
            "--prior-spec", first_source, "--checkpoint-sound", replacement,
        ), output / GAME_ID)

    assert first != revised and snapshot(first) == initial
    revised_source = revised / "source" / "game-spec.json"
    spec = json_file(revised_source)
    assert spec["title"] == after_design["title"]
    assert spec["game_id"] == first_spec["game_id"] == GAME_ID
    assert spec["platforms"] == after_design["platforms"]
    assets = spec["assets"]
    assert set(assets) == {"background", "checkpoint_sound"}
    assert (revised_source.parent / assets["background"]).read_bytes() == png()
    assert (revised_source.parent / assets["checkpoint_sound"]).read_bytes() == replacement.read_bytes()
    prompt = model_prompt(revise_calls)
    assert instructions in prompt
    assert before_design["title"] in prompt or json.dumps(before_design["title"])[1:-1] in prompt
    for private_name in (background.name, sound.name, replacement.name, brief.name, str(tmp_path)):
        assert private_name not in original_prompt
        assert private_name not in prompt
    return revised


def test_cli_builds_and_revises_using_a_loopback_model_double(model_built_revision):
    assert (model_built_revision / "parkour.tscn").is_file()


def test_model_revision_is_playable_in_godot(tmp_path, model_built_revision):
    from test_godot_game_pipeline import assert_godot_ok, godot_engine, run_godot, SMOKE_COVERAGE, SMOKE_PASS

    binary, env = godot_engine(tmp_path / "isolated-godot-profile")
    prefix = ["--headless", "--path", str(model_built_revision)]
    assert_godot_ok(run_godot(binary, [*prefix, "--import"], env))
    result = run_godot(binary, [*prefix, "--fixed-fps", "60", "--", "--smoke-test"], env)
    log = assert_godot_ok(result)
    assert SMOKE_PASS in result.stdout.splitlines(), log
    assert SMOKE_COVERAGE in result.stdout.splitlines(), log


def test_client_does_not_use_proxy_environment(tmp_path, monkeypatch):

    def proxy(_path):
        return answer({"error": "Loomis must never use this proxy"}, status=500)

    original_lookup = socket.getaddrinfo

    def numeric_only(host, *args, **kwargs):
        assert host == "127.0.0.1", "localhost must not depend on host lookup or resolve off loopback"
        return original_lookup(host, *args, **kwargs)

    with local_server(proxy) as (proxy_url, proxy_calls), local_server() as (url, calls):
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            monkeypatch.setenv(name, proxy_url)
        monkeypatch.setenv("NO_PROXY", "")
        monkeypatch.setenv("no_proxy", "")
        monkeypatch.setattr(socket, "getaddrinfo", numeric_only)
        revision = generate_godot_parkour(
            "Собери короткую трассу с чекпоинтом.", tmp_path / "builds",
            model=MODEL, game_id=GAME_ID, ollama_url=url.replace("127.0.0.1", "localhost"), timeout=4,
        )
    assert (revision / "project.godot").is_file()
    assert requests_to(calls) == PATHS
    assert not proxy_calls


@pytest.mark.parametrize("stage", ["/api/status", "/api/tags", "/api/show", "/api/chat"])
def test_client_never_follows_http_redirects(tmp_path, stage):
    output = tmp_path / "builds"
    with local_server() as (target, redirect_calls):
        def get_reply(path):
            if path == stage:
                return answer({}, status=307, Location=f"{target}{path}")
            return ollama_reply(path)

        with local_server(get_reply) as (url, calls):
            result = cli(url, output, "--request", "Паркур", "--model", MODEL, "--game-id", GAME_ID)
    assert result.returncode == 2, result.stdout + "\n" + result.stderr
    assert not result.stdout.strip()
    assert requests_to(calls) == PATHS[:PATHS.index(stage) + 1]
    assert not redirect_calls
    assert not output.exists() or not snapshot(output)


@pytest.mark.parametrize("override", [
    {"ollama_url": "http://example.invalid:11434"},
    {"ollama_url": "http://192.0.2.1:11434"},
    {"ollama_url": "http://127.0.0.1:11434/api/chat"},
    {"ollama_url": "http://127.0.0.1:11434?ignored=1"},
    {"ollama_url": "http://user:pass@127.0.0.1:11434"},
    {"model": "fixture:cloud"},
    {"model": "fixture:latest-cloud"},
    {"model": "models.example.invalid/team/fixture:latest"},
    {"request": "X" * 4001},
])
def test_invalid_local_input_stops_before_network(tmp_path, monkeypatch, override):
    def forbidden(*args, **kwargs):
        pytest.fail("A rejected input must not reach DNS or connect to a server")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    settings = {
        "request": "Собери паркур.", "output_root": tmp_path / "builds",
        "model": MODEL, "game_id": GAME_ID, **override,
    }
    with pytest.raises(ValueError):
        generate_godot_parkour(**settings)
    assert not settings["output_root"].exists() or not snapshot(settings["output_root"])


def test_wrong_id_for_prior_revision_stops_before_model(tmp_path):
    output = tmp_path / "builds"
    first = build_godot_parkour(EXAMPLE, output)
    before = snapshot(output)
    with local_server() as (url, calls):
        result = cli(
            url, output, "--request", "Подними финиш.", "--model", MODEL,
            "--prior-spec", first / "source" / "game-spec.json", "--game-id", "other-game",
        )
    assert result.returncode == 2, result.stdout + "\n" + result.stderr
    assert not calls
    assert snapshot(output) == before


@pytest.mark.parametrize(("stage", "failure"), [
    ("/api/status", "cloud_enabled"),
    ("/api/status", "unsupported_status"),
    ("/api/status", "invalid_status_type"),
    ("/api/tags", "model_missing"),
    ("/api/tags", "remote_tag"),
    ("/api/show", "remote_show"),
    ("/api/chat", "provider_failure"),
    ("/api/chat", "remote_chat"),
    ("/api/chat", "overlarge_response"),
    ("/api/chat", "non_json_envelope"),
    ("/api/chat", "unfinished"),
    ("/api/chat", "nondesign_content"),
    ("/api/chat", "illegal_asset"),
    ("/api/chat", "illegal_id"),
    ("/api/chat", "unreachable_layout"),
])
def test_model_failures_leave_previous_revision_intact(tmp_path, stage, failure):
    from worker.gamedev import build_godot_parkour

    output = tmp_path / "builds"
    first = build_godot_parkour(EXAMPLE, output)
    before = snapshot(output)

    def get_reply(path):
        if path != stage:
            return ollama_reply(path)
        if failure == "cloud_enabled":
            return answer({"cloud": {"disabled": False}})
        if failure == "unsupported_status":
            return answer({"error": "Not found"}, status=404)
        if failure == "invalid_status_type":
            return answer({"cloud": {"disabled": "true"}})
        if failure == "model_missing":
            return answer({"models": []})
        if failure == "remote_tag":
            return answer({"models": [{
                "name": MODEL, "model": MODEL, "size": 4096,
                "details": {"format": "gguf"}, "remote_model": "fixture:cloud",
                "remote_host": "https://example.invalid",
            }]})
        if failure == "remote_show":
            return answer({
                "details": {"format": "gguf"}, "model_info": {"general.architecture": "llama"},
                "remote_model": "fixture:cloud", "remote_host": "https://example.invalid",
            })
        if failure == "provider_failure":
            return answer({"error": "Simulated model error"}, status=503)
        if failure == "remote_chat":
            return answer(model_answer(remote_model="fixture:cloud", remote_host="https://example.invalid"))
        if failure == "overlarge_response":
            return answer(model_answer(unused="X" * (2 * 1024 * 1024)))
        if failure == "non_json_envelope":
            return answer(b"not JSON")
        if failure == "unfinished":
            return answer(model_answer(done=False))
        candidate = design()
        if failure == "illegal_asset":
            candidate["assets"] = {"background": "some-other-file.png"}
        elif failure == "illegal_id":
            candidate["game_id"] = "other-id"
        elif failure == "unreachable_layout":
            candidate["platforms"][-1]["x"] += 126
        if failure == "nondesign_content":
            return answer({"done": True, "message": {"role": "assistant", "content": "not a design"}})
        return answer(model_answer(candidate))

    with local_server(get_reply) as (url, calls):
        result = cli(
            url, output, "--request", "Измени игру.", "--model", MODEL,
            "--prior-spec", first / "source" / "game-spec.json",
        )
    assert result.returncode == 2, result.stdout + "\n" + result.stderr
    assert result.stderr.strip() and "Traceback" not in result.stderr
    assert not result.stdout.strip()
    expected = PATHS[:PATHS.index(stage) + 1]
    if failure in {"nondesign_content", "unreachable_layout"}:
        expected = [*expected, "/api/chat"]
    assert requests_to(calls) == expected
    assert snapshot(output) == before


def test_invalid_layout_can_be_repaired_once_before_any_build(tmp_path):
    output = tmp_path / "builds"
    attempts = 0

    def get_reply(path):
        nonlocal attempts
        if path != "/api/chat":
            return ollama_reply(path)
        # A first response can describe an impossible jump. It must not
        # create a directory that the second response could overwrite.
        assert not output.exists() or not snapshot(output)
        attempts += 1
        candidate = design()
        if attempts == 1:
            candidate["platforms"][-1]["x"] += 126
        return answer(model_answer(candidate))

    with local_server(get_reply) as (url, calls):
        result = cli(url, output, "--request", "Обнови трассу.", "--model", MODEL, "--game-id", GAME_ID)
    revision = cli_project(result, output / GAME_ID)
    assert attempts == 2 and requests_to(calls) == [*PATHS, "/api/chat"]
    assert list((output / GAME_ID).iterdir()) == [revision]
    assert json_file(revision / "source" / "game-spec.json")["platforms"] == design()["platforms"]


def test_unchanged_model_design_does_not_create_new_revision(tmp_path):
    output = tmp_path / "builds"
    first = build_godot_parkour(EXAMPLE, output)
    before = snapshot(output)
    with local_server() as (url, _calls):
        result = cli(
            url, output, "--request", "Сделай новый вариант.", "--model", MODEL,
            "--prior-spec", first / "source" / "game-spec.json",
        )
    assert result.returncode == 2, result.stdout + "\n" + result.stderr
    assert not result.stdout.strip()
    assert snapshot(output) == before
