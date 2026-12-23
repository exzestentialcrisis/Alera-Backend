"""Read-only summaries for currently owned households."""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel
from sqlalchemy.orm import Session
from uuid import UUID
from datetime import timedelta, timezone
from statistics import median
from sqlalchemy import select, func
from app.core.time import utc_now
from app.patients.model import ElderlyPatient
from app.alerts.model import Alert, AlertStatus
from app.alert_actions.model import AlertAction, AlertActionType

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
    actor = authorized_admin(credentials, db, settings)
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


def authorized_admin(credentials, db, settings):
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
    return actor


class DailyActivity(BaseModel):
    date: str
    alerts: int
    acknowledgments: int
    resolutions: int


class CareAnalytics(BaseModel):
    days: list[DailyActivity]
    window: str = "7 UTC calendar days including today"


@router.get("/overview/care-activity", response_model=CareAnalytics)
def care_activity(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    actor = authorized_admin(credentials, db, settings)
    household_ids = [h.household_id for h in list_households(db, actor)]
    patients = select(ElderlyPatient.patient_id).where(
        ElderlyPatient.household_id.in_(household_ids),
        ElderlyPatient.archived_at.is_(None),
    )
    today = utc_now().date()
    first = today - timedelta(days=6)
    # UTC timestamps are grouped explicitly to avoid database session timezone dependence.
    alert_day = func.date(func.timezone("UTC", Alert.detected_at))
    action_day = func.date(func.timezone("UTC", AlertAction.performed_at))
    alerts = dict(db.execute(select(alert_day, func.count()).where(
        Alert.patient_id.in_(patients), alert_day >= first, alert_day <= today,
    ).group_by(alert_day)).all())
    actions = db.execute(select(action_day, AlertAction.action_type, func.count()).join(
        Alert, Alert.alert_id == AlertAction.alert_id,
    ).join(User, User.user_id == AlertAction.performed_by_user_id).where(
            User.role == UserRole.CAREGIVER, Alert.patient_id.in_(patients), action_day >= first, action_day <= today,
            AlertAction.performed_by_user_id.is_not(None),
            AlertAction.action_type.in_([AlertActionType.ACKNOWLEDGE, AlertActionType.RESOLVE]),
    ).group_by(action_day, AlertAction.action_type)).all()
    counts = {(day, kind): count for day, kind, count in actions}
    return CareAnalytics(days=[DailyActivity(
        date=(day := first + timedelta(days=i)).isoformat(),
        alerts=alerts.get(day, 0),
        acknowledgments=counts.get((day, AlertActionType.ACKNOWLEDGE), 0),
        resolutions=counts.get((day, AlertActionType.RESOLVE), 0),
    ) for i in range(7)])


class AnalyticsDay(BaseModel):
    date: str
    alerts: int
    acknowledgments: int
    resolutions: int
    median_ack_seconds: float | None


class CareAnalyticsWindow(BaseModel):
    days: list[AnalyticsDay]
    open_alerts: dict[str, int]


@router.get("/overview/care-analytics/{window_days}", response_model=CareAnalyticsWindow)
def care_analytics(
    window_days: int,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    """Daily activity and first caregiver acknowledgment latency for owned households."""
    actor = authorized_admin(credentials, db, settings)
    if window_days not in (1, 7, 30, 90):
        raise HTTPException(status_code=422, detail="Unsupported analytics window.")
    ids = [h.household_id for h in list_households(db, actor)]
    patients = select(ElderlyPatient.patient_id).where(
        ElderlyPatient.household_id.in_(ids), ElderlyPatient.archived_at.is_(None),
    )
    now = utc_now()
    first = now.date() - timedelta(days=window_days - 1)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=window_days - 1)
    alert_day = func.date(func.timezone("UTC", Alert.detected_at))
    action_day = func.date(func.timezone("UTC", AlertAction.performed_at))
    alerts = dict(db.execute(select(alert_day, func.count()).where(
        Alert.patient_id.in_(patients), Alert.detected_at >= start, Alert.detected_at <= now,
    ).group_by(alert_day)).all())
    actions = db.execute(select(action_day, AlertAction.action_type, func.count()).join(
        Alert, Alert.alert_id == AlertAction.alert_id,
    ).join(User, User.user_id == AlertAction.performed_by_user_id).where(
        Alert.patient_id.in_(patients), User.role == UserRole.CAREGIVER,
        AlertAction.performed_at >= start, AlertAction.performed_at <= now,
        AlertAction.action_type.in_([AlertActionType.ACKNOWLEDGE, AlertActionType.RESOLVE]),
    ).group_by(action_day, AlertAction.action_type)).all()
    counts = {(day, kind): count for day, kind, count in actions}
    # Find the first caregiver acknowledgment across the alert's full history.
    first_ack = select(
        AlertAction.alert_id, func.min(AlertAction.performed_at).label("at"),
    ).join(User, User.user_id == AlertAction.performed_by_user_id).join(
        Alert, Alert.alert_id == AlertAction.alert_id,
    ).where(
        Alert.patient_id.in_(patients), User.role == UserRole.CAREGIVER,
        AlertAction.action_type == AlertActionType.ACKNOWLEDGE,
    ).group_by(AlertAction.alert_id).subquery()
    responses = db.execute(select(Alert.detected_at, first_ack.c.at).join(
        first_ack, first_ack.c.alert_id == Alert.alert_id,
    ).where(Alert.patient_id.in_(patients), first_ack.c.at >= start, first_ack.c.at <= now)).all()
    seconds_by_day = {}
    for detected, acknowledged in responses:
        seconds = (acknowledged - detected).total_seconds()
        if seconds >= 0:
            day = acknowledged.astimezone(timezone.utc).date()
            seconds_by_day.setdefault(day, []).append(seconds)
    from app.event_evaluations.model import EvaluationSeverity
    open_alerts = {severity.value: 0 for severity in EvaluationSeverity}
    for severity, count in db.execute(select(Alert.severity, func.count()).where(
        Alert.patient_id.in_(patients),
        Alert.status.in_([AlertStatus.ACTIVE, AlertStatus.ACKNOWLEDGED]),
    ).group_by(Alert.severity)).all():
        open_alerts[severity.value] = count
    days = []
    for i in range(window_days):
        day = first + timedelta(days=i)
        seconds = seconds_by_day.get(day, [])
        days.append(AnalyticsDay(
            date=day.isoformat(), alerts=alerts.get(day, 0),
            acknowledgments=counts.get((day, AlertActionType.ACKNOWLEDGE), 0),
            resolutions=counts.get((day, AlertActionType.RESOLVE), 0),
            median_ack_seconds=median(seconds) if seconds else None,
        ))
    return CareAnalyticsWindow(days=days, open_alerts=open_alerts)
