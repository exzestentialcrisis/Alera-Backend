from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from queue import Queue
from threading import Barrier
from time import monotonic, sleep
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session

from app.admin.assignment_schema import CaregiverDeactivation, ResidentTransfer
from app.admin.assignment_service import deactivate_caregiver, transfer_resident
from app.admin.dependencies import AdminContext
from app.alert_actions.model import AlertAction, AlertActionType
from app.alerts.model import Alert, AlertStatus
from app.auth.caregiver_setup import complete_setup
from app.auth.errors import AuthenticationError
from app.core.time import utc_now
from app.devices.model import CaregiverPushDevice
from app.event_evaluations.model import ConditionKey, EvaluationSeverity
from app.health_events.model import HealthEvent, MetricType, ValidationStatus
from app.help_requests import notification_service as help_delivery
from app.help_requests.model import HelpRequest, HelpRequestStatus
from app.household_access.errors import AccessConflictError, AccessForbiddenError
from app.household_access.model import CaregiverPatientAssignment as Assignment
from app.household_access.model import ManagedCaregiverMembership, PatientAccessCode
from app.household_access.service import create_assignment, unassign
from app.households.model import Household
from app.monitoring_devices.model import MonitoringDevice, MonitoringDeviceType, DeviceConnectionStatus
from app.notifications import service as alert_delivery
from app.patients.errors import PatientNotFoundError
from app.patients.model import ElderlyPatient
from app.patients.schema import PatientCreate
from app.patients.service import archive_patient, create_patient
from app.reminders import notification_service as reminder_delivery
from app.reminders.enums import ReminderCategory, ReminderNotificationChannel, ReminderOccurrenceStatus
from app.reminders.model import ReminderOccurrence, ReminderTemplate
from app.users.model import AccountStatus, User, UserRole
from tests.integration.test_admin_dashboard_m1a import add_caregiver, add_resident, assign, scope
from tests.integration.test_caregiver_auth import api_app, login, request
from tests.integration.test_managed_caregiver_onboarding import (
    institutional, transport, pending, setup, resend, NEW, SETTINGS,
)
from tests.integration.test_patient_creation import headers

pytestmark = pytest.mark.integration


def managed(db, household, *, status=AccountStatus.ACTIVE):
    user = add_caregiver(db, "Fictional managed caregiver", account_status=status)
    member = ManagedCaregiverMembership(
        user_id=user.user_id, household_id=household.household_id,
        setup_completed_at=utc_now() if status is AccountStatus.ACTIVE else None,
        active=status is not AccountStatus.DISABLED,
        delivery_status="SENT",
    )
    db.add(member)
    db.commit()
    return user


def active(db, patient_id):
    return db.scalars(select(Assignment).where(
        Assignment.patient_id == patient_id, Assignment.unassigned_at.is_(None),
    ).execution_options(populate_existing=True)).all()


def root(s):
    return f"/api/v1/admin/households/{s['first'].household_id}"


def resident(s, patient=None):
    return root(s) + f"/residents/{(patient or s['patient']).patient_id}"


def transfer_body(previous, target, **changes):
    return {"expected_current_assignment_id": str(previous.assignment_id),
            "incoming_caregiver_user_id": str(target.user_id), "confirmed": True,
            **changes}


def transfer_http(app, s, previous, target, **changes):
    return request(app, "POST", resident(s) + "/transfer",
                   headers=headers(s["admin"], s["first"]),
                   json=transfer_body(previous, target, **changes))


def deactivate_http(app, s, target_id, **changes):
    return request(app, "POST", root(s) + f"/caregivers/{target_id}/deactivate",
                   headers=headers(s["admin"], s["first"]),
                   json={"expected_status": "ACTIVE", "confirmed": True, **changes})


def conflict(response, code):
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == code


def test_transfer_history_preservation_and_caregiver_access(api_app, db_session, institutional, monkeypatch):
    s = institutional
    db = db_session
    p, outgoing = s["patient"], s["caregiver"]
    target = managed(db, s["first"])
    previous = active(db, p.patient_id)[0]
    original_assigned_at = previous.assigned_at
    previous.relationship_label = "Staff"
    p.nickname = "Fictional resident"
    p.normal_hr_min = 55
    now = utc_now()
    code = PatientAccessCode(patient_id=p.patient_id, code_hash="synthetic-test-hash",
                             created_by_user_id=outgoing.user_id, expires_at=now + timedelta(hours=1))
    device = MonitoringDevice(patient_id=p.patient_id, device_type=MonitoringDeviceType.WATCH,
                              connection_status=DeviceConnectionStatus.CONNECTED, battery_percent=73)
    event = HealthEvent(patient_id=p.patient_id, metric_type=MetricType.HEART_RATE,
                        numeric_value=110, metric_unit="bpm", recorded_at=now,
                        validation_status=ValidationStatus.VALID_REALTIME)
    alert = Alert(patient_id=p.patient_id, condition_key=ConditionKey.HR_HIGH,
                  severity=EvaluationSeverity.WARNING, status=AlertStatus.ACKNOWLEDGED,
                  detected_at=now, confirmed_at=now)
    template = ReminderTemplate(patient_id=p.patient_id, created_by_user_id=outgoing.user_id,
                                title="Fictional reminder", category=ReminderCategory.OTHER,
                                start_date=now.date(), start_time=now.time(),
                                timezone="Asia/Manila", notification_channels=ReminderNotificationChannel.PUSH)
    help_request = HelpRequest(patient_id=p.patient_id, client_action_id=uuid4(),
                               message="Synthetic request", status=HelpRequestStatus.PENDING)
    db.add_all([code, device, event, alert, template, help_request])
    db.flush()
    action = AlertAction(alert_id=alert.alert_id, performed_by_user_id=outgoing.user_id,
                         action_type=AlertActionType.ACKNOWLEDGE,
                         previous_status=AlertStatus.ACTIVE, new_status=AlertStatus.ACKNOWLEDGED)
    occurrence = ReminderOccurrence(reminder_template_id=template.reminder_template_id,
                                    scheduled_at=now, due_at=now + timedelta(minutes=15),
                                    status=ReminderOccurrenceStatus.MISSED)
    db.add_all([action, occurrence,
        CaregiverPushDevice(user_id=outgoing.user_id, fcm_token="synthetic-old", platform="ANDROID"),
        CaregiverPushDevice(user_id=target.user_id, fcm_token="synthetic-new", platform="ANDROID")])
    # Another same-household resident remains accessible to the outgoing caregiver.
    other = add_resident(db, s["first"], "Other resident")
    assign(db, s["admin"], other, outgoing)
    db.commit()
    old_auth, new_auth = headers(outgoing, s["first"]), headers(target, s["first"])
    patient_path = f"/api/v1/patients/{p.patient_id}"
    alert_path = f"/api/v1/alerts/{alert.alert_id}"
    reminder_path = f"/api/v1/reminder-templates/{template.reminder_template_id}"
    for url in (patient_path, alert_path, reminder_path):
        assert request(api_app, "GET", url, headers=old_auth).status_code == 200
        assert request(api_app, "GET", url, headers=new_auth).status_code in (403, 404)
    admin_auth = headers(s["admin"], s["first"])
    initial = request(api_app, "GET", resident(s) + "/assignment-history", headers=admin_auth)
    assert initial.status_code == 200 and initial.headers["cache-control"] == "no-store"
    assert initial.json()["current_assignment"]["assignment_id"] == str(previous.assignment_id)
    assert initial.json()["transfers"] == []
    result = transfer_http(api_app, s, previous, target, reason="  Shift reassignment  ")
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    body = result.json()
    assert body["previous_assignment_id"] == str(previous.assignment_id)
    assert body["incoming_caregiver"]["user_id"] == str(target.user_id)
    assert body["outgoing_caregiver"]["user_id"] == str(outgoing.user_id)
    assert body["initiated_by"]["user_id"] == str(s["admin"].user_id)
    assert body["reason"] == "Shift reassignment"
    current = active(db, p.patient_id)
    assert len(current) == 1 and current[0].caregiver_user_id == target.user_id
    db.refresh(previous)
    assert previous.unassigned_at == current[0].assigned_at
    assert previous.assigned_at == original_assigned_at and previous.relationship_label == "Staff"
    assert current[0].previous_assignment_id == previous.assignment_id
    assert current[0].relationship_label is None
    for row in (p, code, device, event, alert, action, template, occurrence, help_request):
        db.refresh(row)
    assert p.nickname == "Fictional resident" and p.normal_hr_min == 55
    assert p.user_id == s["patient_user"].user_id
    assert code.revoked_at is None and code.used_at is None and code.created_by_user_id == outgoing.user_id
    assert device.connection_status is DeviceConnectionStatus.CONNECTED and device.battery_percent == 73
    assert event.patient_id == p.patient_id and event.numeric_value == 110
    assert alert.status is AlertStatus.ACKNOWLEDGED and action.performed_by_user_id == outgoing.user_id
    assert template.created_by_user_id == outgoing.user_id and occurrence.status is ReminderOccurrenceStatus.MISSED
    assert help_request.status is HelpRequestStatus.PENDING
    for url in (patient_path, alert_path, reminder_path):
        assert request(api_app, "GET", url, headers=old_auth).status_code in (403, 404)
        assert request(api_app, "GET", url, headers=new_auth).status_code == 200
    assert request(api_app, "GET", f"/api/v1/patients/{other.patient_id}", headers=old_auth).status_code == 200
    assert request(api_app, "POST", patient_path + "/access-codes", headers=old_auth, json={}).status_code in (403, 404)
    history = request(api_app, "GET", resident(s) + "/assignment-history", headers=admin_auth).json()
    assert history["transfers"] == [body]
    assert history["current_assignment"]["assignment_id"] == body["assignment_id"]

    # Exercise the actual recipient-selection paths with synthetic transports.
    sender = Mock(configured=True)
    sender.send.return_value = False
    sender.send_reminder.return_value = False
    sender.send_help_request.return_value = False
    for module in (alert_delivery, reminder_delivery, help_delivery):
        monkeypatch.setattr(module, "FCMSender", lambda settings: sender)
    monkeypatch.setattr(alert_delivery, "SemaphoreSMSSender", lambda settings: Mock(configured=False))
    db.commit()
    alert_delivery.deliver_alert_notifications(db.get_bind(), [(alert.alert_id, True)])
    reminder_delivery.deliver_missed_reminder_notifications(db.get_bind(), [occurrence.reminder_occurrence_id])
    help_delivery.deliver_help_request_notifications(db.get_bind(), [(help_request.help_request_id, "CREATED")])
    for method in (sender.send, sender.send_reminder, sender.send_help_request):
        method.assert_called_once()
        assert method.call_args.args[0] == "synthetic-new"

    conflict(transfer_http(api_app, s, previous, target), "STALE_ASSIGNMENT")
    assert len(active(db, p.patient_id)) == 1


@pytest.mark.parametrize("kind", ["pending", "disabled", "legacy", "foreign", "missing", "same"])
def test_ineligible_targets_leave_assignment_unchanged(api_app, db_session, institutional, kind):
    s = institutional
    previous = active(db_session, s["patient"].patient_id)[0]
    if kind == "same":
        target = s["caregiver"]
    elif kind == "legacy":
        target = add_caregiver(db_session, "Other legacy")
        assign(db_session, s["admin"], add_resident(db_session, s["first"], "Legacy resident"), target)
        db_session.commit()
    elif kind == "missing":
        target = User(user_id=uuid4(), full_name="Missing", role=UserRole.CAREGIVER)
    elif kind == "foreign":
        target = managed(db_session, s["second"])
    else:
        target = managed(db_session, s["first"],
                         status=AccountStatus.INACTIVE if kind == "pending" else AccountStatus.DISABLED)
    conflict(transfer_http(api_app, s, previous, target),
             "SAME_CAREGIVER" if kind == "same" else "INELIGIBLE_CAREGIVER")
    assert active(db_session, s["patient"].patient_id)[0].assignment_id == previous.assignment_id


@pytest.mark.parametrize("kind", ["multiple", "backup", "unassigned", "foreign", "archived"])
def test_conflicting_legacy_assignment_is_not_repaired(api_app, db_session, institutional, kind):
    s = institutional
    p, old = s["patient"], s["caregiver"]
    previous = active(db_session, p.patient_id)[0]
    target = managed(db_session, s["first"])
    if kind == "multiple":
        assign(db_session, s["admin"], p, add_caregiver(db_session, "Conflicting primary"))
    elif kind == "backup":
        previous.assignment_role = "BACKUP"
    elif kind == "unassigned":
        previous.unassigned_at = utc_now()
    elif kind == "foreign":
        assign(db_session, s["admin"], s["second_patient"], old)
    else:
        p.archived_at = utc_now()
    db_session.commit()
    before = [x.assignment_id for x in active(db_session, p.patient_id)]
    conflict(transfer_http(api_app, s, previous, target),
             "RESIDENT_ARCHIVED" if kind == "archived" else "ASSIGNMENT_CONFLICT")
    assert [x.assignment_id for x in active(db_session, p.patient_id)] == before
    assert db_session.scalar(select(Assignment).where(
        Assignment.previous_assignment_id == previous.assignment_id)) is None


def test_scope_confirmation_and_household_classification(api_app, db_session, institutional):
    s = institutional
    previous = active(db_session, s["patient"].patient_id)[0]
    target = managed(db_session, s["first"])
    body = transfer_body(previous, target)
    h = headers(s["admin"], s["first"])
    assert request(api_app, "GET", resident(s, s["foreign_patient"]) + "/assignment-history", headers=h).status_code == 404
    assert request(api_app, "POST", resident(s, s["second_patient"]) + "/transfer", headers=h, json=body).status_code == 404
    foreign_path = f"/api/v1/admin/households/{s['second'].household_id}/residents/{s['second_patient'].patient_id}"
    assert request(api_app, "POST", foreign_path + "/transfer", headers=h, json=body).status_code == 403
    for actor in (s["caregiver"], s["patient_user"], s["other_admin"]):
        assert request(api_app, "POST", resident(s) + "/transfer",
                       headers=headers(actor, s["first"]), json=body).status_code == 403
    assert request(api_app, "POST", resident(s) + "/transfer", headers=h,
                   json={**body, "confirmed": False}).status_code == 422
    assert deactivate_http(api_app, s, target.user_id, confirmed=False).status_code == 422
    foreign = managed(db_session, s["second"])
    assert deactivate_http(api_app, s, foreign.user_id).status_code == 404
    conflict(deactivate_http(api_app, s, s["caregiver"].user_id), "LEGACY_ACCOUNT_NOT_MANAGED")
    for classification in (None, "PERSONAL"):
        s["first"].household_type = classification
        db_session.commit()
        assert transfer_http(api_app, s, previous, target).status_code == 403
        assert deactivate_http(api_app, s, target.user_id).status_code == 403
    assert active(db_session, s["patient"].patient_id)[0].assignment_id == previous.assignment_id


def test_guarded_deactivation_and_history_chain(api_app, db_session, institutional):
    s = institutional
    db = db_session
    first, second = managed(db, s["first"]), managed(db, s["first"])
    previous = active(db, s["patient"].patient_id)[0]
    first_transfer = transfer_http(api_app, s, previous, first)
    assert first_transfer.status_code == 200, first_transfer.text
    first_auth = headers(first, s["first"])
    blocker = deactivate_http(api_app, s, first.user_id)
    conflict(blocker, "ACTIVE_RESIDENTS_ASSIGNED")
    assert blocker.json()["detail"]["blocking_residents"] == [
        {"patient_id": str(s["patient"].patient_id), "full_name": s["patient_user"].full_name}
    ]
    assert request(api_app, "GET", "/api/v1/auth/caregiver/session", headers=first_auth).status_code == 200
    current = active(db, s["patient"].patient_id)[0]
    second_transfer = transfer_http(api_app, s, current, second)
    assert second_transfer.status_code == 200, second_transfer.text
    done = deactivate_http(api_app, s, first.user_id)
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "DEACTIVATED" and done.json()["assigned_residents"] == []
    db.refresh(first)
    member = db.get(ManagedCaregiverMembership, first.user_id)
    db.refresh(member)
    assert first.account_status is AccountStatus.DISABLED and not member.active
    assert request(api_app, "GET", "/api/v1/auth/caregiver/session", headers=first_auth).status_code == 401
    assert request(api_app, "POST", "/api/v1/patients", headers=first_auth, json={"full_name": "Blocked"}).status_code == 401
    assert request(api_app, "POST", "/api/v1/devices/fcm-token", headers=first_auth,
                   json={"token": "synthetic-disabled", "platform": "ANDROID"}).status_code == 401
    conflict(deactivate_http(api_app, s, first.user_id), "CAREGIVER_NOT_DEACTIVATABLE")
    active_row = active(db, s["patient"].patient_id)[0]
    conflict(transfer_http(api_app, s, active_row, first), "INELIGIBLE_CAREGIVER")
    history = request(api_app, "GET", resident(s) + "/assignment-history",
                      headers=headers(s["admin"], s["first"])).json()
    assert history["transfers"] == [second_transfer.json(), first_transfer.json()]
    assert active_row.caregiver_user_id == second.user_id


def test_pending_disable_invalidates_bootstrap_and_replacement(api_app, db_session, institutional, transport):
    s = institutional
    row, temporary, boot = pending(api_app, s, transport)
    conflict(deactivate_http(api_app, s, row["user_id"]), "STALE_CAREGIVER_STATE")
    conflict(deactivate_http(api_app, s, row["user_id"], expected_status="PENDING_SETUP",
                             expected_credential_revision=str(uuid4())), "STALE_CAREGIVER_STATE")
    result = deactivate_http(api_app, s, row["user_id"], expected_status="PENDING_SETUP",
                             expected_credential_revision=row["credential_revision"])
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "DEACTIVATED" and result.json()["credential_revision"] is None
    assert setup(api_app, boot).status_code == 401
    assert login(api_app, s["first"].household_code, row["email"], temporary).status_code == 401
    assert resend(api_app, s, row).status_code == 409
    assert len(transport.messages) == 1
    member = db_session.get(ManagedCaregiverMembership, UUID(row["user_id"]))
    db_session.refresh(member)
    assert not member.active and str(member.credential_revision) != row["credential_revision"]


def test_institutional_legacy_writers_cannot_bypass_transfer(db_session, institutional):
    db, s = db_session, institutional
    target = managed(db, s["first"])
    previous = active(db, s["patient"].patient_id)[0]
    with pytest.raises(AccessConflictError):
        create_assignment(db, s["first"].household_id, target.user_id, s["patient"].patient_id, s["admin"])
    db.rollback()
    with pytest.raises(AccessConflictError):
        unassign(db, s["first"].household_id, previous.assignment_id, s["admin"])
    db.rollback()
    assert active(db, s["patient"].patient_id)[0].assignment_id == previous.assignment_id


def concurrent(engine, first, second):
    gate = Barrier(2)

    def run(operation):
        with Session(engine) as db:
            gate.wait(timeout=10)
            try:
                operation(db)
                db.commit()
                return "ok"
            except HTTPException as exc:
                db.rollback()
                assert exc.status_code == 409
                return exc.detail["code"]
            except (AccessConflictError, AccessForbiddenError, AuthenticationError):
                db.rollback()
                return "denied"

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(run, first)
        b = pool.submit(run, second)
        return a.result(timeout=30), b.result(timeout=30)


def admin_context(db, aid, hid):
    return AdminContext(db.get(User, aid), db.get(Household, hid))


def test_concurrent_transfer_rejects_stale_assignment(db_session, integration_engine, institutional):
    s = institutional
    db = db_session
    aid, hid, pid = s["admin"].user_id, s["first"].household_id, s["patient"].patient_id
    previous = active(db, pid)[0].assignment_id
    targets = [managed(db, s["first"]).user_id for _ in range(2)]
    db.commit()

    def work(target):
        return lambda session: transfer_resident(session, admin_context(session, aid, hid), hid, pid,
            ResidentTransfer(expected_current_assignment_id=previous, incoming_caregiver_user_id=target, confirmed=True))

    results = concurrent(integration_engine, work(targets[0]), work(targets[1]))
    assert sorted(results) == ["STALE_ASSIGNMENT", "ok"]
    db.expire_all()
    rows = active(db, pid)
    assert len(rows) == 1 and rows[0].caregiver_user_id in targets and rows[0].previous_assignment_id == previous
    assert len(db.scalars(select(Assignment).where(Assignment.previous_assignment_id == previous)).all()) == 1


@pytest.mark.parametrize("writer", ["transfer", "self_create", "initial_assignment"])
def test_concurrent_assignment_and_disable_never_leave_disabled_assignee(db_session, integration_engine, institutional, writer):
    s, db = institutional, db_session
    aid, hid = s["admin"].user_id, s["first"].household_id
    uid = managed(db, s["first"]).user_id
    if writer == "initial_assignment":
        pid = add_resident(db, s["first"], "Initially unassigned fixture").patient_id
    else:
        pid = s["patient"].patient_id
    previous = active(db, pid)[0].assignment_id if writer == "transfer" else None
    db.commit()

    def assign_work(session):
        if writer == "transfer":
            transfer_resident(session, admin_context(session, aid, hid), hid, pid,
                ResidentTransfer(expected_current_assignment_id=previous, incoming_caregiver_user_id=uid, confirmed=True))
        elif writer == "self_create":
            create_patient(session, session.get(User, uid), hid, PatientCreate(full_name="Concurrent fictional resident"))
        else:
            create_assignment(session, hid, uid, pid, session.get(User, aid))

    def disable_work(session):
        deactivate_caregiver(session, admin_context(session, aid, hid), hid, uid,
                             CaregiverDeactivation(expected_status="ACTIVE", confirmed=True))

    first, second = concurrent(integration_engine, assign_work, disable_work)
    assert (first, second) in [("ok", "ACTIVE_RESIDENTS_ASSIGNED"), ("denied", "ok"), ("INELIGIBLE_CAREGIVER", "ok")]
    db.expire_all()
    user = db.get(User, uid)
    member = db.get(ManagedCaregiverMembership, uid)
    rows = db.scalars(select(Assignment).where(
        Assignment.caregiver_user_id == uid, Assignment.unassigned_at.is_(None))).all()
    if second == "ok":
        assert user.account_status is AccountStatus.DISABLED and not member.active and not rows
    else:
        assert user.account_status is AccountStatus.ACTIVE and member.active and len(rows) == 1
    if writer == "transfer":
        assert len(active(db, pid)) == 1


def test_concurrent_pending_setup_and_disable(api_app, db_session, integration_engine, institutional, transport):
    s = institutional
    row, _, boot = pending(api_app, s, transport)
    aid, hid, uid = s["admin"].user_id, s["first"].household_id, UUID(row["user_id"])
    revision = UUID(row["credential_revision"])
    db_session.commit()

    def setup_work(session):
        complete_setup(session, boot, NEW, SETTINGS)

    def disable_work(session):
        deactivate_caregiver(session, admin_context(session, aid, hid), hid, uid,
            CaregiverDeactivation(expected_status="PENDING_SETUP",
                                  expected_credential_revision=revision, confirmed=True))

    outcomes = concurrent(integration_engine, setup_work, disable_work)
    assert outcomes in [("ok", "STALE_CAREGIVER_STATE"), ("denied", "ok")]
    db_session.expire_all()
    user = db_session.get(User, uid)
    member = db_session.get(ManagedCaregiverMembership, uid)
    assert member.credential_revision != revision
    assert user.account_status is (AccountStatus.ACTIVE if outcomes[0] == "ok" else AccountStatus.DISABLED)
    assert member.active == (outcomes[0] == "ok")


@pytest.mark.parametrize("first_operation", ["transfer", "archive"])
def test_concurrent_transfer_and_archive_revalidate_locked_resident(
    db_session, integration_engine, institutional, first_operation,
):
    s, db = institutional, db_session
    aid, hid, pid = s["admin"].user_id, s["first"].household_id, s["patient"].patient_id
    outgoing_id = s["caregiver"].user_id
    incoming_id = managed(db, s["first"]).user_id
    previous_id = active(db, pid)[0].assignment_id
    code = PatientAccessCode(
        patient_id=pid, code_hash="synthetic-archive-race-hash",
        created_by_user_id=outgoing_id, expires_at=utc_now() + timedelta(hours=1),
    )
    db.add(code)
    db.commit()
    code_id = code.access_code_id
    db.rollback()

    def transfer(session):
        return transfer_resident(
            session, admin_context(session, aid, hid), hid, pid,
            ResidentTransfer(
                expected_current_assignment_id=previous_id,
                incoming_caregiver_user_id=incoming_id, confirmed=True,
            ),
        )

    def archive(session):
        result = archive_patient(session, session.get(User, outgoing_id), pid)
        session.commit()
        return result

    # The first real service operation reaches before_commit with the
    # resident lock held and its writes flushed, but not visible to others.
    # Start the competing real service in a distinct PostgreSQL transaction
    # and prove it is blocked by the first backend before permitting commit.
    pids = Queue()
    first = transfer if first_operation == "transfer" else archive
    second = archive if first_operation == "transfer" else transfer

    def compete():
        with Session(integration_engine) as session:
            session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            session.execute(text("SET LOCAL lock_timeout = '20s'"))
            pids.put(session.scalar(text("SELECT pg_backend_pid()")))
            try:
                second(session)
                return "unexpected-success"
            except PatientNotFoundError:
                session.rollback()
                return "PATIENT_NOT_FOUND"
            except HTTPException as exc:
                session.rollback()
                assert exc.status_code == 409
                return exc.detail["code"]

    future = None
    # Close/rollback the first session before joining the worker on failure.
    with ThreadPoolExecutor(max_workers=1) as pool, Session(integration_engine) as session:
        session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
        first_pid = session.scalar(text("SELECT pg_backend_pid()"))

        def wait_for_competitor(_session):
            nonlocal future
            future = pool.submit(compete)
            waiting_pid = pids.get(timeout=10)
            deadline = monotonic() + 10
            with integration_engine.connect() as observer:
                while first_pid not in observer.execute(
                    text("SELECT pg_blocking_pids(:pid)"), {"pid": waiting_pid}
                ).scalar_one():
                    assert not future.done(), "Competing operation did not wait for the resident lock"
                    assert monotonic() < deadline, "Expected PostgreSQL lock wait not observed"
                    sleep(0.02)

        event.listen(session, "before_commit", wait_for_competitor, once=True)
        first(session)
        assert future is not None
        outcome = future.result(timeout=25)

    db.expire_all()
    patient = db.get(ElderlyPatient, pid)
    stored_code = db.get(PatientAccessCode, code_id)
    rows = active(db, pid)
    assert len(rows) == 1
    if first_operation == "transfer":
        assert outcome == "PATIENT_NOT_FOUND"
        assert patient.archived_at is None
        assert stored_code.revoked_at is None and stored_code.used_at is None
        assert rows[0].caregiver_user_id == incoming_id
        assert rows[0].previous_assignment_id == previous_id
    else:
        assert outcome == "RESIDENT_ARCHIVED"
        assert patient.archived_at is not None
        assert stored_code.revoked_at == patient.archived_at
        assert stored_code.used_at is None
        assert rows[0].assignment_id == previous_id
        assert rows[0].caregiver_user_id == outgoing_id
        # Normal archive retries still return the original timestamp.
        result = archive_patient(db, db.get(User, outgoing_id), pid)
        assert result["archived_at"] == patient.archived_at
        db.commit()
