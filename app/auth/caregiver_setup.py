"""Pending credential exchange, isolated from operational access tokens."""

import hashlib
import hmac
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.errors import AuthenticationError
from app.auth.security import (
    _decode_base64url, _encode_base64url, create_access_token,
    decode_access_token, hash_password, verify_password,
)
from app.core.config import Settings
from app.core.time import utc_now
from app.household_access.membership import managed_membership, membership_household, has_foreign_assignment
from app.household_access.model import ManagedCaregiverMembership
from app.households.model import Household
from app.users.model import AccountStatus, User, UserRole


def _key(secret: str, revision: UUID) -> str:
    if not secret:
        raise AuthenticationError("Setup unavailable.")
    return hmac.new(secret.encode(), b"alera:caregiver-setup:v1:" + revision.bytes, hashlib.sha256).hexdigest()


def create_bootstrap(user: User, household: Household, member: ManagedCaregiverMembership, settings: Settings):
    # Four segments, distinct signing key; the normal decoder rejects it.
    token, expires = create_access_token(
        user_id=user.user_id, household_id=household.household_id,
        secret=_key(settings.alera_jwt_secret or "", member.credential_revision),
        expires_minutes=min(30, settings.alera_jwt_access_token_minutes),
    )
    return {
        "setup_required": True,
        "bootstrap_token": f"{member.credential_revision}.{token}",
        "token_type": "bearer",
        "expires_at": expires,
        "actor": {"user_id": user.user_id, "full_name": user.full_name, "role": user.role,
                  "household_id": household.household_id, "household_name": household.household_name,
                  "household_code": household.household_code, "patient_id": None},
        "email": user.email,
        "phone_number": user.phone_number,
    }


def decode_bootstrap(token: str, settings: Settings):
    failure = AuthenticationError("Invalid or expired setup credential.")
    if len(token) > 4096 or not token.isascii():
        raise failure
    try:
        prefix, signed = token.split(".", 1)
        revision = UUID(prefix)
        if prefix != str(revision):
            raise failure
        parts = signed.split(".")
        if len(parts) != 3 or any(_encode_base64url(_decode_base64url(part)) != part for part in parts):
            raise failure
        claims = decode_access_token(signed, secret=_key(settings.alera_jwt_secret or "", revision))
        return revision, UUID(claims["sub"]), UUID(claims["household_id"])
    except (ValueError, TypeError, KeyError, AuthenticationError) as exc:
        raise failure from exc


def pending_eligible(db, user, member, household_id):
    return (
        user is not None and user.role is UserRole.CAREGIVER
        and user.account_status is AccountStatus.INACTIVE
        and member is not None and member.active and member.setup_completed_at is None
        and member.delivery_status == "SENT" and member.household_id == household_id
        and membership_household(db, member) is not None
        and not has_foreign_assignment(db, member)
    )


def pending_login(db, user, household, member, password, settings):
    failure = AuthenticationError("Invalid household code, email, or password.")
    if not pending_eligible(db, user, member, household.household_id):
        raise failure
    now = utc_now()
    if member.blocked_until and member.blocked_until > now:
        raise failure
    if member.blocked_until:
        member.failed_attempts = 0
        member.blocked_until = None
    if not verify_password(password, user.password_hash):
        member.failed_attempts += 1
        if member.failed_attempts >= 5:
            member.blocked_until = now + timedelta(minutes=1)
        db.commit()
        raise failure
    member.failed_attempts = 0
    member.blocked_until = None
    result = create_bootstrap(user, household, member, settings)
    db.commit()
    return result


def complete_setup(db: Session, token: str, password: str, settings: Settings):
    revision, user_id, household_id = decode_bootstrap(token, settings)
    # Same user -> membership lock order as login/resend, refresh after wait.
    user = db.scalar(select(User).where(User.user_id == user_id)
                     .with_for_update().execution_options(populate_existing=True))
    member = managed_membership(db, user_id, lock=True)
    # Recheck expiry after waiting for locks.
    decode_bootstrap(token, settings)
    if not pending_eligible(db, user, member, household_id) or member.credential_revision != revision:
        raise AuthenticationError("Invalid or expired setup credential.")
    if verify_password(password, user.password_hash):
        raise ValueError("Choose a different password.")
    user.password_hash = hash_password(password)
    user.account_status = AccountStatus.ACTIVE
    member.setup_completed_at = utc_now()
    member.credential_revision = uuid4()
    member.failed_attempts = 0
    member.blocked_until = None
    db.commit()
    return {"status": "SETUP_COMPLETE", "login_required": True}
