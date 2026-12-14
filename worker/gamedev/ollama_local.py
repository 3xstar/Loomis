"""Minimal Ollama transport for trusted local-only servers. Never pulls models."""

import http.client
import json
import math
import re
import time
from contextlib import closing

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_TIMEOUT = 120.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_LOOPBACK = re.compile(r"http://(127\.0\.0\.1|localhost|\[::1\])(?::([1-9][0-9]{0,4}))?/?\Z")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,71}(?::[A-Za-z0-9][A-Za-z0-9._-]{0,47})?\Z")
_CLOUD_TOKEN = re.compile(r"(?:^|[.:_-])cloud(?:[.:_-]|$)", re.IGNORECASE)
_LOCAL_SETUP = ("Disable cloud features in the Ollama server (OLLAMA_NO_CLOUD=1 or "
                "disable_ollama_cloud in server.json), restart Ollama and try again.")


class LocalModelError(ValueError):
    """The local model could not safely produce an editable game design."""


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise LocalModelError("Local Ollama returned duplicate JSON fields.")
        result[key] = value
    return result


def _endpoint(url):
    match = _LOOPBACK.fullmatch(url) if isinstance(url, str) else None
    if not match:
        raise LocalModelError("Ollama URL must use HTTP on 127.0.0.1, localhost or [::1], with only a port.")
    name, port = match.groups()
    port = int(port or 11434)
    if port > 65535:
        raise LocalModelError("Ollama port must be between 1 and 65535.")
    # Do not let a custom hosts file or DNS resolver send prompts off this machine.
    return ("::1" if name == "[::1]" else "127.0.0.1"), port


def _model_name(name):
    if (not isinstance(name, str) or not _MODEL.fullmatch(name) or _CLOUD_TOKEN.search(name)):
        raise LocalModelError("Choose an installed local Ollama model by its unqualified name[:tag], not a cloud model.")
    return name if ":" in name else name + ":latest"


def _remote(obj):
    return any(obj.get(field) not in (None, "") for field in ("remote_host", "remote_model"))


def _gguf(obj):
    details = obj.get("details")
    return isinstance(details, dict) and details.get("format") == "gguf"


class OllamaLoopback:
    """One bounded generation session using only status, tags, show and chat."""

    def __init__(self, model, url=DEFAULT_OLLAMA_URL, timeout=DEFAULT_TIMEOUT):
        self.host, self.port = _endpoint(url)
        self.model = _model_name(model)
        if (type(timeout) not in (int, float) or not 0 < timeout <= 600
                or not math.isfinite(timeout)):
            raise LocalModelError("Ollama timeout must be greater than 0 and no more than 600 seconds.")
        self.deadline = time.monotonic() + timeout

    def _remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise LocalModelError("Local Ollama timed out. Try a smaller installed model or increase --timeout.")
        return remaining

    def _json(self, name, data=None):
        # HTTPConnection sends directly to the numeric loopback address, ignores all
        # HTTP_PROXY settings, and does not implement redirect following.
        try:
            with closing(http.client.HTTPConnection(self.host, self.port, timeout=self._remaining())) as client:
                body = None if data is None else json.dumps(data).encode("utf-8")
                client.request("GET" if body is None else "POST", "/api/" + name, body,
                               {"Content-Type": "application/json", "Accept": "application/json"})
                with client.getresponse() as response:
                    if 300 <= response.status < 400:
                        raise LocalModelError("Local Ollama sent an HTTP redirect; no redirect was followed.")
                    if response.status != 200:
                        if name == "status" and response.status in (404, 405, 501):
                            raise LocalModelError("This Ollama version cannot confirm local-only mode. "
                                                  "Update Ollama, then disable cloud features.")
                        raise LocalModelError(f"Local Ollama {name} failed (HTTP {response.status}). "
                                              "Check the selected installed model and Ollama settings.")
                    raw = bytearray()
                    while True:
                        remaining = self._remaining()
                        if client.sock is not None:
                            client.sock.settimeout(remaining)
                        chunk = response.read1(min(65536, MAX_RESPONSE_BYTES + 1 - len(raw)))
                        if not chunk:
                            break
                        raw.extend(chunk)
                        if len(raw) > MAX_RESPONSE_BYTES:
                            raise LocalModelError("Local Ollama response exceeded the size limit.")
            self._remaining()
            value = json.loads(raw, object_pairs_hook=_object)
        except LocalModelError:
            raise
        except TimeoutError:
            raise LocalModelError("Local Ollama timed out. Try a smaller installed model or increase --timeout.") from None
        except (OSError, http.client.HTTPException):
            raise LocalModelError("Could not reach local Ollama. Start Ollama and check its local address.") from None
        except (ValueError, RecursionError):
            raise LocalModelError("Local Ollama did not return valid JSON.") from None
        if not isinstance(value, dict) or value.get("error"):
            raise LocalModelError(f"Local Ollama {name} did not complete successfully.")
        return value

    def check_model(self):
        cloud = self._json("status").get("cloud")
        if not isinstance(cloud, dict) or cloud.get("disabled") is not True:
            raise LocalModelError("Local-only Ollama mode was not confirmed. " + _LOCAL_SETUP)
        models = self._json("tags").get("models")
        if not isinstance(models, list):
            raise LocalModelError("Local Ollama did not return the installed model list.")
        entries = [
            entry for entry in models
            if isinstance(entry, dict) and self.model in (entry.get("name"), entry.get("model"))
        ]
        if not entries:
            raise LocalModelError(f"Local model {self.model} is not installed. Run 'ollama list' to choose "
                                  "an installed model or install it separately. Loomis did not download anything.")
        if len(entries) != 1:
            raise LocalModelError("Local Ollama returned ambiguous model metadata.")
        entry = entries[0]
        if (_remote(entry) or not _gguf(entry) or type(entry.get("size")) is not int
                or entry["size"] <= 0
                or any(entry.get(key) not in (None, "", self.model) for key in ("name", "model"))):
            raise LocalModelError("The chosen model is not a confirmed installed local GGUF model.")
        info = self._json("show", {"model": self.model})
        arch = info.get("model_info")
        caps = info.get("capabilities")
        if (_remote(info) or not _gguf(info) or not isinstance(arch, dict)
                or not isinstance(arch.get("general.architecture"), str)
                or not arch["general.architecture"].strip()
                or (caps is not None and (not isinstance(caps, list) or "completion" not in caps))):
            raise LocalModelError("Local Ollama could not confirm a text-generating local GGUF model.")

    def complete(self, system, request, schema):
        reply = self._json("chat", {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": request}],
            "stream": False,
            "format": schema,
            "options": {"temperature": 0, "num_ctx": 8192, "num_predict": 2048},
        })
        result = reply.get("message")
        if _remote(reply) or reply.get("model") not in (None, self.model):
            raise LocalModelError("Local Ollama reported a different or remote model; no revision was built.")
        if (reply.get("done") is not True or not isinstance(result, dict)
                or result.get("role") != "assistant" or result.get("tool_calls")
                or not isinstance(result.get("content"), str)):
            raise LocalModelError("Local Ollama did not return a completed assistant design.")
        return result["content"]
