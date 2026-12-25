"""Isolated QA for the real embedded backend, with a disposable HTTPS model double."""

import argparse
import contextlib
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import secrets
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

import httpx
import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO))
from backend.core.local_ports import read_desktop_port
from backend.release import PROFILE_FOLDER, RELEASE

_ROUTE = "/api/desktop/game-designs"
_OWNER, _OTHER, _GUEST = 101, 102, 103
_QA_MODELS = [(1, "QA fixture", "qa-fake"),
              (2, "QA Level design", "qa-advisor-level"),
              (3, "QA Playtest", "qa-advisor-playtest"),
              (4, "QA No reply", "qa-no-reply")]


def _certificate(root):
    """Trust this one ephemeral loopback certificate only in the QA child."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Loomis QA loopback")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(hours=2))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(key, hashes.SHA256()))
    certificate, private_key = root / "loopback.crt", root / "loopback.key"
    certificate.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private_key.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()))
    return certificate, private_key


@contextlib.contextmanager
def _model_double(root, *, check_requests=None, check_behavior=None):
    cert, key = _certificate(root)
    spec = json.loads((_REPO / "docs/examples/godot-parkour.json").read_text(encoding="utf-8"))
    for field in ("version", "game_id", "assets"):
        spec.pop(field, None)
    calls, probes = [], []

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_HEAD(self):
            probes.append((self.path, self.headers.get("Authorization"), self.headers.get("Content-Length")))
            self.send_response(405)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            if self.path != "/v1/chat/completions" or self.headers.get("Authorization") != "Bearer local-fixture":
                self.send_error(404)
                return
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 100_000:
                self.send_error(400)
                return
            payload = json.loads(self.rfile.read(size))
            content = payload["messages"][-1]["content"]
            checking = isinstance(content, str) and (
                content.strip() == "Ответь одним словом: OK" or content.startswith("Call loomis_check once with code ")
            )
            prompt = {"request": "QA model check"} if checking else json.loads(content)
            if prompt.get("task") == "game_plan_discussion":
                if prompt.get("role") == "advisor":
                    text = "Сначала проверьте основную механику, управление и условие победы."
                else:
                    text = ("1. Сделать короткий уровень с рабочим управлением.\n"
                            "2. Добавить препятствия, контрольную точку и финиш.\n"
                            "3. Проверить перезапуск, переход к финишу и открытие в редакторе.")
                    if prompt.get("feedback"):
                        text += "\n4. Уточнить последнее препятствие по замечанию пользователя."
                result = json.dumps({
                    "id": "qa-plan", "object": "chat.completion", "created": 1,
                    "model": payload.get("model", "qa-fake"),
                    "choices": [{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant", "content": text}}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(result)))
                self.end_headers()
                self.wfile.write(result)
                return
            tag = prompt["request"]
            if tag == "QA Godot plan integration" and not prompt.get("approved_plan", "").strip():
                self.send_error(422)
                return
            model = payload.get("model", "qa-fake")
            if checking and check_requests is not None:
                check_requests.append({"model": model, "tools": payload.get("tools"), "content": content.strip()})
            if checking and check_behavior and check_behavior(self, model):
                return
            if checking and model in {"qa-slow-tools", "qa-ready-tools"}:
                if model == "qa-slow-tools":
                    time.sleep(16)
                code = content.split("with code ")[1].split(".")[0]
                text = json.dumps({"tool": "loomis_check", "arguments": {"code": code}})
                data = json.dumps({
                    "id": "test", "object": "chat.completion", "created": 1, "model": model,
                    "choices": [{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant", "content": text}}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if model == "qa-no-reply":
                result = b'{"error":{"message":"QA test key rejected","type":"invalid_request_error"}}'
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(result)))
                self.end_headers()
                self.wfile.write(result)
                return
            if not checking:
                calls.append(tag if model == "qa-fake" else f"{tag} [{model}]")
            if tag == "QA no route" or (tag == "QA route recovery" and calls.count(tag) == 1):
                result = json.dumps({"error": {
                    "message": f"No channel is available for model {model} in group default right now. "
                               "Try again later or use a key in another group. (request id: private-test)",
                    "type": "new_api_error", "code": "model_not_found", "param": "",
                }}).encode()
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                if tag == "QA no route":
                    self.send_header("Retry-After", "90")
                self.send_header("Content-Length", str(len(result)))
                self.end_headers()
                self.wfile.write(result)
                return
            if tag in {"QA team", "QA Godot traffic"} and model == "qa-fake" and prompt.get("team_advice") != [
                "Fixture suggestion from qa-advisor-level", "Fixture suggestion from qa-advisor-playtest",
            ]:
                self.send_error(422)
                return
            # Isolated fixtures deliberately leave time to inspect live lamps.
            if tag == "QA Godot traffic":
                time.sleep(3.2)
            elif tag == "QA team":
                time.sleep(0.7)
            if tag == "QA drop after dispatch":
                # A response started; a second provider call would be a duplicate.
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "1024")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b'{"id":')
                self.wfile.flush()
                self.close_connection = True
                return
            blueprint = ({**spec, "title": f"Loomis {tag}"}
                         if tag in {"QA Godot", "QA Roblox", "QA Godot Rev 2", "QA Roblox Rev 2", "QA Godot traffic"} else spec)
            if tag in {"Night Sprint", "Night Sprint II"}:
                blueprint = {**spec, "title": tag}
            if prompt.get("universal"):
                blueprint = {"kind": "parkour", "design": blueprint}
                if tag == "QA unsupported":
                    blueprint = {"kind": "unsupported", "design": None}
                elif tag in {"QA collection", "QA collection revision", "QA Roblox collection", "Quartz Maze", "Quartz Maze II"}:
                    grid = ["#" * 20] + ["#" + "." * 18 + "#" for _ in range(10)] + ["#" * 20]
                    grid[2] = "#.P.C..#...........#"
                    grid[8] = "#......#..C......E.#"
                    blueprint = {"kind": "collection", "design": {"title": tag, "grid": grid}}
            response = json.dumps({
                "id": "qa-design", "object": "chat.completion", "created": 1, "model": "qa-fake",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": (
                                 "OK" if checking else (f"Fixture suggestion from {model}"
                                     if model != "qa-fake" else json.dumps(blueprint))
                             )}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4} if checking
                         else {"prompt_tokens": 24, "completion_tokens": 13, "total_tokens": 37},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as listener:
        listener.socket = context.wrap_socket(listener.socket, server_side=True)
        worker = threading.Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        worker.start()
        try:
            yield f"https://127.0.0.1:{listener.server_port}/v1", cert, calls, probes
        finally:
            listener.shutdown()
            worker.join(timeout=3)


class EmbeddedHttp:
    def __init__(self, base, secret):
        self.base = base
        self.secret = secret
        self.http = build_opener(ProxyHandler({}))

    def auth(self, user=None):
        if user is None:
            return {}
        now = datetime.now(timezone.utc)
        token = jwt.encode({"sub": str(user), "iat": now, "exp": now + timedelta(minutes=5)},
                           self.secret, algorithm="HS256")
        return {"Authorization": "Bearer " + token}

    def json(self, path, *, user=None, body=None, expected=200):
        headers = self.auth(user)
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self.base + path, data=json.dumps(body).encode() if body is not None else None,
                          headers=headers)
        try:
            with self.http.open(request, timeout=3) as reply:
                code, payload = reply.status, json.load(reply)
        except HTTPError as reply:
            with reply:
                code, payload = reply.code, json.load(reply)
        if code != expected:
            raise RuntimeError(f"Unexpected response for {path}: HTTP {code}, expected {expected}")
        return payload


@contextlib.contextmanager
def _backend(command, cwd, profile, cert, secret, *, source, broken_proxy=False):
    import os

    port_file, log = profile / "port", profile / "backend.log"
    port_file.unlink(missing_ok=True)
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "PATH", "WINDIR") if key in os.environ}
    temp = profile / "tmp"
    temp.mkdir(exist_ok=True)
    env.update(TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp), HOME=str(profile),
               USERPROFILE=str(profile), LOCALAPPDATA=str(profile), APPDATA=str(profile),
               LOOMIS_DESKTOP_CHILD="1", LOOMIS_DESKTOP_EMBEDDED="1", LOOMIS_PORT="0",
               LOOMIS_DESKTOP_PORT_FILE=str(port_file), LOOMIS_DESKTOP_STDERR=str(log),
               LOOMIS_RELAY_URL="http://127.0.0.1:1", SSL_CERT_FILE=str(cert), NO_PROXY="127.0.0.1,localhost",
               SECRET_KEY=secret, HF_HUB_OFFLINE="1", GIT_CONFIG_NOSYSTEM="1")
    if broken_proxy:
        # Only the disposable backend sees this deliberately unreachable proxy.
        env.update(HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1",
                   ALL_PROXY="http://127.0.0.1:1", NO_PROXY="")
    if source:
        env.update(LOOMIS_DATA_DIR=str(profile / "Loomis"), PYTHONPATH=str(_REPO),
                   DATABASE_URL=f"sqlite+aiosqlite:///{(profile / 'Loomis' / 'loomis.db').as_posix()}")
    with (profile / "stdio.log").open("ab") as output, subprocess.Popen(
        command, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=output, stderr=output,
    ) as server:
        try:
            deadline = time.monotonic() + 60
            while server.poll() is None and time.monotonic() < deadline:
                if port := read_desktop_port(port_file):
                    client = EmbeddedHttp(f"http://127.0.0.1:{port}", secret)
                    try:
                        health = client.json("/health")
                    except (URLError, TimeoutError):
                        pass
                    else:
                        expected = {"status": "ok", "active_work": False}
                        if not source:
                            expected["desktop_version"] = RELEASE
                        if health != expected:
                            raise RuntimeError(f"Unexpected startup health response: {health}")
                        yield client
                        return
                time.sleep(0.25)
            raise RuntimeError("The isolated embedded backend did not start.\n"
                               + (profile / "stdio.log").read_text(errors="replace")[-3500:])
        finally:
            server.stdin.close()
            try:
                server.wait(timeout=20)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
                raise RuntimeError("The QA backend did not exit after its input pipe closed.") from None


def _seed(db, model_url):
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany("INSERT INTO users (id, central_account_id, created_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
                         [(_OWNER, 10101), (_OTHER, 10102), (_GUEST, None)])
        conn.executemany("""INSERT INTO user_model_presets
            (id, owner_id, name, adapter_type, config_json, supports_vision, supports_audio, created_at)
            VALUES (?, ?, ?, 'openai', ?, 0, 0, CURRENT_TIMESTAMP)""", [
                (number, _OWNER, name, json.dumps({"model": model, "api_key": "local-fixture", "base_url": model_url}))
                for number, name, model in _QA_MODELS
            ])


def _wait_receipt(client, job, want):
    path = f"{_ROUTE}/{job['request_id']}"
    expires = time.monotonic() + 8
    while time.monotonic() < expires:
        result = client.json(path, user=_OWNER)
        if result["state"] != "running":
            if result["state"] != want:
                raise RuntimeError(f"Expected {want} but got {result['state']} for {job['request']}")
            return result
        time.sleep(0.1)
    raise RuntimeError(f"Timed out waiting for {job['request']}")


def _stage_project_recovery(backend, db):
    image = b"\x89PNG\r\n\x1a\nqa fixture"
    attachment_id, deferred_id = map(str, (uuid4(), uuid4()))
    original = "QA old request"
    latest = "QA newer draft"
    attachment = {
        "version": 0, "text": "QA image caption", "delivery": {
            "request_id": attachment_id, "question": "QA image caption",
            "attachment": {"name": "sample.png", "size": len(image), "sha256": sha256(image).hexdigest()},
        },
    }
    deferred = {
        "version": 0, "text": latest, "delivery": {
            "request_id": deferred_id, "question": original, "clear_on_complete": False,
        },
    }
    fingerprint = sha256(json.dumps([original, None], separators=(",", ":")).encode()).hexdigest()
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany("""INSERT INTO projects(id,owner_id,sync_id,revision,name,created_at,updated_at)
            VALUES(?,?,?,1,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
            [(number, _OWNER, str(uuid4()), f"QA project {number}") for number in (1, 2)])
        conn.execute("""INSERT INTO project_chat_receipts(project_id,request_id,fingerprint,state,created_at)
            VALUES(2,?,?, 'pending',CURRENT_TIMESTAMP)""", (deferred_id, fingerprint))
    with httpx.Client(base_url=backend.base, headers=backend.auth(_OWNER), timeout=5, trust_env=False) as client:
        staged = client.put("/api/projects/1/chat/draft/attachment", data={"draft": json.dumps(attachment)},
                            files={"file": ("sample.png", image)})
        if staged.status_code != 200 or staged.json().get("version") != 1:
            raise RuntimeError(f"Local attachment was not staged: HTTP {staged.status_code}")
        draft = client.put("/api/projects/2/chat/draft", json=deferred)
        draft.raise_for_status()
        result = client.post(f"/api/projects/2/chat/receipts/{deferred_id}/defer", json={"version": 1})
        expected = {"deferred": True, "draft": {"version": 2, "text": latest, "delivery": None}}
        if result.status_code != 200 or result.json() != expected:
            raise RuntimeError(f"Accepted request was not set aside safely: HTTP {result.status_code}")
        current = client.get(f"/api/projects/2/chat/receipts/{deferred_id}").json()
        if current != {"receipt_state": "pending", "deferred": True}:
            raise RuntimeError("A deferred request was lost before restart.")
    return image, attachment_id, deferred_id, original, latest


def _check_project_recovery(backend, saved, *, packaged):
    image, attachment_id, deferred_id, original, latest = saved
    path = f"/api/projects/1/chat/draft/attachment/{attachment_id}"
    root = "/api/projects/2/chat"
    with httpx.Client(base_url=backend.base, headers=backend.auth(_OWNER), timeout=5, trust_env=False) as client:
        restored = client.get(path)
        if restored.status_code != 200 or restored.content != image:
            raise RuntimeError("The original attachment did not survive the backend restart.")
        if client.get(path, headers=backend.auth(_OTHER)).status_code != 404:
            raise RuntimeError("The staged attachment was visible to another account.")
        if client.get(f"/api/projects/1/chat/receipts/{attachment_id}").json() != {"receipt_state": "not_found"}:
            raise RuntimeError("Saving an attachment unexpectedly dispatched it.")
        draft = client.get(root + "/draft").json()
        if draft.get("text") != latest or draft.get("delivery") is not None or not draft.get("has_deferred"):
            raise RuntimeError("The newer draft or deferred status did not survive.")
        requests = client.get(root + "/deferred").json().get("items", [])
        # The packaged Windows server exclusively owns the profile. On restart
        # no previous server can complete a still-pending claim.
        expected_state = "uncertain" if packaged else "pending"
        if len(requests) != 1 or requests[0].get("request_id") != deferred_id or requests[0].get("state") != expected_state:
            raise RuntimeError("An interrupted request did not retain its ID and recovery status.")
        result = client.post(root, json={"request_id": deferred_id, "question": original})
        if result.status_code != 200 or result.json() != {"receipt_state": expected_state}:
            raise RuntimeError("The original durable claim no longer prevents replay.")


def _wait_game_plan(client, path, request_id, state):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        candidate = client.json(path, user=_OWNER).get("plan")
        if candidate and candidate.get("request_id") == request_id and candidate.get("state") == state:
            return candidate
        if candidate and candidate.get("state") in {"rejected", "invalid_plan", "not_sent", "outcome_unknown", "channel_unavailable"}:
            raise RuntimeError(f"Planning terminated early: {candidate['state']}")
        time.sleep(0.06)
    raise RuntimeError(f"Game plan did not reach {state}.")


def _check_game_plan_discussion(client):
    game_id = "qa-planning"
    path = f"{_ROUTE}/plan/{game_id}"
    root = {"brief": "QA Godot plan integration", "engine": "godot4", "model_ids": [1, 2, 3]}
    first_id, second_id = str(uuid4()), str(uuid4())
    first_request = {**root, "request_id": first_id}
    client.json(path, user=_OWNER, body=first_request)
    first = _wait_game_plan(client, path, first_id, "ready")
    if len(first.get("responses", [])) < 2 or not first.get("text") or not first.get("digest"):
        raise RuntimeError("The plan did not include genuine model responses and a version digest.")
    if client.json(path, user=_OTHER).get("plan") is not None:
        raise RuntimeError("Another account could read the game plan.")
    client.json(path, user=_OWNER, body=first_request)
    if _wait_game_plan(client, path, first_id, "ready")["digest"] != first["digest"]:
        raise RuntimeError("A repeated plan request changed its result.")

    client.json(path, user=_OWNER, body={**root, "request_id": second_id,
        "parent_request_id": first_id, "feedback": "Упростить последнее препятствие."})
    updated = _wait_game_plan(client, path, second_id, "ready")
    if updated["digest"] == first["digest"] or updated["text"] == first["text"]:
        raise RuntimeError("The plan did not incorporate feedback into a new revision.")
    response = client.json(path + "/approve", user=_OWNER,
                           body={"request_id": second_id, "digest": updated["digest"]})
    if response["plan"]["state"] != "approved" or response["plan"]["digest"] != updated["digest"]:
        raise RuntimeError("The exact revised plan could not be approved.")
    request = {
        "request_id": str(uuid4()), "preset_id": 1, "reviewer_ids": [2, 3], "engine": "godot4",
        "game_id": game_id, "request": root["brief"], "universal": True,
        "approved_plan": {"request_id": second_id, "digest": updated["digest"]},
    }
    receipt = client.json(_ROUTE, user=_OWNER, body=request)
    if receipt["request_id"] != request["request_id"]:
        raise RuntimeError("The approved game plan did not open a build request.")
    result = _wait_receipt(client, request, "ready")
    if not result.get("design") or result["known_tokens"] != 111:
        raise RuntimeError("The approved game could not produce a verified receipt.")
    # Two three-model discussions (20 tokens per call) plus one normal design.
    stats = client.json(f"{_ROUTE}/stats/{game_id}", user=_OWNER)
    if stats["total_tokens"] != 231:
        raise RuntimeError(f"Planning and build usage were not both recorded: {stats['total_tokens']}.")
    if stats["completed_steps"] != 0:
        raise RuntimeError("An HTTP plan or design reply was counted as a published local build.")
    print("LOOMIS_GAME_PLAN_OK: team discussion, revised text, exact approval, design, accounting", flush=True)


def _check_project_tools(backend, db, model_url):
    """Run the same per-model requests as Desktop against the actual candidate."""
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany("""INSERT INTO user_model_presets
            (id, owner_id, name, adapter_type, config_json, supports_vision, supports_audio, created_at)
            VALUES (?, ?, ?, 'openai', ?, 0, 0, CURRENT_TIMESTAMP)""", [
                (number, _OWNER, model, json.dumps({"model": model, "api_key": "local-fixture",
                                                    "base_url": model_url}))
                for number, model in ((5, "qa-slow-tools"), (6, "qa-ready-tools"))
            ])
    with httpx.Client(base_url=backend.base, headers=backend.auth(_OWNER), timeout=75, trust_env=False) as client:
        for preset, expected in ((5, 201), (4, 400), (6, 201)):
            reply = client.post("/api/projects/1/agents/from-hub", json={"preset_ids": [preset]})
            if reply.status_code != expected:
                raise RuntimeError(f"Unexpected result for model {preset}: HTTP {reply.status_code}")
        result = client.get("/api/projects/1/agents")
        result.raise_for_status()
        agents = sorted((row["model"], row["settings"].get("tool_check")) for row in result.json())
        if agents != [("qa-ready-tools", "json"), ("qa-slow-tools", "json")]:
            raise RuntimeError("The surviving project models did not have verified tools.")
    print("LOOMIS_PROJECT_TOOLS_OK: 16s response, rejected key, two saved models")


def check_game_design_transport(command, cwd, profile, *, source=False, broken_proxy=False):
    """Exercise auth, successful designs, dropped provider response and persisted receipts."""
    profile.mkdir()
    storage = profile / ("Loomis" if source else PROFILE_FOLDER)
    storage.mkdir()
    db = storage / "loomis.db"
    secret = secrets.token_hex(32)
    jobs = [{"request_id": str(uuid4()), "preset_id": 1, "engine": engine, "game_id": "qa-game", "request": tag}
            for engine, tag in [
                ("godot4", "QA Godot"), ("roblox-studio", "QA Roblox"), ("roblox-studio", "QA drop after dispatch"),
                ("roblox-studio", "QA team"),
            ]]
    jobs[-1]["reviewer_ids"] = [2, 3]
    for engine, label in (("godot4", "QA collection"), ("godot4", "QA unsupported"),
                          ("roblox-studio", "QA Roblox collection"), ("godot4", "QA route recovery"),
                          ("godot4", "QA no route")):
        jobs.append({"request_id": str(uuid4()), "preset_id": 1, "engine": engine,
                     "game_id": "qa-game", "request": label, "universal": True})
    with _model_double(profile) as (model_url, cert, calls, probes):
        with _backend(command, cwd, profile, cert, secret, source=source, broken_proxy=broken_proxy) as client:
            if not db.is_file():
                raise RuntimeError("No disposable test profile database was created.")
            _seed(db, model_url)
            saved_chat = _stage_project_recovery(client, db)
            client.json(_ROUTE + "/models", expected=401)
            client.json(_ROUTE + "/models", user=_GUEST, expected=403)
            if client.json(_ROUTE + "/models", user=_OWNER) != [{"id": n, "name": name, "provider": "openai", "model": model} for n, name, model in _QA_MODELS]:
                raise RuntimeError("Model list did not expose exactly the owner's test presets.")
            client.json(_ROUTE, user=_OTHER, body=jobs[0], expected=422)
            probe = client.json(_ROUTE + "/models/1/connection", user=_OWNER)
            if probe != {"state": "responded", "http_status": 405} or probes != [("/", None, None)] or calls:
                raise RuntimeError("The provider address check must not send auth, model input, or a request body.")
            client.json(_ROUTE + "/models/1/connection", user=_OTHER, expected=404)
            check = client.json(_ROUTE + "/models/check", user=_OWNER, body={"preset_ids":[1,2,3]})
            if check.get("state") != "ready" or [row["id"] for row in check["models"]] != [1,2,3]:
                raise RuntimeError("The configured game team did not return real replies.")
            failed = client.json(_ROUTE + "/models/check", user=_OWNER, body={"preset_ids":[4]})
            if failed.get("state") != "failed" or failed["models"][0]["state"] != "credentials":
                raise RuntimeError("The declined test model was falsely accepted.")
            denied = client.json(_ROUTE + "/models/check", user=_OTHER, body={"preset_ids":[1]})
            if denied.get("state") != "unavailable":
                raise RuntimeError("The team probe did not enforce account scope.")
            observed = []
            for index, job in enumerate(jobs):
                client.json(_ROUTE, user=_OWNER, body=job)
                progress_path = f"{_ROUTE}/progress/qa-game?request_id={job['request_id']}"
                if index == 3:
                    expires = time.monotonic() + 2.5
                    while time.monotonic() < expires:
                        live = client.json(progress_path, user=_OWNER)
                        lamps = {card["status"] for card in live["agents"]}
                        if {"working", "waiting"} <= lamps:
                            break
                        time.sleep(0.05)
                    else:
                        raise RuntimeError("The live roster did not distinguish working and queued models.")
                    if client.json(progress_path, user=_OTHER)["agents"]:
                        raise RuntimeError("The live roster was exposed across accounts.")
                state = {2: "outcome_unknown", 5: "unsupported", 8: "channel_unavailable"}.get(index, "ready")
                result = _wait_receipt(client, job, state)
                tokens = [37, 37, 0, 111, 37, 37, 37, 37, 0][index]
                if (result["engine"] != job["engine"] or result["known_tokens"] != tokens
                        or result["usage_unknown"] != (index == 2)):
                    raise RuntimeError(f"Wrong receipt accounting for {job['request']}")
                if index == 3 and (result.get("team_size"), result.get("team_completed")) != (3, 3):
                    raise RuntimeError("The team did not complete all three stages.")
                if index == 3:
                    receipts = client.json(progress_path, user=_OWNER)
                    if len(receipts["agents"]) != 3 or any(card["status"] != "completed" for card in receipts["agents"]):
                        raise RuntimeError("The live roster lost a confirmed model response.")
                if state == "ready" and (result.get("design") or {}).get("game_id") != "qa-game":
                    raise RuntimeError("The model design did not reach the owner's receipt.")
                if index in (4, 6) and result["design"].get("kind") != "collection":
                    raise RuntimeError("The collection idea was not routed to its own design schema.")
                if index == 5 and result["design"] is not None:
                    raise RuntimeError("An unsupported idea was replaced with a generated design.")
                client.json(f"{_ROUTE}/{job['request_id']}", user=_OTHER, expected=404)
                observed.append(result)
        with _backend(command, cwd, profile, cert, secret, source=source, broken_proxy=broken_proxy) as client:
            _check_project_recovery(client, saved_chat, packaged=not source)
            for job, expected in zip(jobs, observed, strict=True):
                if client.json(_ROUTE, user=_OWNER, body=job) != expected:
                    raise RuntimeError("A restarted backend did not return the saved design receipt.")
            expected = [job["request"] for job in jobs[:3]] + [
                "QA team [qa-advisor-level]", "QA team [qa-advisor-playtest]", "QA team",
                "QA collection", "QA unsupported", "QA Roblox collection",
                "QA route recovery", "QA route recovery", "QA no route",
            ]
            if calls != expected:
                raise RuntimeError(f"Provider stages did not occur once in the expected order: {calls}")
            with contextlib.closing(sqlite3.connect(db)) as conn:
                tokens = [row[0] for row in conn.execute(
                    "SELECT total_tokens_used FROM user_model_presets WHERE owner_id = ? ORDER BY id", (_OWNER,)
                )]
            if tokens != [263, 41, 41, 0]:
                raise RuntimeError(f"Wrong known usage after routing recovery and restart: {tokens}")
            print("LOOMIS_ROUTE_RECOVERY_OK: 503 then success, long Retry-After, no replay after restart")
            _check_game_plan_discussion(client)
            if calls.count("QA Godot plan integration") != 1:
                raise RuntimeError("The approved design was submitted more than once.")
            _check_project_tools(client, db, model_url)
    print("LOOMIS_PROJECT_RECOVERY_OK: local attachment, restart, deferred status, new draft, original claim")
    print("LOOMIS_GAME_TRANSPORT_OK: owner, credential-free probe, Godot, Roblox, free-form routing, unsupported, teams, lost response, restart, no duplicate usage")


def main():
    from tempfile import TemporaryDirectory
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--broken-proxy", action="store_true",
                        help="Set an unreachable proxy for the test backend only")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="loomis-qa-") as directory:
        root = Path(directory)
        check_game_design_transport([sys.executable, "-m", "backend.main"], root, root / "profile",
                                    source=True, broken_proxy=args.broken_proxy)


if __name__ == "__main__":
    main()
