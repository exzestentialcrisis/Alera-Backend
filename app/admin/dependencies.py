from dataclasses import dataclass
from uuid import UUID

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dependencies import bearer_scheme, get_current_actor
from app.auth.errors import AuthenticationError
from app.auth.security import decode_access_token
from app.core.config import Settings, get_settings
from app.db.database import get_db
from app.households.model import Household, HouseholdStatus
from app.users.model import User, UserRole


@dataclass(frozen=True)
class AdminContext:
    actor: User
    household: Household


def owned_households(actor: User):
    return select(Household).where(
        Household.created_by_user_id == actor.user_id,
        Household.household_status == HouseholdStatus.ACTIVE,
        Household.archived_at.is_(None),
    )


def require_owned_household(db: Session, actor: User, household_id: UUID) -> Household:
    household = db.scalar(
        owned_households(actor).where(Household.household_id == household_id)
    )
    if household is None:
        raise HTTPException(status_code=403, detail="Household access unavailable.")
    return household


async def get_admin_context(
    actor: User = Depends(get_current_actor),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> AdminContext:
    if actor.role is not UserRole.CARE_ADMIN:
        raise HTTPException(status_code=403, detail="Administrative access required.")
    # The existing actor dependency checks the signature, expiration and active
    # account. Revalidate the signed household against current database ownership.
    try:
        claims = decode_access_token(
            credentials.credentials if credentials else "",
            secret=settings.alera_jwt_secret or "",
        )
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=401, detail="Invalid or expired bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    household = require_owned_household(db, actor, UUID(claims["household_id"]))
    return AdminContext(actor=actor, household=household)
