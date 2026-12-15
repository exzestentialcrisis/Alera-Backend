"""Administrative caregiver roster and pending account lifecycle."""

import secrets
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.admin.dependencies import AdminContext
from app.admin.caregiver_schema import ManagedCaregiverCreate
from app.auth.security import hash_password
from app.core.time import utc_now
from app.household_access.membership import managed_membership, membership_household, has_foreign_assignment
from app.household_access.model import CaregiverPatientAssignment, ManagedCaregiverMembership
from app.households.model import Household, HouseholdStatus
from app.notifications.onboarding_email import OnboardingEmailTransport
from app.patients.model import ElderlyPatient
from app.users.model import AccountStatus, User, UserRole


def scoped_household(db: Session, context: AdminContext, household_id: UUID, *, write=False):
    if household_id != context.household.household_id:
        raise HTTPException(403, "Household scope mismatch.")
    query = select(Household).where(
        Household.household_id == household_id,
        Household.created_by_user_id == context.actor.user_id,
        Household.household_status == HouseholdStatus.ACTIVE,
        Household.archived_at.is_(None),
    )
    if write:
        actor = db.scalar(select(User).where(User.user_id == context.actor.user_id)
                          .with_for_update().execution_options(populate_existing=True))
        if actor is None or actor.role is not UserRole.CARE_ADMIN or actor.account_status is not AccountStatus.ACTIVE:
            raise HTTPException(403, "Administrative access required.")
        query = query.with_for_update()
    household = db.scalar(query.execution_options(populate_existing=True))
    if household is None:
        raise HTTPException(403, "Household access unavailable.")
    if write and household.household_type != "INSTITUTIONAL":
        raise HTTPException(403, "Managed accounts require an explicitly institutional household.")
    return household


def _scoped_users(household_id):
    legacy_ids = select(CaregiverPatientAssignment.caregiver_user_id).join(
        ElderlyPatient, ElderlyPatient.patient_id == CaregiverPatientAssignment.patient_id
    ).where(ElderlyPatient.household_id == household_id,
            ElderlyPatient.archived_at.is_(None),
            CaregiverPatientAssignment.unassigned_at.is_(None))
    return select(User, ManagedCaregiverMembership).outerjoin(
        ManagedCaregiverMembership, ManagedCaregiverMembership.user_id == User.user_id
    ).where(
        User.role == UserRole.CAREGIVER,
        or_(ManagedCaregiverMembership.household_id == household_id,
            (ManagedCaregiverMembership.user_id.is_(None) & User.user_id.in_(legacy_ids))),
    )


def _payload(db, user, member, household_id):
    residents = db.execute(select(ElderlyPatient.patient_id, User.full_name)
        .join(User, User.user_id == ElderlyPatient.user_id)
        .join(CaregiverPatientAssignment, CaregiverPatientAssignment.patient_id == ElderlyPatient.patient_id)
        .where(ElderlyPatient.household_id == household_id, ElderlyPatient.archived_at.is_(None),
               CaregiverPatientAssignment.caregiver_user_id == user.user_id,
               CaregiverPatientAssignment.unassigned_at.is_(None))
        .order_by(func.lower(User.full_name), ElderlyPatient.patient_id)).all()
    if member is not None and member.active and member.setup_completed_at is None and user.account_status is AccountStatus.INACTIVE:
        status = "PENDING_SETUP"
    elif user.account_status is AccountStatus.ACTIVE and (member is None or (member.active and member.setup_completed_at is not None)):
        status = "ACTIVE"
    else:
        status = "DEACTIVATED"
    return {
        "user_id": user.user_id, "full_name": user.full_name, "email": user.email,
        "phone_number": user.phone_number, "managed": member is not None, "status": status,
        "delivery_status": member.delivery_status if member else None,
        "credential_revision": member.credential_revision if member and status == "PENDING_SETUP" else None,
        "last_delivery_attempt_at": member.last_delivery_attempt_at if member else None,
        "assigned_residents": [{"patient_id": row.patient_id, "full_name": row.full_name} for row in residents],
    }


def caregiver_roster(db, household, *, search, limit, offset):
    query = _scoped_users(household.household_id)
    if search and search.strip():
        query = query.where(User.full_name.icontains(search.strip(), autoescape=True))
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.execute(query.order_by(func.lower(User.full_name), User.user_id).limit(limit).offset(offset)).all()
    return {"household_id": household.household_id, "household_type": household.household_type,
            "items": [_payload(db, u, m, household.household_id) for u, m in rows],
            "total": total, "limit": limit, "offset": offset}


def caregiver_detail(db, household, user_id):
    row = db.execute(_scoped_users(household.household_id).where(User.user_id == user_id)).one_or_none()
    if row is None:
        raise HTTPException(404, "Caregiver not found in this household.")
    return _payload(db, row[0], row[1], household.household_id)


def _require_transport(transport):
    if transport is None:
        raise HTTPException(503, "Credential delivery unavailable.")


def _commit_credential_state(db):
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(503, "Credential update unavailable. Refresh caregiver details.") from None


def _replace_and_deliver(db, household, user, member, transport):
    # Phase 1: the existing lock protocol serializes replacement with setup,
    # deactivation and creation. Persist only a hash and blocked revision.
    # Capture primitives before commit: no ORM reads/transaction during I/O.
    user_id = user.user_id
    household_id = household.household_id
    email = user.email
    household_code = household.household_code
    temporary = secrets.token_urlsafe(24)
    revision = uuid4()
    try:
        user.password_hash = hash_password(temporary)
        member.credential_revision = revision
        member.delivery_status = "FAILED"
        member.last_delivery_attempt_at = utc_now()
        member.failed_attempts = 0
        member.blocked_until = None
        _commit_credential_state(db)

        # Phase 2: no DB locks or transaction span the network call.
        # Failure/unknown acceptance leaves the durable revision blocked.
        accepted = False
        try:
            transport.send_temporary_credentials(email=email, household_code=household_code,
                                                 temporary_password=temporary)
        except Exception:
            # Never log provider exceptions, message content or credentials.
            pass
        else:
            accepted = True
    finally:
        del temporary

    # Phase 3: reacquire only user -> membership in the established order.
    # A newer resend, deactivation or completed setup always wins. A late
    # provider response must never alter another revision or account state.
    current_user = db.scalar(select(User).where(User.user_id == user_id)
                             .with_for_update().execution_options(populate_existing=True))
    current_member = managed_membership(db, user_id, lock=True)
    if (current_user is None or current_member is None
            or current_user.role is not UserRole.CAREGIVER
            or current_user.account_status is not AccountStatus.INACTIVE
            or not current_member.active or current_member.setup_completed_at is not None
            or current_member.household_id != household_id
            or current_member.credential_revision != revision
            or current_member.delivery_status != "FAILED"
            or current_user.email != email
            or membership_household(db, current_member) is None
            or has_foreign_assignment(db, current_member)):
        db.rollback()
        raise HTTPException(409, "Caregiver state changed. Refresh caregiver details.")
    if accepted:
        current_member.delivery_status = "SENT"
    result = _payload(db, current_user, current_member, household_id)
    _commit_credential_state(db)
    return result


def create_managed_caregiver(db: Session, household: Household, payload: ManagedCaregiverCreate,
                             transport: OnboardingEmailTransport | None):
    _require_transport(transport)
    email = payload.email.strip().lower()
    # Serialize managed writes for the normalized email across households.
    # Existing exact uniqueness remains; no unsafe case-insensitive backfill
    # or global index on potentially ambiguous historical accounts.
    db.execute(select(func.pg_advisory_xact_lock(func.hashtext(email))))
    if db.scalar(select(User.user_id).where(func.lower(User.email) == email).limit(1)) is not None:
        raise HTTPException(409, "Email is unavailable for a new caregiver account.")
    user = User(full_name=payload.full_name, email=email, phone_number=payload.phone_number,
                role=UserRole.CAREGIVER, account_status=AccountStatus.INACTIVE)
    db.add(user)
    try:
        db.flush()
        member = ManagedCaregiverMembership(user_id=user.user_id, household_id=household.household_id,
                                           delivery_status="FAILED")
        db.add(member)
        # Detect any insert/uniqueness conflict before entering delivery.
        db.flush()
        return _replace_and_deliver(db, household, user, member, transport)
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Email is unavailable for a new caregiver account.") from None


def resend_managed_credentials(db, household, user_id, expected_revision, transport):
    user = db.scalar(select(User).where(User.user_id == user_id)
                     .with_for_update().execution_options(populate_existing=True))
    member = managed_membership(db, user_id, lock=True)
    if user is None or member is None or member.household_id != household.household_id:
        raise HTTPException(404, "Caregiver not found in this household.")
    if (user.role is not UserRole.CAREGIVER or user.account_status is not AccountStatus.INACTIVE
            or not member.active or member.setup_completed_at is not None):
        raise HTTPException(409, "Only pending caregiver accounts can receive replacement credentials.")
    if member.credential_revision != expected_revision:
        raise HTTPException(409, "Credentials have changed. Refresh the caregiver details.")
    _require_transport(transport)
    return _replace_and_deliver(db, household, user, member, transport)
