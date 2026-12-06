"""User-facing explanations for model provider HTTP errors."""

import re


MESSAGES = {
    "channel": (
        "У провайдера сейчас нет доступного канала для этой модели в вашей тарифной группе. Попробуйте позже или выберите другую модель.",
        "The provider has no available channel for this model on your plan. Try again later or choose another model.",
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
    "channel": r"no channel is available",
    "key": r"\b(?:invalid_api_key|api_key_invalid|unauthorized)\b|invalid api key|api key not valid",
    "quota": r"\b(?:insufficient_quota|balance|credit balance)\b",
    "model": r"\bmodel_not_found\b",
    "rate": r"\b(?:rate_limit(?:_exceeded)?|too many requests)\b",
}

STATUS = {
    400: "request", 401: "key", 402: "quota", 404: "model", 422: "request",
    429: "rate", 500: "server", 502: "channel", 503: "channel",
}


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
        super().__init__(format_provider_error(response.status_code, str(detail or "")))


def is_provider_error_message(text: str) -> bool:
    return any(re.fullmatch(re.escape(ru) + r" \(HTTP \d{3}\)", text) for ru, _ in MESSAGES.values())


def translate_provider_errors(text: str, language: str) -> str:
    if language == "en":
        for ru, en in MESSAGES.values():
            text = re.sub(re.escape(ru) + r"(?= \(HTTP \d{3}\))", lambda _: en, text)
    return text
