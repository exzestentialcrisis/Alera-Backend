import base64
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.auth.security import create_access_token
from app.health_events.model import HealthEvent, MetricType, ValidationStatus
from app.patients.model import ElderlyPatient
from app.users.model import User, UserRole
from tests.integration.test_caregiver_auth import api_app, JWT_SECRET, make_household, request

pytestmark = pytest.mark.integration
AT = datetime(2026, 12, 1, 6, tzinfo=timezone.utc)
PATH = "/api/v1/health-events/history"


def headers(user, household):
    token, _ = create_access_token(
        user_id=user.user_id,
        household_id=household.household_id,
        secret=JWT_SECRET,
        expires_minutes=30,
    )
    return {"Authorization": f"Bearer {token}"}


def add_event(db, patient, *, metric=MetricType.HEART_RATE, value="78", at=AT,
              state=ValidationStatus.VALID_REALTIME):
    row = HealthEvent(
        patient_id=patient.patient_id,
        metric_type=metric,
        numeric_value=Decimal(value) if value is not None else None,
        recorded_at=at,
        validation_status=state,
        raw_payload={},
    )
    db.add(row)
    db.flush()
    return row


def get_history(app, user, household, **params):
    return request(
        app,
        "GET",
        PATH,
        headers=headers(user, household),
        params={"metric_type": "HEART_RATE", **params},
    )


def test_history_scopes_patient_filters_metric_and_validation(api_app, db_session):
    admin, household, patient, user = make_household(db_session, "Home", "AAAA-BBBB")
    other_user = User(full_name="Second Patient", role=UserRole.ELDERLY_PATIENT)
    db_session.add(other_user)
    db_session.flush()
    other = ElderlyPatient(user_id=other_user.user_id, household_id=household.household_id)
    db_session.add(other)
    db_session.flush()
    newest = add_event(db_session, patient, value="78.25")
    delayed = add_event(db_session, patient, value="75", at=AT-timedelta(minutes=1),
                        state=ValidationStatus.DELAYED_USABLE)
    add_event(db_session, patient, value="180", at=AT+timedelta(minutes=1),
              state=ValidationStatus.INVALID)
    spo2 = add_event(db_session, patient, metric=MetricType.SPO2, value="97")
    add_event(db_session, other, value="88")
    db_session.commit()

    body = get_history(api_app, user, household).json()
    assert body["metric_type"] == "HEART_RATE" and body["unit"] == "bpm"
    assert [item["event_id"] for item in body["items"]] == [
        str(newest.event_id), str(delayed.event_id)
    ]
    assert body["items"][0]["value"] == 78.25
    assert body["items"][0]["recorded_at"].endswith("Z")
    assert get_history(api_app, other_user, household).json()["items"][0]["value"] == 88
    oxygen = get_history(api_app, user, household, metric_type="SPO2").json()
    assert oxygen["unit"] == "%"
    assert [item["event_id"] for item in oxygen["items"]] == [str(spo2.event_id)]
    assert get_history(api_app, admin, household).status_code == 403


def test_history_keyset_cursor_pages_identical_timestamps(api_app, db_session):
    _, household, patient, user = make_household(db_session, "Home", "AAAA-BBBB")
    rows = [add_event(db_session, patient, value=str(70 + i)) for i in range(5)]
    db_session.commit()
    expected = [str(r.event_id) for r in sorted(rows, key=lambda r: r.event_id, reverse=True)]
    seen = []
    cursor = None
    while True:
        page = get_history(api_app, user, household, limit=2,
                           **({"cursor": cursor} if cursor else {})).json()
        seen.extend(item["event_id"] for item in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == expected
    first_cursor = get_history(api_app, user, household, limit=2).json()["next_cursor"]
    assert get_history(api_app, user, household, metric_type="SPO2", cursor=first_cursor).status_code == 422
    # The penultimate character contains signature bits, not unused pad bits.
    replacement = "A" if first_cursor[-2] != "A" else "B"
    tampered = first_cursor[:-2] + replacement + first_cursor[-1]
    assert get_history(api_app, user, household, cursor=tampered).status_code == 422

    # This fixture has two unused bits in its final Base64URL character.
    # Flip one to construct a distinct spelling of the same signed bytes.
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    assert len(first_cursor) % 4 == 3
    alias = first_cursor[:-1] + alphabet[alphabet.index(first_cursor[-1]) ^ 1]
    assert alias != first_cursor
    assert base64.urlsafe_b64decode(alias + "=") == base64.urlsafe_b64decode(first_cursor + "=")
    assert get_history(api_app, user, household, cursor=alias).status_code == 422


def test_history_empty_auth_and_invalid_query(api_app, db_session):
    admin, household, _, user = make_household(db_session, "Home", "AAAA-BBBB")
    db_session.commit()
    assert get_history(api_app, user, household).json() == {
        "metric_type": "HEART_RATE", "unit": "bpm", "items": [], "next_cursor": None,
    }
    assert request(api_app, "GET", PATH, params={"metric_type": "HEART_RATE"}).status_code == 401
    assert request(api_app, "GET", PATH, headers={"Authorization": "Bearer bad"},
                   params={"metric_type": "HEART_RATE"}).status_code == 401
    assert get_history(api_app, admin, household).status_code == 403
    for params in ({"metric_type": "ACTIVITY"}, {"limit": 0}, {"limit": 101}, {"cursor": "bad"}):
        assert get_history(api_app, user, household, **params).status_code == 422


def test_idempotent_upload_retry_has_single_history_item(api_app, db_session):
    _, household, patient, user = make_household(db_session, "Home", "AAAA-BBBB")
    db_session.commit()
    payload = {
        "patient_id": str(patient.patient_id),
        "external_event_id": "history-retry-synthetic-1",
        "metric_type": "HEART_RATE",
        "numeric_value": 79,
        "metric_unit": "bpm",
        "recorded_at": AT.isoformat(),
        "validation_status": "VALID_REALTIME",
    }
    first = request(api_app, "POST", "/api/v1/health-events", headers=headers(user, household), json=payload)
    retry = request(api_app, "POST", "/api/v1/health-events", headers=headers(user, household), json=payload)
    assert first.status_code == retry.status_code == 200
    assert first.json()["event_id"] == retry.json()["event_id"]
    history = get_history(api_app, user, household)
    assert [(item["event_id"], item["value"]) for item in history.json()["items"]] == [(first.json()["event_id"], 79)]
