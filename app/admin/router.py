from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.admin.dependencies import AdminContext, get_admin_context
from app.admin.schema import AdminHouseholds, AdminResidentRoster
from app.admin.service import list_households, resident_roster
from app.db.database import get_db


router = APIRouter(prefix="/api/v1/admin", tags=["Administration"])


@router.get("/households", response_model=AdminHouseholds)
def read_households(
    response: Response,
    context: AdminContext = Depends(get_admin_context),
    db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    return {
        "active_household_id": context.household.household_id,
        "items": list_households(db, context.actor),
    }


@router.get("/households/{household_id}/residents", response_model=AdminResidentRoster)
def read_residents(
    household_id: UUID,
    response: Response,
    archived: bool = False,
    search: Annotated[str | None, Query(max_length=150)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    context: AdminContext = Depends(get_admin_context),
    db: Session = Depends(get_db),
):
    if household_id != context.household.household_id:
        raise HTTPException(status_code=403, detail="Household scope mismatch.")
    response.headers["Cache-Control"] = "no-store"
    return resident_roster(db, household_id, archived=archived, search=search,
                           limit=limit, offset=offset)


from app.admin.caregiver_router import router as caregiver_admin_router
from app.admin.assignment_router import router as assignment_admin_router

router.include_router(caregiver_admin_router)
router.include_router(assignment_admin_router)

from app.admin.overview_router import router as overview_admin_router

router.include_router(overview_admin_router)

from app.admin.metrics_router import router as metrics_admin_router

router.include_router(metrics_admin_router)
