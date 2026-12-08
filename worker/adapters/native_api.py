import json
import re
from urllib.parse import quote

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError, BadRequestError
from openai.types.chat import ChatCompletion


NATIVE_PROVIDERS = {
    "anthropic_api": ("https://api.anthropic.com/v1", "claude-sonnet-5-5", "ANTHROPIC_API_KEY"),
    "gemini_api": ("https://generativelanguage.googleapis.com/v1beta", "gemini-3.8-flash", "GEMINI_API_KEY"),
}


def content_parts(content, anthropic):
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    parts = []
    for part in content or ():
        if part["type"] == "text" and part["text"]:
            parts.append({"type": "text", "text": part["text"]} if anthropic else {"text": part["text"]})
        elif part["type"] == "image_url":
            mime, separator, data = part["image_url"]["url"].removeprefix("data:").partition(";base64,")
            if not separator or not mime.startswith("image/"):
                raise ValueError("Expected an inline base64 image.")
            parts.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}}
                         if anthropic else {"inlineData": {"mimeType": mime, "data": data}})
        elif part["type"] == "input_audio":
            if anthropic:
                raise ValueError("Anthropic Messages does not accept audio attachments.")
            audio = part["input_audio"]
            parts.append({"inlineData": {"mimeType": f"audio/{audio['format']}", "data": audio["data"]}})
    return parts


class NativeClient:
    def __init__(self, client, provider, base_url, key):
        self.client = client
        self.anthropic = provider == "anthropic_api"
        self.url = httpx.URL(base_url)
        self.key = key

    def payload(self, model, messages, tools, max_tokens, temperature):
        anthropic = self.anthropic
        system, turns, tool_names = [], [], {}
        parts_field = "content" if anthropic else "parts"
        for index, message in enumerate(messages):
            role = message["role"]
            content = message.get("content")
            if role == "system":
                system.append(content)
                continue
            if role == "tool":
                call_id = message["tool_call_id"]
                name, native_id = tool_names[call_id]
                role = "user"
                if anthropic:
                    parts = [{"type": "tool_result", "tool_use_id": call_id, "content": content}]
                else:
                    result = {"name": name, "response": {"output": content}}
                    if native_id:
                        result["id"] = native_id
                    parts = [{"functionResponse": result}]
            else:
                parts = content_parts(content, anthropic)
                if (anthropic and index == 1 and role == "user" and parts
                        and messages[0]["role"] == "system" and len(messages) > 2
                        and messages[2]["role"] == "user"):
                    parts[-1]["cache_control"] = {"type": "ephemeral"}
                if role == "assistant":
                    native_parts = message.get("reasoning_details") or []
                    native_calls = [part["functionCall"] for part in native_parts if "functionCall" in part]
                    for index, call in enumerate(message.get("tool_calls", ())):
                        function = call["function"]
                        native_id = native_calls[index].get("id") if index < len(native_calls) else None
                        tool_names[call["id"]] = function["name"], native_id
                    parts = native_parts or parts
                    if not anthropic:
                        role = "model"
            if parts:
                if turns and turns[-1]["role"] == role:
                    turns[-1][parts_field].extend(parts)
                else:
                    turns.append({"role": role, parts_field: parts})

        functions = [tool["function"] for tool in tools]
        if anthropic:
            body = {"model": model, "messages": turns, "max_tokens": max_tokens or 8192}
            if system:
                body["system"] = "\n\n".join(system)
            if functions:
                body["tools"] = [
                    {"name": fn["name"], "description": fn["description"], "input_schema": fn["parameters"]}
                    for fn in functions
                ]
            if temperature is not None:
                body["temperature"] = temperature
        else:
            body = {"contents": turns}
            if system:
                body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system)}]}
            if functions:
                body["tools"] = [{"functionDeclarations": [
                    {"name": fn["name"], "description": fn["description"], "parametersJsonSchema": fn["parameters"]}
                    for fn in functions
                ]}]
            generation = {"maxOutputTokens": max_tokens, "temperature": temperature}
            if config := {name: value for name, value in generation.items() if value is not None}:
                body["generationConfig"] = config
        return body

    async def request(self, model, payload):
        path = self.url.path.rstrip("/")
        if self.anthropic:
            if not path.endswith("/v1"):
                path += "/v1"
            path += "/messages"
            headers = {"x-api-key": self.key, "Authorization": f"Bearer {self.key}",
                       "anthropic-version": "2023-06-01"}
        else:
            if not re.search(r"/v1(?:beta)?(?:/|$)", path):
                path += "/v1beta"
            model = quote(model.removeprefix("models/"), safe="")
            path += f"/models/{model}:generateContent"
            headers = {"x-goog-api-key": self.key}
        url = self.url.copy_with(path=path, fragment=None)
        try:
            response = await self.client.post(url, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise APITimeoutError(request=exc.request) from exc
        except httpx.RequestError as exc:
            raise APIConnectionError(request=exc.request) from exc
        if not response.is_success:
            try:
                body = response.json()
            except ValueError:
                body = None
            detail = body.get("error") if isinstance(body, dict) else None
            detail = detail.get("message") if isinstance(detail, dict) else detail
            message = f"HTTP {response.status_code}: {detail or response.reason_phrase}"
            if self.key:
                message = message.replace(self.key, "[redacted]")
            error_type = BadRequestError if response.status_code == 400 else APIStatusError
            raise error_type(message, response=response, body=body)
        return response.json()

    async def complete(self, *, model, messages, tools=(), max_tokens=None, temperature=None):
        data = await self.request(model, self.payload(model, messages, tools, max_tokens, temperature))
        if self.anthropic:
            parts = data.get("content", [])
            usage = data.get("usage", {})
            prompt = sum(usage.get(field, 0) for field in
                         ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            output = usage.get("output_tokens", 0)
            total = prompt + output
            truncated = data.get("stop_reason") == "max_tokens"
        else:
            candidate = next(iter(data.get("candidates", [])), {})
            parts = candidate.get("content", {}).get("parts", [])
            usage = data.get("usageMetadata", {})
            prompt = usage.get("promptTokenCount", 0)
            output = usage.get("candidatesTokenCount", 0)
            total = usage.get("totalTokenCount", prompt + output)
            truncated = candidate.get("finishReason") == "MAX_TOKENS"
        calls = []
        for index, part in enumerate(parts):
            if part.get("type") == "tool_use":
                call, args, call_id = part, part["input"], part["id"]
            elif "functionCall" in part:
                call = part["functionCall"]
                args, call_id = call.get("args", {}), call.get("id", f"call_{index}")
            else:
                continue
            calls.append({"id": call_id, "type": "function",
                          "function": {"name": call["name"], "arguments": json.dumps(args)}})
        message = {
            "role": "assistant",
            "content": "".join(part.get("text", "") for part in parts if not part.get("thought") and part.get("type", "text") == "text"),
            "tool_calls": calls or None,
        }
        if calls:
            message["reasoning_details"] = parts
        return ChatCompletion.model_validate({
            "id": data.get("id") or data.get("responseId") or "",
            "object": "chat.completion", "created": 0, "model": model,
            "choices": [{"index": 0, "message": message,
                         "finish_reason": "tool_calls" if calls else "length" if truncated else "stop"}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": output, "total_tokens": total},
        })
