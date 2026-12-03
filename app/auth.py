"""WP-1: single enrolled owner, scope-bound short-lived desk assertions.

The publisher credential is accepted exclusively by the publication route.
The backend never treats browser cookies as owner or transaction signatures.
"""

import secrets
from dataclasses import dataclass

from fastapi import Depends, Header, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt

from app.config import settings

_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class User:
    id: str
    email: str | None
    scope: str


def require_auth(credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> User:
    if not credentials:
        raise HTTPException(401, {"error": "UNAUTHENTICATED"})
    secret = settings.DESK_ASSERTION_SECRET or settings.NEXTAUTH_SECRET
    if not all(
        (
            secret,
            settings.OWNER_SUBJECT,
            settings.INSTALLATION_ID,
            settings.DESK_ISSUER,
            settings.DESK_AUDIENCE,
        )
    ):
        raise HTTPException(503, {"error": "OWNER_IDENTITY_UNAVAILABLE"})
    try:
        claims = jwt.decode(
            credentials.credentials,
            secret,
            algorithms=["HS256"],
            issuer=settings.DESK_ISSUER,
            audience=settings.DESK_AUDIENCE,
            options={"require_exp": True, "require_iat": True, "require_sub": True},
        )
        import time

        if not claims["iat"] <= time.time() < claims["exp"] or claims["exp"] - claims["iat"] > 300:
            raise ValueError("invalid assertion lifetime")
    except (JWTError, ValueError, TypeError):
        raise HTTPException(401, {"error": "INVALID_ASSERTION"}) from None
    if (
        claims["sub"] != settings.OWNER_SUBJECT
        or claims.get("scope") != settings.gate_scope
        or claims.get("mode") != settings.TRADING_MODE.value
    ):
        raise HTTPException(403, {"error": "FORBIDDEN"})
    return User(claims["sub"], None, settings.gate_scope)


def require_publisher(
    key: str | None = Header(None, alias="X-API-Key"),
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> User:
    supplied = key or (credentials.credentials if credentials else "")
    if not (
        settings.INSTALLATION_ID
        and settings.AGENT_API_KEY
        and supplied
        and secrets.compare_digest(supplied.encode(), settings.AGENT_API_KEY.encode())
    ):
        raise HTTPException(403, {"error": "PUBLISHER_REQUIRED"})
    return User("briefing-publisher", None, settings.gate_scope)
