from typing import Annotated
from uuid import UUID

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.patients.model import ElderlyPatient
from app.households.model import Household, HouseholdStatus

from app.auth.errors import AuthenticationError
from app.household_access.membership import managed_operational
from app.household_access.model import ManagedCaregiverMembership
from app.auth.security import decode_access_token
from app.core.config import Settings, get_settings
from app.db.database import get_db
from app.users.model import AccountStatus, User, UserRole


bearer_scheme = HTTPBearer(auto_error=False)


async def get_current_actor(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Depends(bearer_scheme)
    ],
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> User:
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired bearer token.",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise unauthorized
    try:
        claims = decode_access_token(
            credentials.credentials, secret=settings.alera_jwt_secret or ""
        )
    except AuthenticationError as exc:
        raise unauthorized from exc
    # Fetch optional membership in the existing actor lookup, not a separate
    # round trip for every legacy caregiver/patient read.
    row = db.execute(select(User, ManagedCaregiverMembership).outerjoin(
        ManagedCaregiverMembership, ManagedCaregiverMembership.user_id == User.user_id
    ).where(User.user_id == UUID(claims["sub"])).execution_options(populate_existing=True)).one_or_none()
    if row is None:
        raise unauthorized
    actor, member = row
    if actor.account_status is not AccountStatus.ACTIVE:
        raise unauthorized
    if member is not None and not managed_operational(db, actor, member, UUID(claims["household_id"])):
        raise unauthorized
    if actor.role is UserRole.ELDERLY_PATIENT:
        patient = db.scalar(select(ElderlyPatient).where(
            ElderlyPatient.user_id == actor.user_id,
            ElderlyPatient.household_id == UUID(claims["household_id"]),
            ElderlyPatient.archived_at.is_(None),
        ))
        household = db.get(Household, UUID(claims["household_id"]))
        if (patient is None or household is None
                or household.household_status is not HouseholdStatus.ACTIVE
                or household.archived_at is not None):
            raise unauthorized
    return actor


async def get_current_operational_actor(
    actor: User = Depends(get_current_actor),
) -> User:
    """Administrative accounts do not participate in live care operations."""
    if actor.role is UserRole.CARE_ADMIN:
        raise HTTPException(status_code=403, detail="Operational access required.")
    return actor


async def get_current_caregiver(actor: User = Depends(get_current_operational_actor)) -> User:
    if actor.role is not UserRole.CAREGIVER:
        raise HTTPException(status_code=403, detail="Caregiver access required.")
    return actor

async def get_current_patient(
    actor: User = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> ElderlyPatient:
    if actor.role is not UserRole.ELDERLY_PATIENT:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Patient access required.",
        )

    patient = db.scalar(
        select(ElderlyPatient).where(
            ElderlyPatient.user_id == actor.user_id,
            ElderlyPatient.archived_at.is_(None),
        )
    )

    if patient is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Patient access unavailable.",
        )

    return patient