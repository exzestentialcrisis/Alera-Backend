from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session
from app.auth.dependencies import get_current_patient
from app.core.config import Settings, get_settings
from app.health_events.history import patient_vital_history
from app.health_events.model import MetricType
from app.patients.model import ElderlyPatient
from app.db.database import get_db
from app.health_events.errors import (
    ExternalEventConflictError,
    HealthEventConstraintError,
    PatientNotFoundError,
)
from app.health_events.schema import (
    HealthEventCreate,
    HealthEventResponse,
    PatientVitalHistoryResponse,
)
from app.health_events.service import create_health_event

router = APIRouter(
    prefix="/api/v1/health-events",
    tags=["Health Events"],
)


@router.get("/history", response_model=PatientVitalHistoryResponse)
def get_patient_vital_history(
    metric_type: Literal["HEART_RATE", "SPO2"],
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = None,
    db: Session = Depends(get_db),
    patient: ElderlyPatient = Depends(get_current_patient),
    settings: Settings = Depends(get_settings),
):
    return patient_vital_history(
        db,
        patient.patient_id,
        MetricType(metric_type),
        limit,
        cursor,
        settings.alera_jwt_secret or "",
    )


@router.post(
    "",
    response_model=HealthEventResponse,
)

def create_event(
    event: HealthEventCreate,
    db: Session = Depends(get_db),
    patient: ElderlyPatient = Depends(get_current_patient),
):
    if event.patient_id != patient.patient_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Patient identity mismatch.",
        )

    try:
        return create_health_event(db, event)

    except PatientNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc

    except ExternalEventConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    except HealthEventConstraintError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
