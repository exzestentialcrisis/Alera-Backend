"""Identity-first administrative authentication; no operational authorization."""

import secrets
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.admin.service import list_households, switch_household
from app.auth.errors import AuthenticationError
from app.auth.admin_login_limit import normalize_identity
from app.auth.schema import AdminLoginRequest
from app.auth.security import (
    create_admin_selection_token,
    decode_admin_selection_token,
    hash_password,
    verify_password,
)
from app.core.config import Settings
from app.users.model import AccountStatus, User, UserRole


# Equalize the normal scrypt cost for unknown/passwordless accounts. This is
# generated locally at process startup, never persisted or returned.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(32))


def authenticate_admin(
    db: Session, credentials: AdminLoginRequest, settings: Settings,
) -> dict:
    # The DB uniqueness constraint is case-sensitive; refuse ambiguous
    # normalized identities rather than arbitrarily choosing an account.
    identity = normalize_identity(credentials.email)
    # PostgreSQL text cannot contain NUL or unpaired Unicode surrogates.
    # Schema-valid but unqueryable identities follow the same dummy-hash path.
    matches = []
    if identity and "\x00" not in identity and not any(
        0xD800 <= ord(character) <= 0xDFFF for character in identity
    ):
        matches = db.scalars(
            select(User).where(func.lower(User.email) == identity).limit(2)
        ).all()
    user = matches[0] if len(matches) == 1 else None
    password_ok = verify_password(
        credentials.password,
        user.password_hash if user is not None and user.password_hash else _DUMMY_HASH,
    )
    if (
        user is None or not user.password_hash or not password_ok
        or user.role is not UserRole.CARE_ADMIN
        or user.account_status is not AccountStatus.ACTIVE
    ):
        raise AuthenticationError("Invalid email or password.")

    token, expires_at = create_admin_selection_token(
        user_id=user.user_id, secret=settings.alera_jwt_secret or "",
    )
    return {
        "actor": {"user_id": user.user_id, "full_name": user.full_name, "role": user.role},
        "households": list_households(db, user),
        "selection_token": token,
        "expires_at": expires_at,
    }


def select_admin_household(
    db: Session, token: str, household_id: UUID, settings: Settings,
) -> dict:
    user_id = decode_admin_selection_token(
        token, secret=settings.alera_jwt_secret or "",
    )
    # Recheck current identity state; never trust role/ownership from the client
    # or the earlier household list.
    user = db.get(User, user_id, populate_existing=True)
    if (
        user is None or user.role is not UserRole.CARE_ADMIN
        or user.account_status is not AccountStatus.ACTIVE
    ):
        raise AuthenticationError("Invalid or expired selection credential.")
    # Existing M1A ownership/lifecycle checks and scoped response.
    return switch_household(db, user, household_id, settings)
