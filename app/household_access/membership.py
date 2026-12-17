"""Shared membership predicates; no legacy conversion or SMS routing."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.household_access.model import CaregiverPatientAssignment, ManagedCaregiverMembership
from app.households.model import Household, HouseholdStatus
from app.patients.model import ElderlyPatient
from app.users.model import AccountStatus, User, UserRole


def managed_membership(db: Session, user_id: UUID, *, lock: bool = False):
    query = select(ManagedCaregiverMembership).where(ManagedCaregiverMembership.user_id == user_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return db.scalar(query)


def membership_household(db: Session, member: ManagedCaregiverMembership):
    return db.scalar(select(Household).where(
        Household.household_id == member.household_id,
        Household.household_type == "INSTITUTIONAL",
        Household.household_status == HouseholdStatus.ACTIVE,
        Household.archived_at.is_(None),
    ).execution_options(populate_existing=True))


def has_foreign_assignment(db: Session, member: ManagedCaregiverMembership) -> bool:
    return db.scalar(select(CaregiverPatientAssignment.assignment_id)
        .join(ElderlyPatient, ElderlyPatient.patient_id == CaregiverPatientAssignment.patient_id)
        .where(CaregiverPatientAssignment.caregiver_user_id == member.user_id,
               CaregiverPatientAssignment.unassigned_at.is_(None),
               ElderlyPatient.household_id != member.household_id).limit(1)) is not None


def managed_operational(db: Session, user: User, member: ManagedCaregiverMembership, household_id: UUID) -> bool:
    return (
        user.role is UserRole.CAREGIVER and user.account_status is AccountStatus.ACTIVE
        and member.active and member.setup_completed_at is not None
        and member.household_id == household_id
        and membership_household(db, member) is not None
        and not has_foreign_assignment(db, member)
    )


def legacy_assigned(db: Session, user_id: UUID, household_id: UUID) -> bool:
    return db.scalar(select(CaregiverPatientAssignment.assignment_id)
        .join(ElderlyPatient, ElderlyPatient.patient_id == CaregiverPatientAssignment.patient_id)
        .where(CaregiverPatientAssignment.caregiver_user_id == user_id,
               CaregiverPatientAssignment.unassigned_at.is_(None),
               ElderlyPatient.household_id == household_id,
               ElderlyPatient.archived_at.is_(None)).limit(1)) is not None
