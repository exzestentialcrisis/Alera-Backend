"""Read-only summaries for currently owned households."""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel
from sqlalchemy.orm import Session
from uuid import UUID

from app.admin.service import list_households, resident_roster
from app.auth.admin_router import _AdminAuthRoute
from app.auth.dependencies import bearer_scheme
from app.auth.errors import AuthenticationError
from app.auth.security import decode_admin_selection_token
from app.core.config import Settings, get_settings
from app.db.database import get_db
from app.users.model import AccountStatus, User, UserRole

router = APIRouter(route_class=_AdminAuthRoute)


class HouseholdSummary(BaseModel):
    household_id: UUID
    household_name: str
    active_residents: int
    assigned: int
    unassigned: int
    conflicts: int


class OverviewSummary(BaseModel):
    households: list[HouseholdSummary]


@router.get("/overview/summary", response_model=OverviewSummary)
def overview_summary(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    # Only identity-selection credentials can authorize this cross-household read.
    # Household access tokens are deliberately rejected by the separate decoder.
    try:
        user_id = decode_admin_selection_token(
            credentials.credentials if credentials else "",
            secret=settings.alera_jwt_secret or "",
        )
    except AuthenticationError as exc:
        raise HTTPException(status_code=401, detail="Invalid selection credential.") from exc
    actor = db.get(User, user_id, populate_existing=True)
    if actor is None or actor.role is not UserRole.CARE_ADMIN or actor.account_status is not AccountStatus.ACTIVE:
        raise HTTPException(status_code=403, detail="Administrative access required.")
    summaries = []
    for household in list_households(db, actor):
        counts = {"ASSIGNED": 0, "UNASSIGNED": 0, "CONFLICT": 0}
        offset = 0
        while True:
            page = resident_roster(db, household.household_id, archived=False, search=None, limit=100, offset=offset)
            for resident in page["items"]:
                counts[resident["assignment_status"]] += 1
            offset += len(page["items"])
            if offset >= page["total"]:
                break
            if not page["items"]:
                raise HTTPException(status_code=503, detail="Summary temporarily unavailable.")
        summaries.append(HouseholdSummary(
            household_id=household.household_id, household_name=household.household_name,
            active_residents=offset, assigned=counts["ASSIGNED"],
            unassigned=counts["UNASSIGNED"], conflicts=counts["CONFLICT"],
        ))
    return OverviewSummary(households=summaries)
