"""JWT utilities, password hashing, and auth dependency."""

import asyncio
import hashlib
import hmac
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import bcrypt
import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.session import get_db

bearer_scheme = HTTPBearer()


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(plain: str, hashed: str) -> bool:
    return bcrypt.checkpw(plain.encode(), hashed.encode())


def create_access_token(user_id: str, email: str, role: str) -> str:
    expire = datetime.now(timezone.utc) + timedelta(
        minutes=settings.jwt_access_token_expire_minutes
    )
    payload = {
        "sub": user_id,
        "email": email,
        "role": role,
        "exp": expire,
        "type": "access",
        "jti": str(uuid.uuid4()),
    }
    return jwt.encode(payload, settings.secret_key, algorithm="HS256")


def create_refresh_token(user_id: str) -> str:
    expire = datetime.now(timezone.utc) + timedelta(days=settings.jwt_refresh_token_expire_days)
    payload = {
        "sub": user_id,
        "exp": expire,
        "type": "refresh",
        "jti": str(uuid.uuid4()),
    }
    return jwt.encode(payload, settings.secret_key, algorithm="HS256")


def decode_token(token: str) -> dict:
    try:
        return jwt.decode(token, settings.secret_key, algorithms=["HS256"])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")


async def decode_refresh_token(token: str) -> dict:
    """Decode a refresh token and check it against the Redis blacklist."""
    payload = decode_token(token)
    if payload.get("type") != "refresh":
        raise HTTPException(status_code=401, detail="Invalid token type")
    jti = payload.get("jti")
    if jti:
        from app.core.token_blacklist import is_token_blacklisted
        if await is_token_blacklisted(jti):
            raise HTTPException(status_code=401, detail="Token has been revoked")
    return payload


# Keys that matched, by digest: key → the stored hash it matched. bcrypt takes about 0.2 s, and a
# client sends its key with every request. The key's row is still read each time, so a key that is
# revoked, expired or replaced stops working at once.
_matched: dict[bytes, str] = {}


async def _key_matches(token: str, key_hash: str) -> bool:
    digest = hashlib.sha256(token.encode()).digest()
    if hmac.compare_digest(_matched.get(digest, ""), key_hash):
        return True
    if not await asyncio.to_thread(bcrypt.checkpw, token.encode(), key_hash.encode()):
        return False
    if len(_matched) >= 1000:
        _matched.clear()
    _matched[digest] = key_hash
    return True


async def _authenticate_api_key(token: str, db: AsyncSession):
    """Authenticate a request using an sk-sutra_ API key: (user, whether a person decides on its screen)."""
    from datetime import datetime, timezone
    from app.models.api_key import ApiKey
    from app.models.user import User

    key_prefix = token[:16]
    result = await db.execute(
        select(ApiKey).where(ApiKey.key_prefix == key_prefix, ApiKey.is_active == True)
    )
    api_key = result.scalar_one_or_none()

    if not api_key:
        raise HTTPException(status_code=401, detail="Invalid API key")

    if api_key.expires_at and api_key.expires_at < datetime.now(timezone.utc):
        raise HTTPException(status_code=401, detail="API key expired")

    if not await _key_matches(token, api_key.key_hash):
        raise HTTPException(status_code=401, detail="Invalid API key")

    # Update last_used_at (best-effort, non-blocking)
    can_approve = api_key.can_approve
    api_key.last_used_at = datetime.now(timezone.utc)
    try:
        await db.commit()
    except Exception:
        pass

    result2 = await db.execute(select(User).where(User.id == api_key.user_id))
    user = result2.scalar_one_or_none()
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="User not found or inactive")
    return user, can_approve


@dataclass(frozen=True)
class Caller:
    user: Any
    via: str  # SESSION, SCREEN or API_KEY of app/core/action_approvals.py


async def get_caller(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> Caller:
    from app.models.user import User

    token = credentials.credentials

    # API key authentication
    if token.startswith("sk-sutra_"):
        user, can_approve = await _authenticate_api_key(token, db)
        return Caller(user, "screen" if can_approve else "api_key")

    payload = decode_token(token)
    if payload.get("type") != "access":
        raise HTTPException(status_code=401, detail="Invalid token type")

    result = await db.execute(select(User).where(User.id == payload["sub"]))
    user = result.scalar_one_or_none()

    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="User not found or inactive")

    return Caller(user, "session")


async def get_current_user(caller: Caller = Depends(get_caller)):
    return caller.user


async def require_session(caller: Caller = Depends(get_caller)):
    """A person signed in to Sutra, not a program with an API key."""
    if caller.via != "session":
        raise HTTPException(status_code=403, detail="Sign in to Sutra to do this; an API key can't.")
    return caller.user
