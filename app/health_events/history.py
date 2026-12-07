"""Patient-scoped keyset pagination for individual vital readings."""

import base64
import binascii
import hashlib
import hmac
import json
from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select, tuple_
from sqlalchemy.orm import Session

from app.health_events.model import HealthEvent, MetricType, ValidationStatus
from app.health_events.schema import (
    PatientVitalHistoryItem,
    PatientVitalHistoryResponse,
)


def _encode_cursor(event: HealthEvent, patient_id: UUID, secret: str) -> str:
    payload = json.dumps(
        [
            str(patient_id),
            event.metric_type.value,
            event.recorded_at.isoformat(),
            str(event.event_id),
        ],
        separators=(",", ":"),
    ).encode()
    signature = hmac.new(secret.encode(), payload, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(payload + signature).rstrip(b"=").decode()


def _decode_cursor(
    cursor: str, patient_id: UUID, metric_type: MetricType, secret: str
) -> tuple[datetime, UUID]:
    try:
        if len(cursor) > 1024 or not cursor or not all(
            char.isalnum() or char in "-_" for char in cursor
        ):
            raise ValueError
        data = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        # Reject alternate encodings that decode to the same signed bytes.
        if base64.urlsafe_b64encode(data).rstrip(b"=").decode() != cursor:
            raise ValueError
        payload, signature = data[:-32], data[-32:]
        expected = hmac.new(secret.encode(), payload, hashlib.sha256).digest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError
        identity, metric, recorded, event_id = json.loads(payload)
        at = datetime.fromisoformat(recorded)
        if (
            identity != str(patient_id)
            or metric != metric_type.value
            or at.tzinfo is None
        ):
            raise ValueError
        return at.astimezone(timezone.utc), UUID(event_id)
    except (ValueError, TypeError, UnicodeDecodeError, binascii.Error) as exc:
        raise HTTPException(status_code=422, detail="Invalid history cursor.") from exc


def patient_vital_history(
    db: Session,
    patient_id: UUID,
    metric_type: MetricType,
    limit: int,
    cursor: str | None,
    secret: str,
) -> PatientVitalHistoryResponse:
    query = select(HealthEvent).where(
        HealthEvent.patient_id == patient_id,
        HealthEvent.metric_type == metric_type,
        HealthEvent.validation_status.in_(
            (ValidationStatus.VALID_REALTIME, ValidationStatus.DELAYED_USABLE)
        ),
        HealthEvent.numeric_value.is_not(None),
    )
    if cursor is not None:
        recorded_at, event_id = _decode_cursor(cursor, patient_id, metric_type, secret)
        query = query.where(
            tuple_(HealthEvent.recorded_at, HealthEvent.event_id)
            < (recorded_at, event_id)
        )
    events = db.scalars(
        query.order_by(HealthEvent.recorded_at.desc(), HealthEvent.event_id.desc())
        .limit(limit + 1)
    ).all()
    page = events[:limit]
    return PatientVitalHistoryResponse(
        metric_type=metric_type,
        unit="bpm" if metric_type is MetricType.HEART_RATE else "%",
        items=[
            PatientVitalHistoryItem(
                event_id=event.event_id,
                recorded_at=event.recorded_at.astimezone(timezone.utc),
                value=float(event.numeric_value),
            )
            for event in page
        ],
        next_cursor=(
            _encode_cursor(page[-1], patient_id, secret) if len(events) > limit else None
        ),
    )
