from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.auth.security import create_access_token, decode_access_token, hash_password
from app.core.time import utc_now
from app.household_access.model import CaregiverPatientAssignment
from app.households.model import Household, HouseholdStatus
from app.patients.model import ElderlyPatient
from app.users.model import AccountStatus, User, UserRole
from tests.integration.test_caregiver_auth import (
    JWT_SECRET, api_app, login, make_household, request,
)
from tests.integration.test_patient_creation import headers

pytestmark = pytest.mark.integration
HOUSEHOLDS = "/api/v1/admin/households"
SWITCH = "/api/v1/auth/household/switch"


def roster(household):
    return f"{HOUSEHOLDS}/{household.household_id}/residents"


def add_household(db, admin, name, **values):
    item = Household(created_by_user_id=admin.user_id, household_name=name, **values)
    db.add(item)
    db.flush()
    return item


def add_resident(db, household, name, *, archived=False):
    user = User(full_name=name, role=UserRole.ELDERLY_PATIENT)
    db.add(user)
    db.flush()
    patient = ElderlyPatient(
        user_id=user.user_id, household_id=household.household_id,
        archived_at=utc_now() if archived else None,
    )
    db.add(patient)
    db.flush()
    return patient


def add_caregiver(db, name, **kwargs):
    caregiver = User(full_name=name, role=UserRole.CAREGIVER, **kwargs)
    db.add(caregiver)
    db.flush()
    return caregiver


def assign(db, admin, patient, caregiver, *, role="PRIMARY", ended=False):
    db.add(CaregiverPatientAssignment(
        patient_id=patient.patient_id, caregiver_user_id=caregiver.user_id,
        assigned_by_user_id=admin.user_id, assignment_role=role,
        unassigned_at=utc_now() if ended else None,
    ))
    db.flush()


@pytest.fixture()
def scope(db_session):
    admin, first, patient, patient_user = make_household(
        db_session, "Alpha", "AAAA-BBBB",
    )
    second = add_household(db_session, admin, "Beta")
    other_admin, foreign, foreign_patient, _ = make_household(
        db_session, "Foreign", "CCCC-DDDD",
    )
    inactive = add_household(
        db_session, admin, "Inactive", household_status=HouseholdStatus.INACTIVE,
    )
    archived = add_household(
        db_session, admin, "Archived", archived_at=utc_now(),
    )
    caregiver = add_caregiver(db_session, "Assigned Caregiver")
    assign(db_session, admin, patient, caregiver)
    second_patient = add_resident(db_session, second, "Second Resident")
    db_session.commit()
    return dict(admin=admin, first=first, second=second, foreign=foreign,
                inactive=inactive, archived=archived, patient=patient,
                patient_user=patient_user, caregiver=caregiver,
                foreign_patient=foreign_patient, second_patient=second_patient,
                other_admin=other_admin)


def web_admin_session(app, admin, household):
    signed = request(app, "POST", "/api/v1/auth/admin/login",
                     json={"email": admin.email, "password": "admin-password"})
    assert signed.status_code == 200
    selected = request(
        app, "POST", "/api/v1/auth/admin/select-household",
        headers={"Authorization": f"Bearer {signed.json()['selection_token']}"},
        json={"household_id": str(household.household_id)},
    )
    assert selected.status_code == 200
    return selected


def test_list_and_switch_two_owned_households(api_app, scope):
    admin, first, second = (scope[key] for key in ("admin", "first", "second"))
    sign_in = web_admin_session(api_app, admin, first)
    assert sign_in.status_code == 200
    original = {"Authorization": f"Bearer {sign_in.json()['access_token']}"}
    listing = request(api_app, "GET", HOUSEHOLDS, headers=original)
    assert listing.status_code == 200
    assert listing.headers["cache-control"] == "no-store"
    assert listing.json() == {
        "active_household_id": str(first.household_id),
        "items": [
            {"household_id": str(first.household_id), "household_name": "Alpha"},
            {"household_id": str(second.household_id), "household_name": "Beta"},
        ],
    }
    assert request(api_app, "GET", roster(second), headers=original).status_code == 403
    before = request(api_app, "GET", roster(first), headers=original).json()
    assert [row["patient_id"] for row in before["items"]] == [str(scope["patient"].patient_id)]
    switched = request(api_app, "POST", SWITCH, headers=original,
                       json={"household_id": str(second.household_id)})
    assert switched.status_code == 200
    assert switched.headers["cache-control"] == "no-store"
    body = switched.json()
    assert body["actor"]["household_id"] == str(second.household_id)
    assert body["actor"]["user_id"] == str(admin.user_id)
    assert body["actor"]["role"] == "CARE_ADMIN"
    assert decode_access_token(body["access_token"], secret=JWT_SECRET)["household_id"] == str(second.household_id)
    new_headers = {"Authorization": f"Bearer {body['access_token']}"}
    assert request(api_app, "GET", roster(first), headers=new_headers).status_code == 403
    assert request(api_app, "GET", roster(second), headers=original).status_code == 403
    assert request(api_app, "GET", HOUSEHOLDS, headers=new_headers).json()["active_household_id"] == str(second.household_id)
    after = request(api_app, "GET", roster(second), headers=new_headers)
    assert after.status_code == 200
    assert [row["patient_id"] for row in after.json()["items"]] == [str(scope["second_patient"].patient_id)]
    # Stateless bearer sessions are scoped, not globally revoked by switching.
    assert request(api_app, "GET", roster(first), headers=original).status_code == 200


@pytest.mark.parametrize("target", ["foreign", "inactive", "archived", "missing"])
def test_switch_and_direct_roster_reject_unauthorized_targets(api_app, scope, target):
    auth = headers(scope["admin"], scope["first"])
    household_id = uuid4() if target == "missing" else scope[target].household_id
    response = request(api_app, "POST", SWITCH, headers=auth,
                       json={"household_id": str(household_id)})
    assert response.status_code == 403
    assert request(api_app, "GET", f"{HOUSEHOLDS}/{household_id}/residents",
                   headers=auth).status_code == 403


@pytest.mark.parametrize("role", ["caregiver", "patient_user"])
def test_wrong_role_cannot_use_administrative_routes(api_app, scope, role):
    auth = headers(scope[role], scope["first"])
    assert request(api_app, "GET", HOUSEHOLDS, headers=auth).status_code == 403
    assert request(api_app, "GET", roster(scope["first"]), headers=auth).status_code == 403
    assert request(api_app, "POST", SWITCH, headers=auth,
                   json={"household_id": str(scope["second"].household_id)}).status_code == 403


@pytest.mark.parametrize("kind", ["none", "invalid", "expired", "disabled"])
def test_admin_routes_require_valid_active_bearer(api_app, db_session, scope, kind):
    admin, first = scope["admin"], scope["first"]
    if kind == "none":
        auth = {"X-Alera-Actor-Id": str(admin.user_id)}
    elif kind == "invalid":
        auth = {"Authorization": "Bearer invalid"}
    elif kind == "expired":
        token, _ = create_access_token(
            user_id=admin.user_id, household_id=first.household_id,
            secret=JWT_SECRET, expires_minutes=1, now=utc_now()-timedelta(minutes=5),
        )
        auth = {"Authorization": f"Bearer {token}"}
    else:
        auth = headers(admin, first)
        admin.account_status = AccountStatus.DISABLED
        db_session.commit()
    assert request(api_app, "GET", HOUSEHOLDS, headers=auth).status_code == 401
    assert request(api_app, "GET", roster(first), headers=auth).status_code == 401
    assert request(api_app, "POST", SWITCH, headers=auth,
                   json={"household_id": str(first.household_id)}).status_code == 401


@pytest.mark.parametrize("change", ["foreign", "inactive", "archived", "ownership", "role"])
def test_stale_or_invalid_admin_scope_is_rechecked(api_app, db_session, scope, change):
    admin, first = scope["admin"], scope["first"]
    auth = headers(admin, scope["foreign"] if change == "foreign" else first)
    if change == "inactive":
        first.household_status = HouseholdStatus.INACTIVE
    elif change == "archived":
        first.archived_at = utc_now()
    elif change == "ownership":
        first.created_by_user_id = scope["other_admin"].user_id
    elif change == "role":
        admin.role = UserRole.CAREGIVER
    db_session.commit()
    assert request(api_app, "GET", HOUSEHOLDS, headers=auth).status_code == 403
    assert request(api_app, "GET", roster(first), headers=auth).status_code == 403
    assert request(api_app, "POST", SWITCH, headers=auth,
                   json={"household_id": str(scope["second"].household_id)}).status_code == 403


def test_roster_pagination_search_archive_and_legacy_conflicts(api_app, db_session, scope):
    admin, first = scope["admin"], scope["first"]
    missing = add_resident(db_session, first, "Aaron Unassigned")
    multiple = add_resident(db_session, first, "B Multiple")
    backup = add_resident(db_session, first, "C Backup")
    disabled = add_resident(db_session, first, "D Disabled")
    cross = add_resident(db_session, first, "E Cross")
    archived = add_resident(db_session, first, "F Archived", archived=True)
    extra = add_caregiver(db_session, "Second Caregiver")
    inactive = add_caregiver(db_session, "Disabled Caregiver", account_status=AccountStatus.DISABLED)
    shared = add_caregiver(db_session, "Cross Household")
    assign(db_session, admin, multiple, scope["caregiver"])
    assign(db_session, admin, multiple, extra)
    assign(db_session, admin, backup, extra, role="BACKUP")
    assign(db_session, admin, disabled, inactive)
    assign(db_session, admin, cross, shared)
    assign(db_session, scope["other_admin"], scope["foreign_patient"], shared)
    assign(db_session, admin, missing, extra, ended=True)
    db_session.commit()
    auth = headers(admin, first)
    response = request(api_app, "GET", roster(first), headers=auth)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["total"] == 6
    # Explicit alphabetic names avoid locale-dependent whitespace collation.
    assert [row["patient_id"] for row in body["items"]] == [
        str(item.patient_id) for item in
        (missing, scope["patient"], multiple, backup, disabled, cross)
    ]
    by_id = {row["patient_id"]: row for row in body["items"]}
    expected = {
        missing.patient_id: ("UNASSIGNED", []),
        multiple.patient_id: ("CONFLICT", ["MULTIPLE_ACTIVE_ASSIGNMENTS"]),
        backup.patient_id: ("CONFLICT", ["NON_PRIMARY_ASSIGNMENT"]),
        disabled.patient_id: ("CONFLICT", ["INELIGIBLE_CAREGIVER"]),
        cross.patient_id: ("CONFLICT", ["CROSS_HOUSEHOLD_ASSIGNMENT"]),
    }
    for patient_id, (status, conflicts) in expected.items():
        row = by_id[str(patient_id)]
        assert row["assignment_status"] == status
        assert row["assignment_conflicts"] == conflicts
        assert row["assigned_caregiver"] is None
    assigned = by_id[str(scope["patient"].patient_id)]
    assert assigned["assignment_status"] == "ASSIGNED"
    assert assigned["assignment_conflicts"] == []
    assert assigned["assigned_caregiver"] == {
        "user_id": str(scope["caregiver"].user_id),
        "full_name": scope["caregiver"].full_name,
    }
    assert set(assigned) == {"patient_id", "full_name", "birthdate", "archived_at",
                             "assigned_caregiver", "assignment_status", "assignment_conflicts"}
    assert str(scope["foreign_patient"].patient_id) not in by_id
    assert str(scope["second_patient"].patient_id) not in by_id
    assert str(archived.patient_id) not in by_id
    page = request(api_app, "GET", roster(first), headers=auth,
                   params={"limit": 1, "offset": 1}).json()
    assert page["total"] == 6 and page["limit"] == 1 and page["offset"] == 1
    # The original patient is named Alpha Patient; case-insensitive ordering.
    assert page["items"][0]["patient_id"] == str(scope["patient"].patient_id)
    search = request(api_app, "GET", roster(first), headers=auth,
                     params={"search": "mUlTiPlE"}).json()
    assert search["total"] == 1 and search["items"][0]["patient_id"] == str(multiple.patient_id)
    assert request(api_app, "GET", roster(first), headers=auth,
                   params={"search": "%"}).json()["total"] == 0
    archived_page = request(api_app, "GET", roster(first), headers=auth,
                            params={"archived": True}).json()
    assert archived_page["total"] == 1
    assert archived_page["items"][0]["patient_id"] == str(archived.patient_id)
    for params in ({"limit": 0}, {"limit": 101}, {"offset": -1}):
        assert request(api_app, "GET", roster(first), headers=auth, params=params).status_code == 422


@pytest.mark.parametrize("method,path,payload", [
    ("GET", "/api/v1/patients", None),
    ("GET", "/api/v1/patients/{patient}", None),
    ("GET", "/api/v1/patients/{patient}/monitoring-devices", None),
    ("GET", "/api/v1/patients/{patient}/caregiver-insights", None),
    ("GET", "/api/v1/alerts", None),
    ("POST", "/api/v1/alerts/{fake}/acknowledge", {}),
    ("POST", "/api/v1/alerts/{fake}/resolve", {}),
    ("GET", "/api/v1/reminders?patient_id={patient}", None),
    ("GET", "/api/v1/reminder-templates?patient_id={patient}", None),
    ("PATCH", "/api/v1/patients/{patient}/monitoring-settings", {"normal_hr_min": 55}),
    ("POST", "/api/v1/patients/{patient}/access-codes", {}),
    ("POST", "/api/v1/patients", {"full_name": "Not allowed"}),
    ("POST", "/api/v1/devices/fcm-token", {"token": "synthetic-token", "platform": "ANDROID"}),
])
def test_admin_cannot_use_legacy_operational_api(api_app, db_session, scope, method, path, payload):
    admin, first = scope["admin"], scope["first"]
    before = db_session.scalar(select(func.count()).select_from(User))
    response = request(api_app, method, path.format(patient=scope["patient"].patient_id, fake=uuid4()),
                       headers=headers(admin, first), **({"json": payload} if payload is not None else {}))
    assert response.status_code == 403
    assert db_session.scalar(select(func.count()).select_from(User)) == before
    db_session.refresh(scope["patient"])
    assert scope["patient"].normal_hr_min == 60


def test_header_only_assignment_cannot_bypass_admin_permission(api_app, scope):
    response = request(
        api_app, "POST",
        f"/api/v1/households/{scope['first'].household_id}/caregiver-assignments",
        headers={"X-Alera-Actor-Id": str(scope["admin"].user_id)},
        json={"patient_id": str(scope["patient"].patient_id),
              "caregiver_user_id": str(scope["caregiver"].user_id)},
    )
    assert response.status_code == 403


def test_mobile_caregiver_and_patient_contracts_unchanged(api_app, scope):
    auth = headers(scope["caregiver"], scope["first"])
    listing = request(api_app, "GET", "/api/v1/patients", headers=auth)
    assert listing.status_code == 200
    assert [row["patient_id"] for row in listing.json()["items"]] == [str(scope["patient"].patient_id)]
    assert "current_summary" in listing.json()["items"][0]
    detail = request(api_app, "GET", f"/api/v1/patients/{scope['patient'].patient_id}", headers=auth)
    assert detail.status_code == 200 and "patient_access" in detail.json()
    patient_history = request(api_app, "GET", "/api/v1/health-events/history",
                              headers=headers(scope["patient_user"], scope["first"]),
                              params={"metric_type": "HEART_RATE"})
    assert patient_history.status_code == 200
    assert patient_history.json()["items"] == []


def test_legacy_admin_only_household_requires_separate_operational_identity(api_app, db_session):
    """A synthetic cutover illustrates access loss, not a production migration."""
    admin, household, patient, _ = make_household(
        db_session, "Legacy", "EEEE-FFFF",
    )
    legacy = CaregiverPatientAssignment(
        caregiver_user_id=admin.user_id, patient_id=patient.patient_id,
        assigned_by_user_id=admin.user_id,
    )
    db_session.add(legacy)
    db_session.commit()
    old_auth = headers(admin, household)
    response = web_admin_session(api_app, admin, household)
    assert response.status_code == 200
    assert response.json()["actor"]["role"] == "CARE_ADMIN"
    new_auth = {"Authorization": f"Bearer {response.json()['access_token']}"}
    for auth in (old_auth, new_auth):
        assert request(api_app, "GET", "/api/v1/patients", headers=auth).status_code == 403
        assert request(api_app, "GET", "/api/v1/alerts", headers=auth).status_code == 403
        assert request(api_app, "GET", HOUSEHOLDS, headers=auth).status_code == 200
        listing = request(api_app, "GET", roster(household), headers=auth)
        assert listing.status_code == 200
        row = listing.json()["items"][0]
        assert row["patient_id"] == str(patient.patient_id)
        assert row["assignment_status"] == "CONFLICT"
        assert row["assignment_conflicts"] == ["INELIGIBLE_CAREGIVER"]
        assert row["assigned_caregiver"] is None

    # Explicit synthetic provisioning; never mutate the owner's role or assume
    # legacy ownership is operational assignment. No production cutover code.
    caregiver = add_caregiver(
        db_session, "Operational caregiver", email="synthetic-care@example.invalid",
        password_hash=hash_password("synthetic-care-password"),
    )
    assert login(api_app, household.household_code, caregiver.email,
                 "synthetic-care-password").status_code == 401
    legacy.unassigned_at = utc_now()
    assign(db_session, admin, patient, caregiver)
    db_session.commit()
    sign_in = login(api_app, household.household_code, caregiver.email,
                    "synthetic-care-password")
    assert sign_in.status_code == 200
    assert sign_in.json()["actor"]["role"] == "CAREGIVER"
    auth = {"Authorization": f"Bearer {sign_in.json()['access_token']}"}
    patients = request(api_app, "GET", "/api/v1/patients", headers=auth)
    assert patients.status_code == 200
    assert [row["patient_id"] for row in patients.json()["items"]] == [str(patient.patient_id)]
    assert request(api_app, "GET", HOUSEHOLDS, headers=auth).status_code == 403
    assert request(api_app, "GET", "/api/v1/patients", headers=old_auth).status_code == 403
    listing = request(api_app, "GET", roster(household), headers=new_auth).json()
    assert listing["items"][0]["assignment_status"] == "ASSIGNED"
    assert listing["items"][0]["assigned_caregiver"]["user_id"] == str(caregiver.user_id)
    assert db_session.get(User, admin.user_id).role is UserRole.CARE_ADMIN


def test_overview_summary_only_owned_active_households(api_app, scope):
    signed = request(api_app, "POST", "/api/v1/auth/admin/login",
                     json={"email": scope["admin"].email, "password": "admin-password"})
    assert signed.status_code == 200
    selection = {"Authorization": f"Bearer {signed.json()['selection_token']}"}
    response = request(api_app, "GET", "/api/v1/admin/overview/summary", headers=selection)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    rows = {row["household_id"]: row for row in response.json()["households"]}
    assert set(rows) == {str(scope["first"].household_id), str(scope["second"].household_id)}
    assert rows[str(scope["first"].household_id)]["assigned"] == 1
    assert rows[str(scope["second"].household_id)]["unassigned"] == 1


def test_overview_rejects_household_tokens_and_missing_credentials(api_app, scope):
    selected = web_admin_session(api_app, scope["admin"], scope["first"])
    endpoint = "/api/v1/admin/overview/summary"
    assert request(api_app, "GET", endpoint).status_code in (401, 403)
    assert request(api_app, "GET", endpoint, headers={
        "Authorization": f"Bearer {selected.json()['access_token']}"
    }).status_code in (401, 403)


def test_care_activity_is_scoped_and_requires_selection(api_app, scope):
    signed = request(api_app, "POST", "/api/v1/auth/admin/login",
                     json={"email": scope["admin"].email, "password": "admin-password"})
    endpoint = "/api/v1/admin/overview/care-activity"
    assert request(api_app, "GET", endpoint).status_code in (401, 403)
    response = request(api_app, "GET", endpoint, headers={
        "Authorization": f"Bearer {signed.json()['selection_token']}"
    })
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    days = response.json()["days"]
    assert len(days) == 7
    assert all(row["alerts"] == row["acknowledgments"] == row["resolutions"] == 0 for row in days)
    selected = web_admin_session(api_app, scope["admin"], scope["first"])
    assert request(api_app, "GET", endpoint, headers={
        "Authorization": f"Bearer {selected.json()['access_token']}"
    }).status_code in (401, 403)


def test_dashboard_metrics_require_admin_selection(api_app, scope):
    endpoint = "/api/v1/admin/overview/metrics"
    assert request(api_app, "GET", endpoint).status_code in (401, 403)
    signed = request(api_app, "POST", "/api/v1/auth/admin/login",
                     json={"email": scope["admin"].email, "password": "admin-password"})
    response = request(api_app, "GET", endpoint, headers={
        "Authorization": f"Bearer {signed.json()['selection_token']}"
    })
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert len(data["vitals"]) == 7
    assert all(day["heart_rate"] is None and day["spo2"] is None for day in data["vitals"])
    assert data["urgent_alerts"] == 0
    selected = web_admin_session(api_app, scope["admin"], scope["first"])
    assert request(api_app, "GET", endpoint, headers={
        "Authorization": f"Bearer {selected.json()['access_token']}"
    }).status_code in (401, 403)


def test_care_analytics_scopes_counts_and_first_caregiver_response(api_app, db_session, scope, monkeypatch):
    from app.alerts.model import Alert
    from app.alert_actions.model import AlertAction, AlertActionType
    from app.event_evaluations.model import ConditionKey, EvaluationSeverity

    now = utc_now().replace(hour=12, minute=0, second=0, microsecond=0)
    monkeypatch.setattr("app.admin.overview_router.utc_now", lambda: now)
    for patient, delay in ((scope["patient"], 30), (scope["foreign_patient"], 300)):
        alert = Alert(patient_id=patient.patient_id, condition_key=ConditionKey.HR_HIGH,
                      severity=EvaluationSeverity.CRITICAL, detected_at=now - timedelta(minutes=10),
                      confirmed_at=now - timedelta(minutes=9))
        db_session.add(alert)
        db_session.flush()
        for seconds in (delay, delay + 10):
            db_session.add(AlertAction(alert_id=alert.alert_id,
                performed_by_user_id=scope["caregiver"].user_id,
                action_type=AlertActionType.ACKNOWLEDGE,
                performed_at=alert.detected_at + timedelta(seconds=seconds)))
    db_session.commit()
    signed = request(api_app, "POST", "/api/v1/auth/admin/login",
                     json={"email": scope["admin"].email, "password": "admin-password"})
    auth = {"Authorization": f"Bearer {signed.json()['selection_token']}"}
    endpoint = "/api/v1/admin/overview/care-analytics/"
    assert request(api_app, "GET", endpoint + "7").status_code in (401, 403)
    selected = web_admin_session(api_app, scope["admin"], scope["first"])
    assert request(api_app, "GET", endpoint + "7", headers={
        "Authorization": f"Bearer {selected.json()['access_token']}"
    }).status_code in (401, 403)
    assert request(api_app, "GET", endpoint + "8", headers=auth).status_code == 422
    for window in (1, 7, 30, 90):
        response = request(api_app, "GET", endpoint + str(window), headers=auth)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        data = response.json()
        assert len(data["days"]) == window
        assert data["open_alerts"]["CRITICAL"] == 1
        assert sum(d["alerts"] for d in data["days"]) == 1
        assert sum(d["acknowledgments"] for d in data["days"]) == 2
        assert [d["median_ack_seconds"] for d in data["days"] if d["median_ack_seconds"] is not None] == [30.0]
