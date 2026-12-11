from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.security import HTTPAuthorizationCredentials
from uuid import UUID
from app.auth.dependencies import bearer_scheme, get_current_caregiver
from app.auth.security import decode_access_token
from app.auth.admin_router import _AdminAuthRoute
from app.auth.caregiver_setup import complete_setup
from app.household_access.membership import managed_membership, legacy_assigned, managed_operational
from app.households.model import Household, HouseholdStatus
from app.users.model import User
from sqlalchemy.orm import Session

from app.admin.dependencies import AdminContext, get_admin_context
from app.admin.service import switch_household
from app.auth.admin_router import router as admin_auth_router
from app.auth.errors import AuthenticationError
from app.auth.schema import (
    ActorProfile,
    CaregiverBootstrapResponse,
    CaregiverSetupRequest,
    CaregiverSetupResponse,
    CaregiverLoginRequest,
    CaregiverLoginResponse,
    HouseholdValidationRequest,
    HouseholdValidationResponse,
    HouseholdSwitchRequest,
    PatientAccessRequest,
)
from app.auth.service import (
    authenticate_caregiver,
    authenticate_patient,
    validate_household_code,
)
from app.core.config import Settings, get_settings
from app.db.database import get_db

router = APIRouter(prefix="/api/v1/auth", tags=["Authentication"])


@router.post(
    "/household/validate",
    response_model=HouseholdValidationResponse,
    summary="Validate a household code",
    description=(
        "Public onboarding check for an active, available household. This endpoint "
        "does not authenticate a caregiver or issue a token."
    ),
    responses={
        404: {
            "description": "The household is unknown, archived, or unavailable."
        }
    },
)
def validate_household(
    payload: HouseholdValidationRequest,
    db: Session = Depends(get_db),
):
    result = validate_household_code(db, payload)
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Household not found.",
        )
    return result


caregiver_router = APIRouter(route_class=_AdminAuthRoute)


@caregiver_router.post("/caregiver/login", response_model=CaregiverLoginResponse | CaregiverBootstrapResponse)
def caregiver_login(
    payload: CaregiverLoginRequest,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    try:
        return authenticate_caregiver(db, payload, settings)
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


@router.post("/patient/access", response_model=CaregiverLoginResponse)
def patient_access(
    payload: PatientAccessRequest,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    try:
        result = authenticate_patient(db, payload, settings)
        db.commit()
        return result
    except AuthenticationError as exc:
        db.rollback()
        raise HTTPException(
            status_code=401, detail="Invalid access code.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except Exception:
        db.rollback()
        raise


@router.post("/household/switch", response_model=CaregiverLoginResponse)
def household_switch(
    payload: HouseholdSwitchRequest,
    response: Response,
    context: AdminContext = Depends(get_admin_context),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    response.headers["Cache-Control"] = "no-store"
    return switch_household(db, context.actor, payload.household_id, settings)


router.include_router(admin_auth_router)


@caregiver_router.post("/caregiver/setup", response_model=CaregiverSetupResponse)
def finish_caregiver_setup(
    payload: CaregiverSetupRequest,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    if payload.new_password != payload.confirm_password or not payload.new_password.strip():
        raise HTTPException(422, "Passwords must match and contain non-whitespace characters.")
    try:
        return complete_setup(db, credentials.credentials if credentials else "", payload.new_password, settings)
    except AuthenticationError as exc:
        db.rollback()
        raise HTTPException(401, "Invalid or expired setup credential.", headers={"WWW-Authenticate": "Bearer"}) from exc
    except ValueError:
        db.rollback()
        raise HTTPException(422, "Choose a different password.") from None


@caregiver_router.get("/caregiver/session", response_model=ActorProfile)
def caregiver_session(
    actor: User = Depends(get_current_caregiver),
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    claims = decode_access_token(credentials.credentials, secret=settings.alera_jwt_secret or "")
    household_id = UUID(claims["household_id"])
    household = db.get(Household, household_id)
    member = managed_membership(db, actor.user_id)
    if (household is None or household.household_status is not HouseholdStatus.ACTIVE
            or household.archived_at is not None
            or (member is None and not legacy_assigned(db, actor.user_id, household_id))
            or (member is not None and not managed_operational(db, actor, member, household_id))):
        raise HTTPException(403, "Caregiver scope unavailable.")
    return {"user_id": actor.user_id, "full_name": actor.full_name, "role": actor.role,
            "household_id": household_id, "household_name": household.household_name,
            "household_code": household.household_code, "patient_id": None}


router.include_router(caregiver_router)
