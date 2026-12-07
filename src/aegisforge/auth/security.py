from __future__ import annotations

from datetime import UTC, datetime, timedelta

import bcrypt
import jwt
from jwt import PyJWTError

from aegisforge.config import Settings

ALGORITHM = "HS256"


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, password_hash: str) -> bool:
    return bcrypt.checkpw(password.encode(), password_hash.encode())


def create_access_token(subject: str, settings: Settings, token_version: int = 0) -> str:
    expires_delta = timedelta(minutes=settings.access_token_expire_minutes)
    expire = datetime.now(UTC) + expires_delta
    # ``tv`` binds the token to the user's current token_version; bumping the
    # version server-side revokes every token issued before.
    payload = {"sub": subject, "exp": expire, "tv": int(token_version)}
    return jwt.encode(payload, settings.secret_key, algorithm=ALGORITHM)


def decode_token(token: str, settings: Settings) -> dict:
    try:
        return jwt.decode(token, settings.secret_key, algorithms=[ALGORITHM])
    except PyJWTError as exc:
        raise ValueError("Invalid token") from exc
