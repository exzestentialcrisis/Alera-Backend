from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.admin.caregiver_service import resend_managed_credentials
from app.auth.caregiver_setup import complete_setup
from app.auth.errors import AuthenticationError
from app.auth.security import create_access_token, verify_password
from app.core.config import Settings
from app.core.time import utc_now
from app.household_access.errors import AccessConflictError
from app.household_access.model import ManagedCaregiverMembership
from app.household_access.service import create_assignment
from app.households.model import Household
from app.notifications.onboarding_email import get_onboarding_email_transport
from app.users.model import AccountStatus, User
from tests.integration.test_admin_dashboard_m1a import scope
from tests.integration.test_caregiver_auth import JWT_SECRET, api_app, login, request
from tests.integration.test_patient_creation import headers

pytestmark = pytest.mark.integration
SETUP = "/api/v1/auth/caregiver/setup"
SESSION = "/api/v1/auth/caregiver/session"
INPUT = {"full_name": "Fictional Staff", "email": "managed@example.invalid", "phone_number": "09123456789"}
NEW = "a-new-fictional-password"
SETTINGS = Settings(environment="testing", alera_jwt_secret=JWT_SECRET, alera_jwt_access_token_minutes=30)


class FakeEmail:
    def __init__(self):
        self.messages = []
        self.fail = False

    def send_temporary_credentials(self, *, email, household_code, temporary_password):
        self.messages.append((email, household_code, temporary_password))
        if self.fail:
            raise RuntimeError("synthetic transport failure")


@pytest.fixture()
def transport(api_app):
    fake = FakeEmail()
    api_app.dependency_overrides[get_onboarding_email_transport] = lambda: fake
    return fake


@pytest.fixture()
def institutional(db_session, scope):
    scope["first"].household_type = "INSTITUTIONAL"
    scope["second"].household_type = "INSTITUTIONAL"
    db_session.commit()
    return scope


def path(household):
    return f"/api/v1/admin/households/{household.household_id}/caregivers"


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def create(app, scope, **changes):
    return request(app, "POST", path(scope["first"]), headers=headers(scope["admin"], scope["first"]),
                   json={**INPUT, **changes})


def resend(app, scope, row):
    return request(app, "POST", path(scope["first"]) + "/" + row["user_id"] + "/resend",
                   headers=headers(scope["admin"], scope["first"]),
                   json={"credential_revision": row["credential_revision"]})


def setup(app, token, password=NEW, confirm=NEW):
    return request(app, "POST", SETUP, headers=auth(token),
                   json={"new_password": password, "confirm_password": confirm})


def pending(app, scope, transport):
    created = create(app, scope)
    assert created.status_code == 201, created.text
    row = created.json()
    temporary = transport.messages[-1][2]
    result = login(app, scope["first"].household_code, row["email"], temporary)
    assert result.status_code == 200
    return row, temporary, result.json()["bootstrap_token"]


def test_migration_defaults_and_legacy_roster(api_app, db_session, scope):
    assert scope["first"].household_type is None
    assert db_session.scalar(select(func.count()).select_from(ManagedCaregiverMembership)) == 0
    listing = request(api_app, "GET", path(scope["first"]), headers=headers(scope["admin"], scope["first"]))
    assert listing.status_code == 200
    body = listing.json()
    assert body["household_type"] is None
    assert body["total"] == 1
    assert body["items"][0]["managed"] is False
    assert body["items"][0]["assigned_residents"][0]["patient_id"] == str(scope["patient"].patient_id)


@pytest.mark.parametrize("household_type", [None, "PERSONAL"])
def test_requires_explicit_institutional_type(api_app, db_session, scope, transport, household_type):
    scope["first"].household_type = household_type
    db_session.commit()
    assert create(api_app, scope).status_code == 403
    assert not transport.messages


def test_admin_scope_and_duplicate_identity(api_app, db_session, institutional, transport):
    s = institutional
    h = headers(s["admin"], s["first"])
    assert request(api_app, "GET", path(s["second"]), headers=h).status_code == 403
    assert request(api_app, "POST", path(s["foreign"]), headers=h, json=INPUT).status_code == 403
    assert request(api_app, "POST", path(s["first"]), headers=headers(s["caregiver"], s["first"]), json=INPUT).status_code == 403
    assert request(api_app, "POST", path(s["first"]), headers=headers(s["patient_user"], s["first"]), json=INPUT).status_code == 403
    r = create(api_app, s, email="MANAGED@EXAMPLE.INVALID")
    assert r.status_code == 201
    row = r.json()
    assert row["email"] == INPUT["email"]
    assert row["status"] == "PENDING_SETUP"
    assert row["assigned_residents"] == []
    assert row["delivery_status"] == "SENT"
    assert r.headers["cache-control"] == "no-store"
    assert len(transport.messages) == 1
    user = db_session.get(User, UUID(row["user_id"]))
    assert user.account_status is AccountStatus.INACTIVE
    temporary = transport.messages[0][2]
    assert user.password_hash != temporary and verify_password(temporary, user.password_hash)
    assert temporary not in r.text and "password" not in row
    assert create(api_app, s).status_code == 409
    assert request(api_app, "POST", path(s["second"]), headers=headers(s["admin"], s["second"]), json=INPUT).status_code == 409
    assert request(api_app, "GET", path(s["second"]) + "/" + row["user_id"], headers=headers(s["admin"], s["second"])).status_code == 404
    listing = request(api_app, "GET", path(s["first"]), headers=h, params={"search": "fictional", "limit": 1}).json()
    assert listing["total"] == 1 and listing["items"] == [row]
    assert request(api_app, "GET", path(s["first"]) + "/" + row["user_id"], headers=h).json() == row


def test_missing_transport_no_mutation(api_app, db_session, institutional):
    count = db_session.scalar(select(func.count()).select_from(User))
    assert create(api_app, institutional).status_code == 503
    assert db_session.scalar(select(func.count()).select_from(User)) == count


def test_failed_delivery_recovery_and_replacement(api_app, db_session, institutional, transport):
    s = institutional
    transport.fail = True
    created = create(api_app, s)
    assert created.status_code == 201
    failed = created.json()
    assert failed["delivery_status"] == "FAILED"
    old = transport.messages[-1][2]
    assert login(api_app, s["first"].household_code, failed["email"], old).status_code == 401
    transport.fail = False
    renewed = resend(api_app, s, failed)
    assert renewed.status_code == 200
    row = renewed.json()
    assert row["delivery_status"] == "SENT"
    assert row["credential_revision"] != failed["credential_revision"]
    assert resend(api_app, s, failed).status_code == 409
    temp = transport.messages[-1][2]
    assert login(api_app, s["first"].household_code, row["email"], old).status_code == 401
    boot = login(api_app, s["first"].household_code, row["email"], temp).json()["bootstrap_token"]
    transport.fail = True
    replaced = resend(api_app, s, row)
    assert replaced.status_code == 200 and replaced.json()["delivery_status"] == "FAILED"
    assert setup(api_app, boot).status_code == 401
    assert login(api_app, s["first"].household_code, row["email"], temp).status_code == 401
    assert login(api_app, s["first"].household_code, row["email"], transport.messages[-1][2]).status_code == 401


def test_bootstrap_cannot_access_operations_and_setup_unlocks_empty_dashboard(api_app, db_session, institutional, transport):
    s = institutional
    row, temp, boot = pending(api_app, s, transport)
    caregiver = db_session.get(User, UUID(row["user_id"]))
    body = login(api_app, s["first"].household_code, row["email"], temp).json()
    assert body["setup_required"] is True and "access_token" not in body
    assert body["email"] == row["email"] and body["phone_number"] == row["phone_number"]
    assert login(api_app, s["second"].household_code, row["email"], temp).status_code == 401
    pid = s["patient"].patient_id
    for url in ["/_test/current-actor", SESSION, "/api/v1/patients",
                f"/api/v1/patients/{pid}/monitoring-devices", "/api/v1/alerts",
                "/api/v1/admin/households", path(s["first"]),
                f"/api/v1/reminder-templates?patient_id={pid}&limit=1"]:
        assert request(api_app, "GET", url, headers=auth(boot)).status_code == 401, url
        assert request(api_app, "GET", url, headers=headers(caregiver, s["first"])).status_code == 401, url
    assert request(api_app, "POST", "/api/v1/devices/fcm-token", headers=auth(boot),
                   json={"token": "synthetic-device", "platform": "ANDROID"}).status_code == 401
    assert request(api_app, "POST", "/api/v1/patients", headers=auth(boot), json={"full_name": "Blocked"}).status_code == 401
    with pytest.raises(AccessConflictError):
        create_assignment(db_session, s["first"].household_id, caregiver.user_id, pid, s["admin"])
    db_session.rollback()
    assert setup(api_app, boot, NEW, "different-password").status_code == 422
    assert setup(api_app, boot, temp, temp).status_code == 422
    assert setup(api_app, boot, "short", "short").status_code == 422
    assert setup(api_app, boot).json() == {"status": "SETUP_COMPLETE", "login_required": True}
    assert setup(api_app, boot).status_code == 401
    assert login(api_app, s["first"].household_code, row["email"], temp).status_code == 401
    normal = login(api_app, s["first"].household_code, row["email"], NEW)
    assert normal.status_code == 200 and "access_token" in normal.json() and "bootstrap_token" not in normal.json()
    token = auth(normal.json()["access_token"])
    assert request(api_app, "GET", SESSION, headers=token).status_code == 200
    assert request(api_app, "GET", "/api/v1/patients", headers=token).json()["items"] == []
    assert request(api_app, "POST", "/api/v1/devices/fcm-token", headers=token,
                   json={"token": "synthetic-device", "platform": "ANDROID"}).status_code == 200
    assert resend(api_app, s, row).status_code == 409
    assert request(api_app, "GET", "/api/v1/patients", headers=headers(caregiver, s["second"])).status_code == 401
    created = request(api_app, "POST", "/api/v1/patients", headers=token, json={"full_name": "New Fictional Resident"})
    assert created.status_code == 201
    assert created.json()["assignment"]["caregiver_user_id"] == row["user_id"]
    assert request(api_app, "GET", "/api/v1/patients", headers=token).json()["total"] == 1
    detail = request(api_app, "GET", path(s["first"]) + "/" + row["user_id"], headers=headers(s["admin"], s["first"])).json()
    assert detail["status"] == "ACTIVE" and detail["credential_revision"] is None
    assert detail["assigned_residents"] == [{"patient_id": created.json()["patient_id"], "full_name": "New Fictional Resident"}]


@pytest.mark.parametrize("state", ["disabled_user", "disabled_member", "unknown_household"])
def test_pending_and_active_eligibility_rechecked(api_app, db_session, institutional, transport, state):
    s = institutional
    row, temp, boot = pending(api_app, s, transport)
    user = db_session.get(User, UUID(row["user_id"]))
    member = db_session.get(ManagedCaregiverMembership, user.user_id)
    if state == "disabled_user":
        user.account_status = AccountStatus.DISABLED
    elif state == "disabled_member":
        member.active = False
    else:
        s["first"].household_type = None
    db_session.commit()
    assert setup(api_app, boot).status_code == 401
    assert login(api_app, s["first"].household_code, row["email"], temp).status_code == 401
    assert request(api_app, "GET", SESSION, headers=headers(user, s["first"])).status_code == 401


def test_expiry_tamper_and_rate_limit(api_app, db_session, institutional, transport):
    s = institutional
    row, temp, boot = pending(api_app, s, transport)
    from app.auth.caregiver_setup import _key
    member = db_session.get(ManagedCaregiverMembership, UUID(row["user_id"]))
    signed, _ = create_access_token(user_id=member.user_id, household_id=member.household_id,
        secret=_key(JWT_SECRET, member.credential_revision), expires_minutes=30,
        now=utc_now() - timedelta(minutes=31))
    assert setup(api_app, f"{member.credential_revision}.{signed}").status_code == 401
    prefix, signature = boot.rsplit(".", 1)
    tampered = prefix + "." + ("A" if signature[0] != "A" else "B") + signature[1:]
    assert setup(api_app, tampered).status_code == 401
    for _ in range(5):
        assert login(api_app, s["first"].household_code, row["email"], "wrong").status_code == 401
    assert login(api_app, s["first"].household_code, row["email"], temp).status_code == 401
    db_session.refresh(member)
    member.blocked_until = utc_now() - timedelta(seconds=1)
    db_session.commit()
    assert login(api_app, s["first"].household_code, row["email"], temp).status_code == 200


def test_concurrent_setup_only_one_wins(api_app, db_session, integration_engine, institutional, transport):
    row, _, boot = pending(api_app, institutional, transport)
    db_session.rollback()
    gate = Barrier(2)
    def attempt():
        with Session(integration_engine) as db:
            gate.wait(timeout=10)
            try:
                complete_setup(db, boot, NEW, SETTINGS)
                return "completed"
            except AuthenticationError:
                db.rollback()
                return "denied"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert sorted(results) == ["completed", "denied"]
    assert login(api_app, institutional["first"].household_code, row["email"], NEW).status_code == 200


def test_concurrent_resend_same_revision_only_one_sends(api_app, db_session, integration_engine, institutional, transport):
    row, _, boot = pending(api_app, institutional, transport)
    household_id = institutional["first"].household_id
    db_session.rollback()
    gate = Barrier(2)
    def attempt():
        with Session(integration_engine) as db:
            household = db.get(Household, household_id)
            gate.wait(timeout=10)
            try:
                resend_managed_credentials(db, household, UUID(row["user_id"]), UUID(row["credential_revision"]), transport)
                return 200
            except HTTPException as exc:
                db.rollback()
                return exc.status_code
    before = len(transport.messages)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert sorted(results) == [200, 409]
    assert len(transport.messages) == before + 1
    assert setup(api_app, boot).status_code == 401


@pytest.mark.parametrize("change", ["disabled_user", "disabled_membership", "unknown_type", "foreign_assignment"])
def test_completed_managed_session_loses_access_on_eligibility_change(api_app, db_session, institutional, transport, change):
    s = institutional
    row, _, boot = pending(api_app, s, transport)
    assert setup(api_app, boot).status_code == 200
    signed = login(api_app, s["first"].household_code, row["email"], NEW)
    assert signed.status_code == 200
    token = auth(signed.json()["access_token"])
    user = db_session.get(User, UUID(row["user_id"]))
    member = db_session.get(ManagedCaregiverMembership, user.user_id)
    assert request(api_app, "GET", SESSION, headers=token).status_code == 200
    if change == "disabled_user":
        user.account_status = AccountStatus.DISABLED
    elif change == "disabled_membership":
        member.active = False
    elif change == "unknown_type":
        s["first"].household_type = None
    else:
        from app.household_access.model import CaregiverPatientAssignment
        db_session.add(CaregiverPatientAssignment(
            caregiver_user_id=user.user_id, patient_id=s["second_patient"].patient_id,
            assigned_by_user_id=s["admin"].user_id,
        ))
    db_session.commit()
    assert login(api_app, s["first"].household_code, row["email"], NEW).status_code == 401
    assert request(api_app, "GET", SESSION, headers=token).status_code == 401
    assert request(api_app, "GET", "/api/v1/patients", headers=token).status_code == 401


def test_concurrent_setup_and_resend_cannot_both_succeed(api_app, db_session, integration_engine, institutional, transport):
    row, _, boot = pending(api_app, institutional, transport)
    household_id = institutional["first"].household_id
    db_session.rollback()
    gate = Barrier(2)
    def finish():
        with Session(integration_engine) as db:
            gate.wait(timeout=10)
            try:
                complete_setup(db, boot, NEW, SETTINGS)
                return 200
            except AuthenticationError:
                db.rollback()
                return 401
    def replace():
        with Session(integration_engine) as db:
            household = db.get(Household, household_id)
            gate.wait(timeout=10)
            try:
                resend_managed_credentials(db, household, UUID(row["user_id"]), UUID(row["credential_revision"]), transport)
                return 200
            except HTTPException as exc:
                db.rollback()
                return exc.status_code
    before = len(transport.messages)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(finish), pool.submit(replace)
        result = (a.result(), b.result())
    assert result in [(200, 409), (401, 200)]
    assert len(transport.messages) == before + (result[1] == 200)
    assert setup(api_app, boot).status_code == 401


def test_legacy_session_proof_retains_assignment_requirement(api_app, db_session, scope):
    s = scope
    caregiver = s["caregiver"]
    token = headers(caregiver, s["first"])
    assert request(api_app, "GET", SESSION, headers=token).status_code == 200
    assert request(api_app, "GET", SESSION, headers=headers(caregiver, s["second"])).status_code == 403
    assert request(api_app, "GET", SESSION, headers=headers(s["admin"], s["first"])).status_code == 403
    assert request(api_app, "GET", SESSION, headers=headers(s["patient_user"], s["first"])).status_code == 403
    from app.household_access.model import CaregiverPatientAssignment
    assignment = db_session.scalar(select(CaregiverPatientAssignment).where(
        CaregiverPatientAssignment.caregiver_user_id == caregiver.user_id))
    assignment.unassigned_at = utc_now()
    db_session.commit()
    assert request(api_app, "GET", SESSION, headers=token).status_code == 403
