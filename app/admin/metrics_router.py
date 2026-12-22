"""Read-only, owned-household dashboard metrics."""
from datetime import timedelta

from fastapi import APIRouter, Depends
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel
from sqlalchemy import select, func
from sqlalchemy.orm import Session

from app.admin.overview_router import authorized_admin
from app.admin.service import list_households
from app.alerts.model import Alert, AlertStatus
from app.alert_actions.model import AlertAction
from app.core.config import Settings, get_settings
from app.core.time import utc_now
from app.db.database import get_db
from app.auth.dependencies import bearer_scheme
from app.auth.admin_router import _AdminAuthRoute
from app.health_events.model import HealthEvent, MetricType, ValidationStatus
from app.monitoring_devices.model import MonitoringDevice, DeviceConnectionStatus, MonitoringDeviceType
from app.patients.model import ElderlyPatient
from app.reminders.model import ReminderOccurrence, ReminderTemplate
from app.reminders.enums import ReminderOccurrenceStatus

router = APIRouter(route_class=_AdminAuthRoute)


class VitalDay(BaseModel):
    date: str
    heart_rate: float | None
    spo2: float | None


class Metrics(BaseModel):
    vitals: list[VitalDay]
    reminders: dict[str, int]
    devices: dict[str, int]
    urgent_alerts: int
    recent: list[dict]


@router.get("/overview/metrics", response_model=Metrics)
def metrics(credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
            db: Session = Depends(get_db), settings: Settings = Depends(get_settings)):
    actor = authorized_admin(credentials, db, settings)
    ids = [h.household_id for h in list_households(db, actor)]
    patients = select(ElderlyPatient.patient_id).where(
        ElderlyPatient.household_id.in_(ids), ElderlyPatient.archived_at.is_(None))
    now = utc_now()
    first = now.date() - timedelta(days=6)
    day = func.date(func.timezone("UTC", HealthEvent.recorded_at))
    rows = db.execute(select(day, HealthEvent.metric_type, func.avg(HealthEvent.numeric_value)).where(
        HealthEvent.patient_id.in_(patients), HealthEvent.validation_status == ValidationStatus.VALID_REALTIME,
        HealthEvent.metric_type.in_([MetricType.HEART_RATE, MetricType.SPO2]),
        HealthEvent.recorded_at <= now, day >= first,
    ).group_by(day, HealthEvent.metric_type)).all()
    values = {(d, kind): float(value) if value is not None else None for d, kind, value in rows}
    vitals = [VitalDay(date=(d := first + timedelta(days=i)).isoformat(),
                       heart_rate=values.get((d, MetricType.HEART_RATE)),
                       spo2=values.get((d, MetricType.SPO2))) for i in range(7)]
    reminder_rows = db.execute(select(ReminderOccurrence.status, func.count()).join(
        ReminderTemplate, ReminderTemplate.reminder_template_id == ReminderOccurrence.reminder_template_id
    ).where(ReminderTemplate.patient_id.in_(patients),
            ReminderOccurrence.scheduled_at >= now - timedelta(days=7),
            ReminderOccurrence.scheduled_at <= now,
            ReminderOccurrence.status != ReminderOccurrenceStatus.CANCELED
    ).group_by(ReminderOccurrence.status)).all()
    reminders = {status.value: count for status, count in reminder_rows}
    devices = {"connected": 0, "disconnected": 0, "unknown": 0, "stale": 0, "low_battery": 0, "no_watch": 0}
    watches = db.execute(select(MonitoringDevice).where(
        MonitoringDevice.patient_id.in_(patients), MonitoringDevice.device_type == MonitoringDeviceType.WATCH
    )).scalars().all()
    total = db.scalar(select(func.count()).select_from(patients.subquery())) or 0
    devices["no_watch"] = total - len(watches)
    for watch in watches:
        if watch.last_seen_at < now - timedelta(minutes=10):
            devices["stale"] += 1
        elif watch.connection_status == DeviceConnectionStatus.CONNECTED:
            devices["connected"] += 1
        elif watch.connection_status == DeviceConnectionStatus.DISCONNECTED:
            devices["disconnected"] += 1
        else:
            devices["unknown"] += 1
        if watch.battery_percent is not None and watch.battery_percent < 10:
            devices["low_battery"] += 1
    from app.event_evaluations.model import EvaluationSeverity
    urgent = db.scalar(select(func.count()).select_from(Alert).where(
        Alert.patient_id.in_(patients), Alert.status.in_([AlertStatus.ACTIVE, AlertStatus.ACKNOWLEDGED]),
        Alert.severity == EvaluationSeverity.CRITICAL)) or 0
    actions = db.execute(select(AlertAction.action_type, AlertAction.performed_at, Alert.patient_id).join(
        Alert, Alert.alert_id == AlertAction.alert_id
    ).where(Alert.patient_id.in_(patients)).order_by(AlertAction.performed_at.desc()).limit(10)).all()
    recent = [{"action": kind.value, "at": at.isoformat(), "patient_id": str(pid)} for kind, at, pid in actions]
    return Metrics(vitals=vitals, reminders=reminders, devices=devices, urgent_alerts=urgent, recent=recent)
