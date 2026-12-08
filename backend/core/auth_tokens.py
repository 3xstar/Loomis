"""Loomis access tokens and single-use refresh sessions."""

import hashlib
import secrets
from datetime import timedelta

import jwt
from sqlalchemy import delete, select, update
from sqlalchemy.orm import aliased

from backend.database.models import RefreshSession, User, utc_now

ACCESS_LIFETIME = timedelta(minutes=60)
REFRESH_LIFETIME = timedelta(days=30)
REVOKED_FAMILY_HEADER = "X-Loomis-Revoked-Family"


def encode_access(secret, user_id, family="", desktop_session=""):
    now = utc_now()
    return jwt.encode({
        "sub": str(user_id), "iat": now, "exp": now + ACCESS_LIFETIME,
        "sid": family, "desktop": desktop_session, "jti": secrets.token_urlsafe(12),
    }, secret, algorithm="HS256")


def refresh_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


async def issue_refresh(session, user_id, family=""):
    now = utc_now()
    # Keep expired ancestors while a descendant can still be rotated.
    active = aliased(RefreshSession)
    active_family = select(active.token_hash).where(
        active.family == RefreshSession.family, active.user_id == RefreshSession.user_id,
        active.expires_at > now, active.revoked.is_(False),
    ).exists()
    await session.execute(delete(RefreshSession).where(
        RefreshSession.expires_at <= now, ~active_family,
    ).execution_options(synchronize_session=False))
    token = secrets.token_urlsafe(32)
    family = family or secrets.token_urlsafe(32)
    session.add(RefreshSession(token_hash=refresh_hash(token), user_id=user_id,
                               family=family, expires_at=now + REFRESH_LIFETIME))
    return token, family


async def revoke_refresh(session, user_id, family=None):
    query = update(RefreshSession).where(RefreshSession.user_id == user_id, RefreshSession.revoked.is_(False))
    if family is not None:
        query = query.where(RefreshSession.family == family)
    await session.execute(query.values(revoked=True))


async def lock_refresh_owner(session, token=None, user_id=None, *, allow_revoked=False):
    # Serialize rotation, password changes and logout on the account row.
    if user_id is None and token:
        owner = select(RefreshSession.user_id).where(RefreshSession.token_hash == refresh_hash(token))
        if not allow_revoked:
            owner = owner.where(RefreshSession.revoked.is_(False), RefreshSession.expires_at > utc_now())
        user_id = owner.scalar_subquery()
    return await session.scalar(update(User).where(User.id == user_id)
                                .values(id=User.id).returning(User.id))
