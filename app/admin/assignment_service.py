"""Scoped institutional assignment handover and managed account deactivation."""

from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import aliased

from app.admin.caregiver_service import _payload, scoped_household
from app.core.time import utc_now
from app.household_access.membership import (
    has_foreign_assignment, legacy_assigned, managed_membership, managed_operational,
)
from app.household_access.model import CaregiverPatientAssignment as Assignment
from app.patients.model import ElderlyPatient
from app.users.model import AccountStatus, User, UserRole


def _conflict(code, message, **fields):
    raise HTTPException(409, {"code": code, "message": message, **fields})


def _resident(db, household_id, patient_id, *, write):
    # Share the resident row with existing archive and assignment writers.
    patient = db.scalar(select(ElderlyPatient).where(
        ElderlyPatient.patient_id == patient_id,
        ElderlyPatient.household_id == household_id,
    ).with_for_update(read=not write).execution_options(populate_existing=True))
    if patient is None:
        raise HTTPException(404, "Resident not found in this household.")
    return patient


def _active_assignments(db, patient_id, *, write=False):
    query = select(Assignment).where(
        Assignment.patient_id == patient_id, Assignment.unassigned_at.is_(None),
    ).order_by(Assignment.assignment_id)
    if write:
        query = query.with_for_update()
    return db.scalars(query.execution_options(populate_existing=True)).all()


def _identity(user):
    return {"user_id": user.user_id, "full_name": user.full_name}


def _event(previous, incoming, outgoing_user, incoming_user, actor):
    return {
        "previous_assignment_id": previous.assignment_id,
        "assignment_id": incoming.assignment_id,
        "outgoing_caregiver": _identity(outgoing_user),
        "incoming_caregiver": _identity(incoming_user),
        "initiated_by": _identity(actor),
        "effective_at": incoming.assigned_at,
        "reason": incoming.transfer_reason,
    }


def read_assignment_history(db, context, household_id, patient_id):
    scoped_household(db, context, household_id)
    patient = _resident(db, household_id, patient_id, write=False)
    active = _active_assignments(db, patient_id)
    current = None
    if patient.archived_at is not None:
        status = "ARCHIVED"
    elif not active:
        status = "UNASSIGNED"
    elif len(active) != 1 or active[0].assignment_role != "PRIMARY":
        status = "CONFLICT"
    else:
        status = "ASSIGNED"
        row = active[0]
        current = {"assignment_id": row.assignment_id,
                   "caregiver": _identity(db.get(User, row.caregiver_user_id)),
                   "assigned_at": row.assigned_at}

    previous = aliased(Assignment)
    outgoing_user, incoming_user, actor = aliased(User), aliased(User), aliased(User)
    rows = db.execute(
        select(previous, Assignment, outgoing_user, incoming_user, actor)
        .join_from(Assignment, previous, previous.assignment_id == Assignment.previous_assignment_id)
        .join(outgoing_user, outgoing_user.user_id == previous.caregiver_user_id)
        .join(incoming_user, incoming_user.user_id == Assignment.caregiver_user_id)
        .join(actor, actor.user_id == Assignment.assigned_by_user_id)
        .where(Assignment.patient_id == patient_id, previous.patient_id == patient_id)
        .order_by(Assignment.assigned_at.desc(), Assignment.assignment_id.desc())
    ).all()
    return {"patient_id": patient_id, "current_assignment": current,
            "assignment_status": status, "transfers": [_event(*row) for row in rows]}


def _legacy_foreign_assignment(db, user_id, household_id):
    return db.scalar(select(Assignment.assignment_id).join(
        ElderlyPatient, ElderlyPatient.patient_id == Assignment.patient_id,
    ).where(
        Assignment.caregiver_user_id == user_id,
        Assignment.unassigned_at.is_(None),
        ElderlyPatient.household_id != household_id,
    ).limit(1)) is not None


def transfer_resident(db, context, household_id, patient_id, payload):
    # Admin -> household serializes administrative writes with all assignment
    # writers. Resident lock also serializes archive. User -> membership locks
    # synchronize with setup/resend and prevent stale eligibility.
    scoped_household(db, context, household_id, write=True)
    patient = _resident(db, household_id, patient_id, write=True)
    if patient.archived_at is not None:
        _conflict("RESIDENT_ARCHIVED", "Archived residents cannot be transferred.")
    active = _active_assignments(db, patient_id, write=True)
    if len(active) != 1 or active[0].assignment_role != "PRIMARY":
        _conflict("ASSIGNMENT_CONFLICT", "Resident must have exactly one active primary assignment.")
    previous = active[0]
    if previous.assignment_id != payload.expected_current_assignment_id:
        _conflict("STALE_ASSIGNMENT", "Assignment changed. Refresh resident details.")
    incoming_id = payload.incoming_caregiver_user_id
    if incoming_id == previous.caregiver_user_id:
        _conflict("SAME_CAREGIVER", "Choose a different caregiver.")

    user_ids = [previous.caregiver_user_id, incoming_id]
    users = {user.user_id: user for user in db.scalars(
        select(User).where(User.user_id.in_(user_ids)).order_by(User.user_id)
        .with_for_update().execution_options(populate_existing=True)
    )}
    outgoing = users.get(previous.caregiver_user_id)
    incoming_user = users.get(incoming_id)
    # The approved M2A contract permits legacy staff as read-only identities.
    # A clean legacy outgoing assignment may end; do not convert that account.
    outgoing_member = managed_membership(db, previous.caregiver_user_id, lock=True)
    if (outgoing is None or outgoing.role is not UserRole.CAREGIVER
            or outgoing.account_status is not AccountStatus.ACTIVE
            or (outgoing_member is not None and not managed_operational(
                db, outgoing, outgoing_member, household_id))
            or (outgoing_member is None and _legacy_foreign_assignment(
                db, previous.caregiver_user_id, household_id))):
        _conflict("ASSIGNMENT_CONFLICT", "Existing caregiver assignment is inconsistent; review it before transfer.")
    incoming_member = managed_membership(db, incoming_id, lock=True)
    if (incoming_user is None or incoming_member is None
            or not managed_operational(db, incoming_user, incoming_member, household_id)):
        _conflict("INELIGIBLE_CAREGIVER", "Choose an active, setup-complete managed caregiver in this household.")

    now = utc_now()
    previous.unassigned_at = now
    db.flush()
    incoming = Assignment(
        patient_id=patient_id, caregiver_user_id=incoming_id,
        assigned_by_user_id=context.actor.user_id, assignment_role="PRIMARY",
        assigned_at=now, previous_assignment_id=previous.assignment_id,
        transfer_reason=payload.reason or None,
    )
    db.add(incoming)
    db.flush()
    result = _event(previous, incoming, outgoing, incoming_user, context.actor)
    db.commit()
    return result


def deactivate_caregiver(db, context, household_id, user_id, payload):
    household = scoped_household(db, context, household_id, write=True)
    user = db.scalar(select(User).where(User.user_id == user_id)
                     .with_for_update().execution_options(populate_existing=True))
    member = managed_membership(db, user_id, lock=True)
    if user is None or user.role is not UserRole.CAREGIVER:
        raise HTTPException(404, "Caregiver not found in this household.")
    if member is None:
        if legacy_assigned(db, user_id, household_id):
            _conflict("LEGACY_ACCOUNT_NOT_MANAGED", "Legacy caregiver accounts cannot be deactivated here.")
        raise HTTPException(404, "Caregiver not found in this household.")
    if member.household_id != household_id:
        raise HTTPException(404, "Caregiver not found in this household.")
    if has_foreign_assignment(db, member):
        _conflict("ASSIGNMENT_CONFLICT", "Caregiver assignment scope is inconsistent; review it before deactivation.")
    pending = (member.active and member.setup_completed_at is None
               and user.account_status is AccountStatus.INACTIVE)
    active = (member.active and member.setup_completed_at is not None
              and user.account_status is AccountStatus.ACTIVE)
    if not (pending or active):
        _conflict("CAREGIVER_NOT_DEACTIVATABLE", "Caregiver is already deactivated or has an inconsistent state.")
    expected = "PENDING_SETUP" if pending else "ACTIVE"
    if (payload.expected_status != expected
            or (pending and payload.expected_credential_revision != member.credential_revision)
            or (active and payload.expected_credential_revision is not None)):
        _conflict("STALE_CAREGIVER_STATE", "Caregiver state changed. Refresh caregiver details.")

    blocking = db.execute(select(ElderlyPatient.patient_id, User.full_name)
        .join(User, User.user_id == ElderlyPatient.user_id)
        .join(Assignment, Assignment.patient_id == ElderlyPatient.patient_id)
        .where(ElderlyPatient.household_id == household_id,
               ElderlyPatient.archived_at.is_(None),
               Assignment.caregiver_user_id == user_id,
               Assignment.unassigned_at.is_(None))
        .distinct().order_by(User.full_name, ElderlyPatient.patient_id)).all()
    if blocking:
        _conflict("ACTIVE_RESIDENTS_ASSIGNED",
                  "Transfer all active assigned residents before deactivation.",
                  blocking_residents=[{"patient_id": str(row.patient_id), "full_name": row.full_name}
                                      for row in blocking])

    user.account_status = AccountStatus.DISABLED
    member.active = False
    member.credential_revision = uuid4()
    member.failed_attempts = 0
    member.blocked_until = None
    db.commit()
    return _payload(db, user, member, household.household_id)
