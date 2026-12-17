from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.admin.dependencies import AdminContext, get_admin_context
from app.admin.caregiver_schema import (
    AdministrativeCaregiver, AdministrativeCaregiverRoster, CredentialResend, ManagedCaregiverCreate,
)
from app.admin.caregiver_service import (
    caregiver_detail, caregiver_roster, create_managed_caregiver,
    resend_managed_credentials, scoped_household,
)
from app.auth.admin_router import _AdminAuthRoute
from app.db.database import get_db
from app.notifications.onboarding_email import OnboardingEmailTransport, get_onboarding_email_transport

router = APIRouter(prefix="/households/{household_id}/caregivers", route_class=_AdminAuthRoute)


@router.get("", response_model=AdministrativeCaregiverRoster)
def list_caregivers(
    household_id: UUID,
    search: Annotated[str | None, Query(max_length=150)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    context: AdminContext = Depends(get_admin_context),
    db: Session = Depends(get_db),
):
    household = scoped_household(db, context, household_id)
    return caregiver_roster(db, household, search=search, limit=limit, offset=offset)


@router.get("/{user_id}", response_model=AdministrativeCaregiver)
def read_caregiver(
    household_id: UUID, user_id: UUID,
    context: AdminContext = Depends(get_admin_context),
    db: Session = Depends(get_db),
):
    return caregiver_detail(db, scoped_household(db, context, household_id), user_id)


@router.post("", response_model=AdministrativeCaregiver, status_code=201)
def create_caregiver(
    household_id: UUID, payload: ManagedCaregiverCreate,
    context: AdminContext = Depends(get_admin_context),
    db: Session = Depends(get_db),
    transport: OnboardingEmailTransport | None = Depends(get_onboarding_email_transport),
):
    try:
        household = scoped_household(db, context, household_id, write=True)
        return create_managed_caregiver(db, household, payload, transport)
    except Exception:
        db.rollback()
        raise


@router.post("/{user_id}/resend", response_model=AdministrativeCaregiver)
def resend_caregiver(
    household_id: UUID, user_id: UUID, payload: CredentialResend,
    context: AdminContext = Depends(get_admin_context),
    db: Session = Depends(get_db),
    transport: OnboardingEmailTransport | None = Depends(get_onboarding_email_transport),
):
    try:
        household = scoped_household(db, context, household_id, write=True)
        return resend_managed_credentials(db, household, user_id, payload.credential_revision, transport)
    except Exception:
        db.rollback()
        raise
