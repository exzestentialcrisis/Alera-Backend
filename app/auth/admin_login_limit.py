"""Shared, fail-closed admission budget for POST /auth/admin/login only."""

import hashlib
import hmac
import math
from datetime import timedelta

from sqlalchemy import delete, func, insert, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth.admin_login_budget_model import AdminLoginBudget
from app.core.config import Settings

# Two-int advisory lock namespace dedicated to M2H, disjoint from existing
# single-bigint caregiver onboarding advisory locks. Transaction-scoped;
# works across processes and transaction-pooled connections.
_LOCK = "SELECT pg_advisory_xact_lock(1095517522, 1295140864)"
_SERVICE = "service"
_TABLE = AdminLoginBudget.__table__


class AdminLoginLimited(Exception):
    def __init__(self, retry_after: int):
        super().__init__("Admin login attempt budget exhausted.")
        self.retry_after = retry_after


class AdminLoginUnavailable(Exception):
    pass


def normalize_identity(email: str) -> str:
    # Must be identical to authenticate_admin's lookup normalization.
    return email.strip().lower()


def identity_bucket(email: str, secret: str) -> str:
    # Domain separation from both JWT signing and selection credentials.
    key = hmac.new(
        secret.encode("utf-8"), b"alera:admin-login-budget:v1", hashlib.sha256
    ).digest()
    return hmac.new(
        key, normalize_identity(email).encode("utf-8", errors="surrogatepass"),
        hashlib.sha256,
    ).hexdigest()


def _reserve(db: Session, key: str, settings: Settings) -> int:
    """Return zero on admission or a rounded-up delay. Caller commits."""
    db.execute(text("SET LOCAL lock_timeout = '2s'"))
    db.execute(text("SET LOCAL statement_timeout = '3s'"))
    db.execute(text(_LOCK))
    # Read PostgreSQL's wall clock AFTER acquiring the lock, not the
    # transaction start timestamp (which could precede a lock wait).
    now = db.scalar(select(func.clock_timestamp()))
    db.execute(delete(_TABLE).where(_TABLE.c.expires_at <= now))
    rows = {
        row.bucket_key: row
        for row in db.execute(select(_TABLE).where(
            _TABLE.c.bucket_key.in_([_SERVICE, key])
        ))
    }
    budgets = (
        (_SERVICE, settings.admin_login_service_limit, settings.admin_login_service_window_seconds),
        (key, settings.admin_login_identity_limit, settings.admin_login_identity_window_seconds),
    )
    retry_after = 0
    for bucket, limit, _ in budgets:
        row = rows.get(bucket)
        if row is not None and row.attempts >= limit:
            retry_after = max(retry_after, math.ceil((row.expires_at - now).total_seconds()))
    if retry_after:
        # Rejected attempts do not extend either window or consume a slot.
        return retry_after

    for bucket, _, window in budgets:
        row = rows.get(bucket)
        if row is None:
            db.execute(insert(_TABLE).values(
                bucket_key=bucket, attempts=1, expires_at=now + timedelta(seconds=window)
            ))
        else:
            db.execute(update(_TABLE).where(_TABLE.c.bucket_key == bucket).values(
                attempts=row.attempts + 1
            ))
    return 0


def reserve_admin_login(db: Session, email: str, settings: Settings) -> None:
    """Durably reserve BEFORE lookup/scrypt; never hold locks during hashing.

    Separate transaction prevents accidentally committing unrelated state in
    the request session. A failed or uncertain commit must not permit login.
    """
    secret = settings.alera_jwt_secret
    if not secret or not secret.strip():
        raise AdminLoginUnavailable("Administrative login temporarily unavailable.")
    try:
        key = identity_bucket(email, secret)
        with Session(bind=db.get_bind(), autoflush=False) as budget_db:
            with budget_db.begin():
                delay = _reserve(budget_db, key, settings)
    except (SQLAlchemyError, UnicodeError, ValueError):
        # No database errors, bound values, or user identity in response/logs.
        raise AdminLoginUnavailable("Administrative login temporarily unavailable.") from None
    if delay:
        raise AdminLoginLimited(delay)
