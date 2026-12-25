"""User-facing explanations for model provider HTTP errors."""

import asyncio
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import math
import random
import re
import ssl

import httpx
from openai import APIConnectionError, APIStatusError


MESSAGES = {
    "channel": (
        "У провайдера сейчас нет доступного канала для этой модели в вашей тарифной группе. Попробуйте позже или выберите другую модель.",
        "The provider has no available channel for this model on your plan. Try again later or choose another model.",
    ),
    "auth": (
        "Провайдер не принял авторизацию. Проверьте API-ключ и адрес API.",
        "The provider rejected authentication. Check the API key and API URL.",
    ),
    "key": (
        "Неверный API-ключ. Проверьте правильность ключа в настройках модели.",
        "The API key is invalid. Check the key in the model settings.",
    ),
    "quota": (
        "На балансе вашего API-ключа закончились средства или исчерпан лимит.",
        "Your API key has run out of funds or reached its usage quota.",
    ),
    "model": (
        "Модель не найдена у провайдера или выбран неподходящий формат API (OpenAI / Anthropic / Gemini).",
        "The provider could not find the model, or the selected API format is incompatible (OpenAI / Anthropic / Gemini).",
    ),
    "rate": (
        "Провайдер временно ограничил частоту запросов. Подождите немного и повторите отправку.",
        "The provider has temporarily limited how often you can send requests. Wait a moment and try again.",
    ),
    "request": (
        "Провайдер отклонил запрос — проверьте название модели, Base URL и формат подключения.",
        "The provider rejected the request. Check the model name, Base URL, and connection type.",
    ),
    "server": (
        "У провайдера произошёл сбой. Попробуйте отправить запрос позже.",
        "The provider encountered an internal error. Try sending the request again later.",
    ),
    "other": (
        "Не удалось выполнить запрос к провайдеру. Проверьте настройки подключения или попробуйте позже.",
        "The request to the provider failed. Check the connection settings or try again later.",
    ),
}

SIGNALS = {
    "channel": r"\bno (?:available channel|channel (?:is )?available)\b",
    "key": r"\b(?:invalid_api_key|api_key_invalid)\b|invalid (?:api )?key|api key (?:not valid|is invalid)",
    "quota": r"insufficient[ _-](?:quota|funds|balance|credits)|(?:zero|no) balance",
    "model": r"model[ _-]not[ _-]found|model.{0,80}(?:not found|does not exist)",
    "rate": r"\b(?:rate_limit(?:_exceeded)?|too many requests)\b",
}

STATUS = {
    400: "request", 401: "auth", 402: "request", 403: "request", 404: "request", 422: "request",
    429: "rate", 500: "server", 502: "server", 503: "server",
}


RETRY_DELAYS = (3, 6, 12, 20)
# A rejection or failure before connecting cannot have executed this request.
# A broken upload, lost response, deadline, or upstream 5xx may follow execution.
PRE_DISPATCH_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
OUTCOME_UNKNOWN = (
    "Результат запроса к модели не подтверждён. Loomis не отправил его повторно автоматически."
)


class ProviderOutcomeUnknown(RuntimeError):
    def __init__(self, *, response=None):
        message = OUTCOME_UNKNOWN
        if response is not None and 500 <= response.status_code < 600:
            # Only expose a fixed category. Relay errors can echo billing IDs and secrets.
            detail = ""
            if response.is_closed:
                try:
                    detail = response.text[:4096]
                except httpx.ResponseNotRead:
                    pass
            category = "channel" if re.search(SIGNALS["channel"], detail, re.I) else "server"
            message += f"\n{MESSAGES[category][0]} (HTTP {response.status_code})"
        super().__init__(message)


def _delay_seconds(value, response, *, milliseconds=False):
    try:
        seconds = float(value) / (1000 if milliseconds else 1)
    except ValueError:
        if milliseconds:
            return None
        try:
            until = parsedate_to_datetime(value)
            now = datetime.now(timezone.utc)
            if response.headers.get("Date"):
                now = parsedate_to_datetime(response.headers["Date"])
            seconds = (until - now).total_seconds()
        except (TypeError, ValueError, OverflowError, IndexError):
            return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _retry_delay(response, *, cap=True):
    if response is None:
        return None
    # Do not let a shorter proxy hint override a longer upstream backoff.
    delays = [
        _delay_seconds(value, response, milliseconds=name.endswith("-ms"))
        for name in ("retry-after", "retry-after-ms")
        for value in response.headers.get_list(name)
    ]
    delay = max((value for value in delays if value is not None), default=None)
    return min(delay, 20) if cap and delay is not None else delay


# A generic 503, even one mentioning a channel, may follow a completed generation.
# Recognize only the relay's complete routing rejection, never a substring of
# an upstream failure, a completion, or an SDK exception's formatted text.
_NO_ROUTE = re.compile(
    r"no (?:channel (?:is )?available|available channel) for model (?P<model>[\w./:@+-]+)"
    r" in group [\w.:-]+(?: right now)?\.?"
    r"(?: try again later or use a key in another group\.?)?"
    r"(?: \(request id: [\w.-]+\))?", re.I,
)
CHANNEL_UNAVAILABLE = f"{MESSAGES['channel'][0]} (HTTP 503)"


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate relay error field")
    return fields


def channel_unavailable(error, model=None):
    response = error.response
    if response.status_code != 503 or not response.is_closed:
        return False
    try:
        if len(response.content) > 4096:
            return False
        text = response.content.decode("utf-8").strip()
    except (httpx.ResponseNotRead, UnicodeError):
        return False
    body = getattr(error, "body", None)
    if text.startswith("{"):
        try:
            payload = json.loads(text, object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError):
            return False
        detail = payload.get("error") if set(payload) == {"error"} else payload
        if not isinstance(detail, dict) or detail.keys() - {"message", "code", "type", "param"}:
            return False
        if not all(value is None or isinstance(value, str) for value in detail.values()):
            return False
        if body is not None and body != payload and body != detail:
            return False
        if (detail.get("param") not in (None, "")
                or detail.get("type") not in (None, "", "new_api_error", "one_api_error", "server_error", "openai_error")
                or detail.get("code") not in (None, "", "model_not_found", "no_available_channel", "channel_not_found")):
            return False
        text = detail.get("message")
    elif body is not None and body != text:
        return False
    match = _NO_ROUTE.fullmatch(text.strip()) if isinstance(text, str) else None
    return bool(match and (model is None or match["model"] == model))


def ambiguous_rejection(body):
    """Do not treat a relay wrapper as proof of a free rejection."""
    from .base import TokenUsage
    pending = [body]
    while pending:
        source = pending.pop()
        if isinstance(source, str):
            if (any(m[1] != "429" for m in HTTP_STATUS.finditer(source))
                    or re.search(r"(?i)\b(?:gateway timeout|upstream timed? out|upstream timeout)\b", source)):
                return True
        elif isinstance(source, list):
            pending.extend(source)
        elif isinstance(source, dict):
            for key, value in source.items():
                if key in ("status", "status_code", "upstream_status", "code"):
                    if re.fullmatch(r"[45]\d\d", str(value).strip()) and str(value).strip() != "429":
                        return True
                if key in ("usage", "usageMetadata") and value is not None:
                    if not isinstance(value, dict) or TokenUsage.parse(value) != TokenUsage():
                        return True
                if key in ("choices", "candidates", "output", "tool_calls") and value:
                    return True
                pending.append(value)
    return False


async def wait_after_503(response, attempt):
    """Wait only for requests the caller already knows are safe to repeat."""
    delay = _retry_delay(response, cap=False)
    if (attempt >= 2 or any(value.strip().lower() == "false"
                            for value in response.headers.get_list("x-should-retry", split_commas=True))
            or (delay is not None and delay > 20)):
        return False
    await asyncio.sleep(max(delay or 0, 2 ** (attempt + 1) + random.uniform(0.1, 0.8)))
    return True


async def retry_api_request(request, *args, expected_model=None, **kwargs):
    for attempt in range(4):
        response = None
        try:
            return await request(*args, **kwargs)
        except (httpx.HTTPStatusError, APIStatusError) as exc:
            response = exc.response
            if channel_unavailable(exc, kwargs.get("model", expected_model)):
                # Bound retries within this one model call. Never repeat the
                # tool loop or silently change the model chosen by the user.
                if not await wait_after_503(response, attempt):
                    raise
                continue
            if response.status_code == 429:
                # Some relays return 429 with evidence of a billed or timed-out upstream call.
                # Do not retry when the body contradicts a zero-cost rejection.
                try:
                    body = response.json()
                except httpx.ResponseNotRead:
                    raise ProviderOutcomeUnknown() from exc
                except ValueError:
                    body = response.text
                if ambiguous_rejection(body) or ambiguous_rejection(getattr(exc, "body", None)):
                    raise ProviderOutcomeUnknown() from exc
            if response.status_code == 408 or 500 <= response.status_code < 600:
                raise ProviderOutcomeUnknown(response=response) from exc
            if attempt == 3 or response.status_code != 429:
                raise
        except (TimeoutError, httpx.TransportError, APIConnectionError) as exc:
            cause = exc.__cause__ if isinstance(exc, APIConnectionError) else exc
            if not isinstance(cause, PRE_DISPATCH_ERRORS):
                raise ProviderOutcomeUnknown() from exc
            if attempt == 3:
                raise
        delay = _retry_delay(response)
        if delay is None:
            delay = 2 ** (attempt + 1) + random.uniform(0.1, 0.8)
        await asyncio.sleep(delay)

HTTP_STATUS = re.compile(
    r'(?:\b(?:http(?:/\d(?:\.\d)?)?|(?:upstream_)?status(?:[_ ]?code)?|error code)["\']?\s*[:=]?\s*["\']?|^[ \t]*)([45]\d{2})\b',
    re.I | re.M,
)
TRANSIENT_SIGNAL = re.compile(
    r"no (?:channel (?:is )?available|available channel)|overload|try again|temporar(?:y|ily)|rate.limit|too many requests|"
    r"\b(?:408|429)\b|timeout|timed? out|deadline expir|ист[её]к дедлайн|таймаут|"
    r"connection(?:error| (?:reset|refused|closed|aborted|lost|failed|broken))|"
    r"could not (?:resolve|connect)|name resolution|network (?:error|is unreachable|unreachable)|"
    r"getaddrinfo|broken pipe|socket hang up|remote end closed|server disconnected|"
    r"econn(?:reset|refused|aborted)|etimedout|enotfound|eai_again|\b(?:ssl|tls)(?:error|[_ :])|"
    r"round.limit|step.limit|token.limit|maximum (?:number of )?(?:rounds|steps)|max[_ -](?:rounds|steps)|(?:rounds|steps) (?:exceeded|exhausted)|"
    r"в пределах лимита|лимит (?:команд|шагов|раундов|токенов)|исчерпаны четыре автопродолжения|"
    r"нет доступного канала|ограничил частоту|воркер (?:или агент недоступен|отключился)|"
    r"соединение с воркером потеряно|не смог связаться с удалённым репозиторием|нет доступного агента для составления плана",
    re.I,
)


def _status(error, status_code):
    code = status_code or getattr(error, "status_code", None)
    match = HTTP_STATUS.search(str(error or ""))
    return int(code) if code is not None else int(match[1]) if match else None


def is_fatal_provider_error(error, status_code=None):
    code = _status(error, status_code)
    if code in {408, 429} or code is not None and 500 <= code <= 599:
        return False
    message = str(error or "")
    signals = (
        ({401, 403}, r"invalid[ _-](?:api[ _-])?key|api[ _-]key[ _-]invalid|api[ _-]key.{0,20}(?:invalid|not valid|incorrect)|неверн.*api.ключ"),
        ({404}, r"model[ _-]not[ _-]found|model.{0,80}(?:not found|does not exist)|модель не найдена"),
        ({402}, r"insufficient[ _-](?:quota|funds|balance|credits)|(?:zero|no) balance|закончились средства"),
    )
    return any((code is None or code in codes) and re.search(pattern, message, re.I)
               for codes, pattern in signals)


def is_transient_error(error, status_code=None):
    code = _status(error, status_code)
    if code in {400, 401, 403, 404}:
        return False
    if code in {408, 429} or code is not None and 500 <= code <= 599:
        return True
    if is_fatal_provider_error(error, code):
        return False
    if getattr(error, "transient", False):
        return True
    return isinstance(error, (TimeoutError, ConnectionError, ssl.SSLError, httpx.TransportError,
                              APIConnectionError)) or bool(TRANSIENT_SIGNAL.search(str(error or "")))


def format_provider_error(status: int, detail: str = "", language: str = "ru") -> str:
    kind = next(
        (kind for kind, pattern in SIGNALS.items() if re.search(pattern, detail, re.IGNORECASE)),
        STATUS.get(status, "server" if 500 <= status < 600 else "other"),
    )
    return f"{MESSAGES[kind][language == 'en']} (HTTP {status})"


class ProviderHTTPError(RuntimeError):
    def __init__(self, error):
        response = error.response
        detail = getattr(error, "body", None)
        if detail is None and response.is_closed:
            try:
                detail = response.text
            except (ValueError, RuntimeError):
                detail = ""
        self.status_code = response.status_code
        self.transient = is_transient_error(str(detail or ""), self.status_code)
        super().__init__(format_provider_error(self.status_code, str(detail or "")))


def is_provider_error_message(text: str) -> bool:
    return any(re.fullmatch(re.escape(ru) + r" \(HTTP \d{3}\)", text) for ru, _ in MESSAGES.values())


def translate_provider_errors(text: str, language: str) -> str:
    if language == "en":
        for ru, en in MESSAGES.values():
            text = re.sub(re.escape(ru) + r"(?= \(HTTP \d{3}\))", lambda _: en, text)
    return text
