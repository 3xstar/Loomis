"""Authenticate Desktop users against the same database as the Telegram bot."""

import asyncio
import json
import logging
import secrets

import httpx
import jwt
from fastapi import HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.attributes import flag_modified
from starlette.background import BackgroundTask

from backend.api import auth
from backend.api.messages import message_detail, request_language
from backend.core.auth_tokens import ACCESS_LIFETIME, REFRESH_LIFETIME, REVOKED_FAMILY_HEADER
from backend.core.github import encrypt_github_token, github_profile, github_token
from backend.database.db import async_session_factory
from backend.database.models import (
    ArchivedAccountIdentity, AuthChallenge, DesktopAuthSession, Project, RefreshSession, User, UserModelPreset, utc_now,
)
from backend.services.relay import RelayUnavailable, relay_http_request

logger = logging.getLogger(__name__)
profile_sync_lock = asyncio.Lock()


async def central_request(method, path, *, token=None, body=None, language="") -> httpx.Response:
    headers = {"Accept-Language": language}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body:
        headers["Content-Type"] = "application/json"
    try:
        return await relay_http_request(method, path.lstrip("/"), timeout=25, content=body, headers=headers)
    except RelayUnavailable as exc:
        raise HTTPException(503, str(exc)) from None


async def preferred_local_account(session, matches):
    if len(matches) < 2:
        return next(iter(matches), None)
    project_count = select(func.count()).where(Project.owner_id == User.id).correlate(User).scalar_subquery()
    model_count = select(func.count()).where(UserModelPreset.owner_id == User.id).correlate(User).scalar_subquery()
    return await session.scalar(select(User).where(User.id.in_([match.id for match in matches])).order_by(
        (User.email_verified.is_(True) & User.email.is_not(None) & User.password_hash.is_not(None)).desc(),
        (project_count + model_count).desc(),
        User.created_at.desc().nulls_last(), User.id.desc(),
    ).limit(1))


def archive_duplicate_links(session, duplicate, profile, *, verified_legacy=False):
    fields = {}
    for identity, related in (
        ("github_account_id", ("github_username", "github_avatar_url", "github_token")),
        ("telegram_id", ("telegram_username", "telegram_avatar_url")),
        ("email", ("email_otp_hash", "email_otp_expires_at")),
        ("login_name", ()),
    ):
        incoming, current = profile[identity], getattr(duplicate, identity)
        if identity == "email" and current:
            current = current.lower()
            incoming = incoming.lower() if incoming else None
        if incoming is None or (current != incoming and not (identity == "github_account_id" and verified_legacy)):
            continue
        for field in (identity, *related):
            value = getattr(duplicate, field)
            fields[field] = value.isoformat() if field == "email_otp_expires_at" and value else value
            setattr(duplicate, field, None)
        if identity == "email":
            fields["email_verified"] = duplicate.email_verified
            if duplicate.email_verified:
                # Removing a verified email must not turn an OTP login into password-only login.
                fields["password_hash"] = duplicate.password_hash
                duplicate.password_hash = None
            duplicate.email_verified = False
    if fields:
        session.add(ArchivedAccountIdentity(user_id=duplicate.id, reason="duplicate_profile", fields=fields))


async def local_profile(session, snapshot, user=None, token=None):
    profile = {field: snapshot[field] for field in (
        "username", "login_name", "email", "email_verified", "github_account_id",
        "github_username", "github_avatar_url", "telegram_id", "telegram_username",
        "telegram_avatar_url", "language", "tg_logs_enabled",
    )}
    if user is None:
        user = await session.scalar(select(User).where(
            User.central_account_id == snapshot["id"],
        ).with_for_update())
    if user is not None and user.central_account_id not in (None, snapshot["id"]):
        raise HTTPException(409, "Локальный аккаунт связан с другим аккаунтом Loomis.")

    identities = [getattr(User, field) == profile[field] for field in ("github_account_id", "telegram_id")
                  if profile[field] is not None]
    if profile["email"] and profile["email_verified"]:
        identities.append(User.email_verified.is_(True) & (func.lower(User.email) == profile["email"].lower()))
    matches = (await session.scalars(select(User).where(or_(*identities)).with_for_update())).all() if identities else []
    if any(match.central_account_id not in (None, snapshot["id"]) for match in matches):
        raise HTTPException(409, "Локальный аккаунт связан с другим аккаунтом Loomis.")
    verified_legacy = set()
    if user is None and not matches and profile["github_account_id"] and profile["github_username"]:
        legacy = (await session.scalars(select(User).where(
            User.central_account_id.is_(None), User.github_account_id.is_(None),
            func.lower(User.github_username) == profile["github_username"].lower(),
            User.github_token.is_not(None),
        ))).all()
        for candidate in legacy:
            try:
                account_id, _, _ = await github_profile(github_token(candidate.github_token))
            except (HTTPException, ValueError):
                continue
            if account_id == profile["github_account_id"]:
                matches.append(candidate)
                verified_legacy.add(candidate.id)
    if user is None:
        user = await preferred_local_account(session, matches)
    matched_profile = profile
    if user is None:
        user = User()
        session.add(user)
    elif user.central_account_id is None:
        # Retain separately linked legacy credentials for a later verified relink.
        archived = {field: getattr(user, field) for field in (*profile, "github_token")
                    if field not in {"language", "tg_logs_enabled"}}
        session.add(ArchivedAccountIdentity(user_id=user.id, reason="central_profile", fields=archived))
        if token and await import_legacy_credentials(user, snapshot, token):
            response = await central_request("GET", "/desktop/profile", token=token)
            if response.is_success:
                snapshot = response.json()
                profile = {field: snapshot[field] for field in profile}
    duplicates = [match for match in matches if match.id != user.id]
    for duplicate in duplicates:
        archive_duplicate_links(session, duplicate, matched_profile, verified_legacy=duplicate.id in verified_legacy)
    if duplicates:
        await session.flush()

    user.central_account_id = snapshot["id"]
    user.central_has_password = snapshot["has_password"]
    raw_token = snapshot["github_token"]
    if raw_token:
        # Encryption is local to each installation. Reuse the ciphertext when possible.
        try:
            previous = github_token(user.github_token) if user.github_token else None
        except ValueError:
            previous = None
        if previous != raw_token:
            user.github_token = encrypt_github_token(raw_token)
    elif not snapshot["github_account_id"] or user.github_account_id != snapshot["github_account_id"]:
        user.github_token = None
    if user.id is not None:
        # A profile fetched before a local write may arrive after it has committed.
        language = profile.pop("language")
        await session.execute(update(User).where(
            User.id == user.id,
            or_(User.language_sync_pending.is_(False) & (User.language != language),
                User.language_sync_pending.is_(True) & (User.language == language)),
        ).values(language=language, language_sync_pending=False)
          .execution_options(synchronize_session=False))
        await session.refresh(user, attribute_names=["language", "language_sync_pending"])
    for field, value in profile.items():
        if getattr(user, field) != value:
            setattr(user, field, value)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "Данные аккаунта заняты другим локальным профилем Loomis.") from None
    return user


async def load_profile(session, token, user=None):
    async with profile_sync_lock:
        response = await central_request("GET", "/desktop/profile", token=token)
        if not response.is_success:
            raise HTTPException(response.status_code, response.json().get("detail"))
        snapshot = response.json()
        if snapshot["language"] not in ("ru", "en"):
            raise ValueError("Invalid language in relay profile")
        return await local_profile(session, snapshot, user, token)


async def push_language(user_id, token, tg_logs_enabled=None):
    async with profile_sync_lock:
        async with async_session_factory() as session:
            user = await session.get(User, user_id)
            if user is None or not user.language_sync_pending:
                return
            language = user.language
        preferences = auth.UserPreferences(language=language, tg_logs_enabled=tg_logs_enabled)
        try:
            response = await central_request("PATCH", "/api/auth/me", token=token,
                                             body=preferences.model_dump_json(exclude_none=True).encode(),
                                             language=language)
            if response.status_code != 200 or response.json().get("language") != language:
                logger.warning("Relay did not confirm the Desktop language update.")
        except (HTTPException, ValueError, AttributeError):
            logger.warning("Could not sync the Desktop language with the relay.")
        # Leave the pending flag until a profile pull confirms the saved language.


async def import_legacy_credentials(user, snapshot, token):
    imports = []
    if not snapshot["has_password"] and user.login_name and user.password_hash:
        imports.append(("password", {"username": user.login_name, "password_hash": user.password_hash}))
    if not snapshot["github_token"] and not snapshot["github_account_id"] and user.github_token:
        try:
            imports.append(("github", {"token": github_token(user.github_token)}))
        except ValueError:
            pass
    changed = False
    for provider, body in imports:
        try:
            response = await central_request("POST", f"/desktop/{provider}", token=token,
                                             body=json.dumps(body).encode())
            changed |= response.is_success
        except HTTPException:
            continue
    return changed


async def desktop_session(session, user, token, key):
    now = utc_now()
    await session.execute(delete(DesktopAuthSession).where(
        DesktopAuthSession.expires_at <= now - REFRESH_LIFETIME,
    ).execution_options(synchronize_session=False))
    row = await session.get(DesktopAuthSession, key)
    if row is None:
        row = DesktopAuthSession(key=key, user_id=user.id)
        session.add(row)
    row.token = token
    row.expires_at = now + ACCESS_LIFETIME
    return auth._access_token(user.id, key)


async def legacy_login(request, session, *, online):
    try:
        credentials = auth.Credentials.model_validate_json(await request.body())
        user = await auth.authenticate(session, credentials)
    except (ValidationError, HTTPException):
        return None
    if user.central_account_id is not None:
        return None
    if online and user.email_verified and user.email and user.login_name:
        # The relay accepts a legacy password only after its own Email challenge.
        # The local credential check alone cannot establish a central identity.
        signup = auth.EmailRegistration(username=user.login_name, password=credentials.password,
                                        password_confirm=credentials.password, email=user.email, language=user.language)
        response = await central_request("POST", "/api/auth/register", body=signup.model_dump_json().encode())
        if response.is_success:
            data = response.json()
            data.update(otp_required=True, legacy_registration=True)
            return JSONResponse(data)
        if response.status_code != 409:
            return relay_json(response, request_language(request))
    if user.email_verified and user.email:
        key = await auth.begin_password_login(session, user)
        return JSONResponse({"otp_required": True, **auth.email_challenge_response(key)})
    return JSONResponse(await auth._login_result(session, user.id))


def relay_json(response, language):
    headers = {name: response.headers[name] for name in ("x-loomis-field", "retry-after", "www-authenticate")
               if name in response.headers}
    data = response.json()
    if isinstance(data, dict) and "detail" in data:
        data["detail"] = message_detail(data["detail"], language)
    return JSONResponse(data, status_code=response.status_code, headers=headers)


async def desktop_auth_request(request: Request):
    path = request.url.path.removeprefix("/api/auth")
    bearer = await auth.bearer(request)
    local_token = bearer.credentials if bearer else None
    claims = auth.access_claims(local_token, verify_exp=False) if local_token else {}
    session_key = claims.get("desktop") or (local_token.partition("~")[2] if local_token else "")
    session_endpoint = path in {"/refresh", "/logout"}
    language = request.headers.get("accept-language", "")
    method = request.method
    async with async_session_factory() as session:
        user = await auth.user_for_token(session, local_token)
        central = None
        if user is not None and session_key:
            central = await session.scalar(select(DesktopAuthSession.token).where(
                DesktopAuthSession.key == session_key, DesktopAuthSession.user_id == user.id,
                DesktopAuthSession.expires_at > utc_now(),
            ))
        body = await request.body()
        if session_endpoint:
            try:
                raw = auth.RefreshRequest.model_validate_json(body).refresh_token.get_secret_value() if body else None
            except ValidationError:
                return None
            if raw and await session.get(RefreshSession, auth.refresh_hash(raw)):
                return None
            if path == "/logout" and user is not None and not session_key and not raw:
                return None
        if user is not None and not central:
            if path == "/me":
                return None
            if path in {"/credentials", "/github", "/github/device/start", "/generate-link-code",
                        "/email/start", "/email/unlink/start", "/github/unlink/start",
                        "/recovery/account/start", "/telegram/unlink"}:
                raise HTTPException(409, "Войдите заново через GitHub, Telegram или подтверждённый Email, чтобы связать этот профиль с сервером.")
        if path == "/me" and method == "GET":
            if not central:
                return None
            try:
                user = await load_profile(session, central, user)
            except HTTPException as error:
                if error.status_code < 500:
                    raise
            except (ValueError, KeyError, TypeError, AttributeError):
                logger.warning("Relay returned an invalid Desktop profile.")
            await session.commit()
            background = BackgroundTask(push_language, user.id, central) if user.language_sync_pending else None
            return JSONResponse(auth.UserView.model_validate(user).model_dump(mode="json"), background=background)

        if not central and path in {"/login/verify", "/email/resend"}:
            try:
                key = auth.AuthSecret.model_validate_json(body).key
            except ValidationError:
                key = None
            if key and await session.scalar(select(AuthChallenge.key_hash).where(
                AuthChallenge.key_hash == auth.challenge_key(key), AuthChallenge.purpose == "password_login",
                AuthChallenge.expires_at > utc_now(),
            )):
                return None
        local_preferences = None
        if path == "/me" and method == "PATCH" and central:
            try:
                local_preferences = auth.UserPreferences.model_validate_json(body)
            except ValidationError:
                return None
            if local_preferences.language is not None:
                user.language = local_preferences.language
                user.language_sync_pending = True
                # A concurrent pull can clear the flag even when the loaded value is already true.
                flag_modified(user, "language")
                flag_modified(user, "language_sync_pending")
                await auth.update_preferences(local_preferences, session, user)
                return JSONResponse(
                    auth.UserView.model_validate(user).model_dump(mode="json"),
                    background=BackgroundTask(push_language, user.id, central, local_preferences.tg_logs_enabled),
                )
            body = local_preferences.model_dump_json(exclude={"default_projects_dir"}, exclude_none=True).encode()

        query = f"?{request.url.query}" if request.url.query else ""
        try:
            response = await central_request(method, f"/api/auth{path}{query}", token=central, body=body,
                                             language=language)
        except HTTPException:
            if path == "/login":
                fallback = await legacy_login(request, session, online=False)
                if fallback is not None:
                    return fallback
            raise
        if not response.is_success:
            if path == "/refresh" and response.status_code == 401:
                family = response.headers.get(REVOKED_FAMILY_HEADER)
                if family:
                    await session.execute(delete(DesktopAuthSession).where(DesktopAuthSession.key == family))
                    await session.commit()
            if path == "/login" and response.status_code == 401:
                try:
                    fallback = await legacy_login(request, session, online=True)
                except ValidationError:
                    fallback = None
                if fallback is not None:
                    return fallback
            return relay_json(response, request_language(request))

        if path == "/logout":
            if claims.get("desktop") or (user and session_key):
                user_id = int(claims["sub"]) if claims else user.id
                await session.execute(delete(DesktopAuthSession).where(DesktopAuthSession.user_id == user_id))
                await session.commit()
            return Response(status_code=204)

        data = response.json()
        if token := data.get("access_token"):
            # The relay response is trusted over the authenticated HTTPS connection.
            if data.get("refresh_token"):
                key = jwt.decode(token, options={"verify_signature": False})["sid"]
            else:
                key = secrets.token_urlsafe(32)
            existing = await session.get(DesktopAuthSession, key)
            if path == "/refresh" and existing is not None:
                user = await session.get_one(User, existing.user_id)
            else:
                user = await load_profile(session, token, user if central else None)
            if path in {"/credentials", "/recovery/account/finish", "/recovery/finish"}:
                await session.execute(delete(DesktopAuthSession).where(DesktopAuthSession.user_id == user.id))
            data["access_token"] = await desktop_session(session, user, token, key)
            if "id" in data:
                data.update(auth.UserView.model_validate(user).model_dump(mode="json"))
        elif central and user is not None and (
            "id" in data or "user" in data or (path == "/telegram/link/poll" and data.get("status") == "authorized")
        ):
            user = await load_profile(session, central, user)
            if local_preferences:
                await auth.update_preferences(auth.UserPreferences(
                    default_projects_dir=local_preferences.default_projects_dir,
                ), session, user)
            view = auth.UserView.model_validate(user).model_dump(mode="json")
            if "id" in data:
                data = view
            elif "user" in data:
                data["user"] = view
        await session.commit()
        return JSONResponse(data, status_code=response.status_code)
