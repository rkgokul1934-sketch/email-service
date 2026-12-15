"""
GTMR Email Service - Auth
Validates JWTs issued by the main GTMR API (shared secret).
"""
from datetime import datetime, timezone
from typing import Optional
from uuid import UUID

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from jose import JWTError, jwt

from app.config import settings

security = HTTPBearer()


class ServiceUser:
    """Lightweight user object extracted from JWT — no DB lookup needed."""
    def __init__(self, user_id: UUID, client_id: UUID, email: str, role: str, token: str = ""):
        self.id = user_id
        self.user_id = user_id
        self.client_id = client_id
        self.email = email
        self.role = role
        self.token = token  # Raw JWT for forwarding to GTMR API


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> ServiceUser:
    """Decode GTMR JWT and return a lightweight user object."""
    token = credentials.credentials
    try:
        payload = jwt.decode(
            token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM]
        )
        user_id = payload.get("sub")
        client_id = payload.get("client_id")
        email = payload.get("email", "")
        role = payload.get("role", "member")

        if not user_id or not client_id:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")

        return ServiceUser(
            user_id=UUID(user_id),
            client_id=UUID(client_id),
            email=email,
            role=role,
            token=token,
        )
    except JWTError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")


async def get_admin_user(user: ServiceUser = Depends(get_current_user)) -> ServiceUser:
    if user.role not in ("admin", "owner"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admin access required")
    return user
