from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.admin.assignment_schema import (
    CaregiverDeactivation, ResidentAssignmentHistory, ResidentTransfer, TransferEvent,
)
from app.admin.assignment_service import (
    deactivate_caregiver, read_assignment_history, transfer_resident,
)
from app.admin.caregiver_schema import AdministrativeCaregiver
from app.admin.dependencies import AdminContext, get_admin_context
from app.auth.admin_router import _AdminAuthRoute
from app.db.database import get_db

router = APIRouter(prefix="/households/{household_id}", route_class=_AdminAuthRoute)


@router.get("/residents/{patient_id}/assignment-history", response_model=ResidentAssignmentHistory)
def history(household_id: UUID, patient_id: UUID,
            context: AdminContext = Depends(get_admin_context), db: Session = Depends(get_db)):
    try:
        return read_assignment_history(db, context, household_id, patient_id)
    finally:
        # This read holds a shared resident lock for a consistent snapshot.
        db.rollback()


@router.post("/residents/{patient_id}/transfer", response_model=TransferEvent)
def transfer(household_id: UUID, patient_id: UUID, payload: ResidentTransfer,
             context: AdminContext = Depends(get_admin_context), db: Session = Depends(get_db)):
    try:
        return transfer_resident(db, context, household_id, patient_id, payload)
    except Exception:
        db.rollback()
        raise


@router.post("/caregivers/{user_id}/deactivate", response_model=AdministrativeCaregiver)
def deactivate(household_id: UUID, user_id: UUID, payload: CaregiverDeactivation,
               context: AdminContext = Depends(get_admin_context), db: Session = Depends(get_db)):
    try:
        return deactivate_caregiver(db, context, household_id, user_id, payload)
    except Exception:
        db.rollback()
        raise
