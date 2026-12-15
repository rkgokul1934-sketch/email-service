"""
GTMR Email Service - Local Authentication Endpoints
Provides /register, /login, and /me issuing HS256 JWTs compatible with app.core.auth.
"""
import hashlib
import hmac
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from jose import jwt
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.auth import ServiceUser, get_current_user
from app.database import get_db
from app.models.local_user import LocalUser

router = APIRouter(prefix="/api/auth", tags=["Auth"])

_PBKDF2_ITERATIONS = 260_000


def _hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), _PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${_PBKDF2_ITERATIONS}${salt}${dk.hex()}"


def _verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, iters_s, salt, expected_hex = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), int(iters_s))
        return hmac.compare_digest(dk.hex(), expected_hex)
    except Exception:
        return False


def _issue_access_token(user: LocalUser) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user.id),
        "client_id": str(user.client_id),
        "email": user.email,
        "name": user.name,
        "role": user.role,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(days=7)).timestamp()),
    }
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=6, max_length=128)
    name: Optional[str] = Field(default="", max_length=255)
    client_id: Optional[UUID] = None

    @field_validator("email")
    @classmethod
    def _validate_email(cls, v: str) -> str:
        s = v.strip().lower()
        if "@" not in s or "." not in s.split("@", 1)[1]:
            raise ValueError("Invalid email address")
        return s


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def _validate_email(cls, v: str) -> str:
        s = v.strip().lower()
        if "@" not in s or "." not in s.split("@", 1)[1]:
            raise ValueError("Invalid email address")
        return s


def _user_dict(user: LocalUser) -> dict:
    return {
        "id": str(user.id),
        "client_id": str(user.client_id),
        "email": user.email,
        "name": user.name,
        "role": user.role,
    }


@router.post("/register", status_code=status.HTTP_201_CREATED)
async def register(req: RegisterRequest, db: AsyncSession = Depends(get_db)):
    """Register a local account and return an HS256 JWT Bearer token."""
    normalized_email = req.email.strip().lower()
    existing = await db.execute(select(LocalUser).where(LocalUser.email == normalized_email))
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="An account with this email already exists")

    user = LocalUser(
        id=uuid.uuid4(),
        client_id=req.client_id or uuid.uuid4(),
        email=normalized_email,
        name=(req.name or "").strip(),
        role="admin",
        password_hash=_hash_password(req.password),
        is_active=True,
    )
    db.add(user)
    await db.flush()

    token = _issue_access_token(user)
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": _user_dict(user),
    }


@router.post("/login")
async def login(req: LoginRequest, db: AsyncSession = Depends(get_db)):
    """Authenticate an existing account and return an HS256 JWT Bearer token."""
    normalized_email = req.email.strip().lower()
    result = await db.execute(select(LocalUser).where(LocalUser.email == normalized_email))
    user = result.scalar_one_or_none()

    if user is None or not user.is_active or not _verify_password(req.password, user.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password")

    token = _issue_access_token(user)
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": _user_dict(user),
    }


@router.get("/me")
async def me(user: ServiceUser = Depends(get_current_user)):
    """Return the authenticated identity from the active JWT."""
    return {
        "user_id": str(user.user_id),
        "client_id": str(user.client_id),
        "email": user.email,
        "role": user.role,
    }
