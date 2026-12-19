"""A local model should not depend on the machine-wide HTTP proxy."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from worker.adapters.api_adapter import ApiAgent


@pytest.mark.parametrize("proxy", [False, True])
def test_local_completion_uses_loopback_only(monkeypatch, proxy):
    calls = []

    class Local(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            data = json.dumps({"id": "test", "object": "chat.completion", "created": 0, "model": "demo",
                               "choices": [{"index": 0, "finish_reason": "stop",
                                            "message": {"role": "assistant", "content": "ready"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        for spelling in (name, name.lower()):
            monkeypatch.delenv(spelling, raising=False)
    if proxy:
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    with ThreadingHTTPServer(("127.0.0.1", 0), Local) as server:
        agent = ApiAgent("demo", f"http://127.0.0.1:{server.server_port}/v1", api_key="fixture")

        async def run():
            async with agent._completion(3) as complete:
                reply = await complete(model="demo", messages=[{"role": "user", "content": "hello"}])
                assert reply.choices[0].message.content == "ready"

        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            asyncio.run(run())
        finally:
            server.shutdown()
            thread.join()
    assert calls == ["/v1/chat/completions"]


def test_remote_providers_retain_proxy_settings():
    from worker.adapters.api_adapter import local_model_endpoint

    for url in ("http://localhost:11434/v1", "http://[::1]:11434", "http://127.0.0.1:8080"):
        assert local_model_endpoint(url)
    for url in ("https://provider.example", "https://localhost.example", "https://127.0.0.1@provider.example"):
        assert not local_model_endpoint(url)


def test_local_https_keeps_ca_and_ignores_proxy_for_probe_and_chat(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from scripts.check_game_design_transport import _model_double
    from backend.api.gamedev import provider_connection

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    for name in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy"):
        monkeypatch.delenv(name, raising=False)
    with _model_double(tmp_path) as (url, cert, calls, probes):
        monkeypatch.setenv("SSL_CERT_FILE", str(cert))
        preset = SimpleNamespace(adapter_type="api", config_json={"base_url": url})

        async def run():
            probe = await provider_connection(preset)
            agent = ApiAgent("qa-fake", url, api_key="local-fixture")
            async with agent._completion(5) as complete:
                reply = await complete(model="qa-fake", messages=[
                    {"role": "user", "content": "Ответь одним словом: OK"}])
            assert reply.choices[0].message.content == "OK"
            assert probe == {"state": "responded", "http_status": 405}

        asyncio.run(run())
        assert probes == [("/", None, None)]


def test_local_model_only_gets_explicit_keys(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "remote-only")
    monkeypatch.setenv("MY_LOCAL_KEY", "local-only")
    config = {"base_url": "http://localhost:11434/v1"}
    assert ApiAgent.from_config("local", config)._api_key() == "ollama"
    assert ApiAgent.from_config("local", dict(config, api_key_env="MY_LOCAL_KEY"))._api_key() == "local-only"
    assert ApiAgent.from_config("remote", {"base_url": "https://provider.test/v1"})._api_key() == "remote-only"


def test_external_provider_respects_socks_proxy_without_direct_retry(monkeypatch):
    from backend.api.gamedev import provider_connection
    from types import SimpleNamespace

    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        for spelling in (key, key.lower()):
            monkeypatch.delenv(spelling, raising=False)

    async def verify():
        destinations = []

        async def reject(reader, writer):
            try:
                greeting = await reader.readexactly(2)
                await reader.readexactly(greeting[1])
                writer.write(b"\x05\x00")
                await writer.drain()
                prefix = await reader.readexactly(5)
                host = await reader.readexactly(prefix[4])
                port = int.from_bytes(await reader.readexactly(2), "big")
                destinations.append((host, port))
                # Refuse the request without ever connecting to the target.
                writer.write(b"\x05\x05\x00\x01" + bytes(6))
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(reject, "127.0.0.1", 0) as proxy:
            port = proxy.sockets[0].getsockname()[1]
            monkeypatch.setenv("ALL_PROXY", f"socks5h://127.0.0.1:{port}")
            preset = SimpleNamespace(adapter_type="api", config_json={"base_url": "https://provider.invalid/v1"})
            result = await provider_connection(preset)
            assert result["state"] == "proxy"
            assert destinations == [(b"provider.invalid", 443)]

    asyncio.run(verify())
