"""Owner-scoped game designs using the configured online API model, not local inference."""
import asyncio
import json
import logging
import os
import re
import socket
import ssl
from hashlib import sha256
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Response
from openai import APIConnectionError, APIStatusError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from backend.api.auth import CurrentUser, Session
from backend.database.db import async_session_factory
from backend.database.models import GameDesignReceipt, UserModelPreset
from worker.adapters import CLI_PROVIDERS, ApiAgent
from worker.adapters.api_adapter import api_base_url
from worker.adapters.provider_errors import PRE_DISPATCH_ERRORS, ProviderOutcomeUnknown
from worker.gamedev.generate import _SYSTEM, _design, _editable, _request_text
from worker.gamedev.ollama_local import LocalModelError
from worker.gamedev.spec import ASSET_PATHS, GameSpecError, _name, parse_spec

router = APIRouter(prefix="/api/desktop/game-designs", include_in_schema=False)
logger = logging.getLogger(__name__)
active = {}
_probes_in_flight: set[int] = set()


class DesignRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    preset_id: int = Field(gt=0)
    game_id: str = Field(max_length=48)
    engine: Literal["godot4", "roblox-studio"] = "godot4"
    request: str = Field(min_length=1, max_length=4000)
    material_roles: list[str] = Field(default_factory=list, max_length=2)
    prior_design: dict | None = None


def require_account(user):
    if os.environ.get("LOOMIS_DESKTOP_EMBEDDED") != "1":
        raise HTTPException(404)
    if not user.central_account_id or user.central_account_id <= 0:
        raise HTTPException(403, "Войдите в подтверждённый аккаунт Loomis.")


def eligible(preset):
    if not preset or preset.adapter_type.lower() in CLI_PROVIDERS or preset.agent_role_type == "image_gen":
        return False
    config = preset.config_json or {}
    if not isinstance(config.get("model"), str) or not config["model"].strip():
        return False
    try:
        endpoint = urlsplit(api_base_url(config, preset.adapter_type.lower()))
    except (AttributeError, ValueError):
        return False
    return endpoint.scheme == "https" and bool(endpoint.hostname) and endpoint.username is None and not (
        endpoint.query or endpoint.fragment
    )


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def as_spec(game_id, design, roles=()):
    full = {"version": 1, "game_id": game_id, **_design(canonical(design))}
    if roles:
        full["assets"] = {role: ASSET_PATHS[role][0] for role in roles}
    return parse_spec(canonical(full).encode("utf-8"))


def view(row):
    state = row.state
    if state == "running" and (row.owner_id, row.request_id) not in active:
        state = "outcome_unknown"
    return {"request_id": row.request_id, "state": state, "design": row.design,
            "engine": row.brief.get("engine", "godot4"),
            "known_tokens": row.known_tokens, "usage_unknown": row.usage_unknown or state == "outcome_unknown"}


async def model_result(preset, brief):
    config = dict(preset.config_json)
    key = config.get("api_key") or config.get("apiKey")
    if isinstance(key, str):
        config["api_key"] = re.sub(r"^(?:Bearer\s+)+", "", key, flags=re.I).strip()
    agent = ApiAgent.from_config(config["model"], config, provider=preset.adapter_type, max_tokens=2600)
    prompt = {k: v for k, v in brief.items() if k not in {"game_id", "engine"}}
    instruction = (_SYSTEM.replace("fixed Godot renderer", "fixed Roblox Studio renderer")
                   if brief.get("engine") == "roblox-studio" else _SYSTEM)
    return await agent.complete_chat([
        {"role": "system", "content": instruction},
        {"role": "user", "content": canonical(prompt)},
    ], timeout=100)


async def finish_design(owner_id, request_id, preset, brief):
    state, design, tokens, unknown = "outcome_unknown", None, 0, False
    try:
        result = await model_result(preset, brief)
        tokens = result.tokens
        usage = result.usage
        unknown = usage is None or usage.usage_unknown
        if result.status == "success":
            try:
                design = as_spec(brief["game_id"], _design(result.message), brief["material_roles"]).json_value()
            except (GameSpecError, LocalModelError, ValueError, UnicodeError):
                state = "invalid_design"
            else:
                state = "ready"
        else:
            state = "invalid_design"
    except (ProviderOutcomeUnknown, TimeoutError, asyncio.CancelledError):
        unknown = True
    except (httpx.HTTPStatusError, APIStatusError) as exc:
        # The shared adapter already excludes ambiguous 5xx or 408.
        state = "rejected" if exc.response.status_code < 500 and exc.response.status_code != 408 else "outcome_unknown"
        unknown = state == "outcome_unknown"
    except (httpx.TransportError, APIConnectionError) as exc:
        underlying = exc.__cause__ if isinstance(exc, APIConnectionError) else exc
        state = "not_sent" if isinstance(underlying, PRE_DISPATCH_ERRORS) else "outcome_unknown"
        unknown = state == "outcome_unknown"
    except Exception as exc:
        logger.warning("Game design stopped: %s", type(exc).__name__)
        unknown = True
    finally:
        try:
            async with async_session_factory() as session:
                row = await session.get(GameDesignReceipt, (owner_id, request_id))
                if row is not None and row.state == "running":
                    row.state, row.design, row.known_tokens, row.usage_unknown = state, design, tokens, unknown
                    if tokens:
                        await session.execute(update(UserModelPreset).where(
                            UserModelPreset.owner_id == owner_id, UserModelPreset.id == row.preset_id,
                        ).values(total_tokens_used=UserModelPreset.total_tokens_used + tokens))
                    await session.commit()
        finally:
            active.pop((owner_id, request_id), None)


def finished(task):
    if not task.cancelled() and (error := task.exception()):
        logger.error("Could not save game design outcome: %s", type(error).__name__)


@router.get("/models")
async def models(user: CurrentUser, session: Session, response: Response):
    require_account(user)
    response.headers["Cache-Control"] = "no-store"
    owned = await session.scalars(select(UserModelPreset).where(UserModelPreset.owner_id == user.id).order_by(UserModelPreset.id))
    return [{"id": preset.id, "name": preset.name} for preset in owned if eligible(preset)]


def _caused_by(error, kind):
    pending, visited = [error], set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in visited:
            continue
        if isinstance(current, kind):
            return True
        visited.add(id(current))
        pending.extend((current.__cause__, current.__context__))
    return False


async def provider_connection(preset):
    endpoint = urlsplit(api_base_url(preset.config_json, preset.adapter_type.lower()))
    # Check only the HTTPS origin. No model route, configured path, keys, brief,
    # redirect, response body, or retry. A response is not proof of API access.
    origin = f"https://{endpoint.netloc}/"
    try:
        async with asyncio.timeout(3.5), httpx.AsyncClient(
            timeout=3.0, follow_redirects=False,
        ) as client, client.stream("HEAD", origin) as result:
            status = result.status_code
    except (TimeoutError, httpx.TimeoutException):
        return {"state": "timeout"}
    except httpx.ProxyError:
        return {"state": "proxy"}
    except (httpx.TransportError, httpx.InvalidURL) as error:
        state = ("dns" if _caused_by(error, socket.gaierror) else
                 "tls" if _caused_by(error, ssl.SSLError) else "unreachable")
        return {"state": state}
    if status == 407:
        state = "proxy"
    elif status == 451:
        state = "restricted"
    elif status == 429:
        state = "limited"
    elif status >= 500:
        state = "service_error"
    elif 300 <= status < 400:
        state = "redirect"
    else:
        state = "responded"
    return {"state": state, "http_status": status}


@router.get("/models/{preset_id}/connection")
async def model_connection(preset_id: int, user: CurrentUser, session: Session, response: Response):
    require_account(user)
    response.headers["Cache-Control"] = "no-store"
    preset = await session.scalar(select(UserModelPreset).where(
        UserModelPreset.owner_id == user.id, UserModelPreset.id == preset_id,
    ))
    if not eligible(preset):
        raise HTTPException(404, "Подходящая модель не найдена.")
    owner = user.id
    if owner in _probes_in_flight:
        return {"state": "checking"}
    _probes_in_flight.add(owner)
    try:
        return await provider_connection(preset)
    finally:
        _probes_in_flight.discard(owner)


@router.get("/{request_id}")
async def status(request_id: UUID, user: CurrentUser, session: Session, response: Response):
    require_account(user)
    response.headers["Cache-Control"] = "no-store"
    row = await session.get(GameDesignReceipt, (user.id, str(request_id)))
    if row is None:
        raise HTTPException(404)
    return view(row)


@router.post("")
async def start(data: DesignRequest, user: CurrentUser, session: Session, response: Response):
    require_account(user)
    response.headers["Cache-Control"] = "no-store"
    owner_id, request_id = user.id, str(data.request_id)
    try:
        roles = sorted(set(data.material_roles))
        if set(roles) - ASSET_PATHS.keys():
            raise GameSpecError("Unsupported material role.")
        brief = {"request": _request_text(data.request), "game_id": _name(data.game_id, "game_id"),
                 "material_roles": roles}
        if data.engine == "roblox-studio":
            brief["engine"] = data.engine
        if data.prior_design is not None:
            brief["prior_design"] = _editable(as_spec(data.game_id, data.prior_design))
    except (GameSpecError, LocalModelError, ValueError, UnicodeError, RecursionError):
        raise HTTPException(422, "Проверьте ТЗ, материалы или исходную версию игры.") from None
    fingerprint = sha256(canonical([data.preset_id, brief]).encode("utf-8")).hexdigest()
    key = (owner_id, request_id)

    def reused(row):
        if row.fingerprint != fingerprint:
            raise HTTPException(409, "Номер сборки уже использован для другого запроса.")
        return view(row)

    row = await session.get(GameDesignReceipt, key)
    if row is not None:
        return reused(row)
    preset = await session.scalar(select(UserModelPreset).where(
        UserModelPreset.owner_id == owner_id, UserModelPreset.id == data.preset_id,
    ))
    if not eligible(preset):
        raise HTTPException(422, "Выберите свою текстовую модель с HTTPS API в «Моделях».")
    row = GameDesignReceipt(owner_id=owner_id, request_id=request_id, preset_id=data.preset_id,
                            fingerprint=fingerprint, brief=brief)
    session.add(row)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        previous = await session.get(GameDesignReceipt, key)
        if previous is None:
            raise
        return reused(previous)
    task = asyncio.create_task(finish_design(owner_id, request_id, preset, brief))
    active[key] = task
    task.add_done_callback(finished)
    return view(row)


async def shutdown():
    tasks = tuple(active.values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
