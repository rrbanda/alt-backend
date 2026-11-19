"""
Authentication dependency.

Validates NextAuth JWT (from cookie or Authorization header) or X-API-Key.
Never compares secrets with ==. Anonymous routes skip this dependency.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt

from app.config import settings

_bearer = HTTPBearer(auto_error=False)


@dataclass
class User:
    id: str
    email: str | None
    scope: str  # = settings.gate_scope for the deployment


async def require_auth(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> User:
    """Resolve the caller from JWT or API key. Raises 401 on failure."""
    token: str | None = None

    # 1. Bearer token
    if credentials:
        token = credentials.credentials

    # 2. X-API-Key
    api_key = request.headers.get("X-API-Key")
    if api_key and settings.AGENT_API_KEY:
        if secrets.compare_digest(api_key, settings.AGENT_API_KEY):
            return User(id="agent", email=None, scope=settings.gate_scope)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail={"error": "INVALID_API_KEY", "message": "Invalid API key."})

    # 3. NextAuth session cookie
    if not token:
        cookie = request.cookies.get("next-auth.session-token") or \
                 request.cookies.get("__Secure-next-auth.session-token")
        if cookie:
            token = cookie

    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail={"error": "UNAUTHORIZED", "message": "Authentication required."})

    if not settings.NEXTAUTH_SECRET:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail={"error": "AUTH_NOT_CONFIGURED",
                                    "message": "Auth not configured."})

    try:
        payload = jwt.decode(token, settings.NEXTAUTH_SECRET, algorithms=["HS256"])
        return User(
            id=payload.get("sub", ""),
            email=payload.get("email"),
            scope=settings.gate_scope,
        )
    except JWTError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail={"error": "INVALID_TOKEN", "message": "Invalid token."})
