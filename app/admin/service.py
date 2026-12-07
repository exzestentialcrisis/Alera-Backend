from collections import defaultdict
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.admin.dependencies import owned_households, require_owned_household
from app.auth.security import create_access_token
from app.core.config import Settings
from app.household_access.model import CaregiverPatientAssignment
from app.households.model import Household
from app.patients.model import ElderlyPatient
from app.users.model import AccountStatus, User, UserRole


def list_households(db: Session, actor: User):
    return db.scalars(
        owned_households(actor).order_by(Household.household_name, Household.household_id)
    ).all()


def switch_household(
    db: Session, actor: User, household_id: UUID, settings: Settings,
) -> dict:
    household = require_owned_household(db, actor, household_id)
    token, expires_at = create_access_token(
        user_id=actor.user_id,
        household_id=household.household_id,
        secret=settings.alera_jwt_secret or "",
        expires_minutes=settings.alera_jwt_access_token_minutes,
    )
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_at": expires_at,
        "actor": {
            "user_id": actor.user_id,
            "full_name": actor.full_name,
            "role": actor.role,
            "household_id": household.household_id,
            "household_name": household.household_name,
            "household_code": household.household_code,
        },
    }


def resident_roster(
    db: Session, household_id: UUID, *, archived: bool,
    search: str | None, limit: int, offset: int,
) -> dict:
    filters = [
        ElderlyPatient.household_id == household_id,
        ElderlyPatient.archived_at.is_not(None) if archived
        else ElderlyPatient.archived_at.is_(None),
    ]
    if search and search.strip():
        # Treat search as literal text rather than a client-provided LIKE pattern.
        filters.append(User.full_name.icontains(search.strip(), autoescape=True))
    base = (
        select(ElderlyPatient.patient_id, User.full_name, ElderlyPatient.birthdate,
               ElderlyPatient.archived_at)
        .join(User, User.user_id == ElderlyPatient.user_id)
        .where(*filters)
    )
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = db.execute(
        base.order_by(func.lower(User.full_name), ElderlyPatient.patient_id)
        .limit(limit).offset(offset)
    ).all()

    assignments = defaultdict(list)
    if rows:
        for assignment, caregiver in db.execute(
            select(CaregiverPatientAssignment, User)
            .join(User, User.user_id == CaregiverPatientAssignment.caregiver_user_id)
            .where(
                CaregiverPatientAssignment.patient_id.in_([row.patient_id for row in rows]),
                CaregiverPatientAssignment.unassigned_at.is_(None),
            )
        ):
            assignments[assignment.patient_id].append((assignment, caregiver))
    caregiver_ids = {
        caregiver.user_id for matches in assignments.values() for _, caregiver in matches
    }
    cross_household = set()
    if caregiver_ids:
        cross_household = set(db.scalars(
            select(CaregiverPatientAssignment.caregiver_user_id)
            .join(ElderlyPatient, ElderlyPatient.patient_id == CaregiverPatientAssignment.patient_id)
            .where(
                CaregiverPatientAssignment.caregiver_user_id.in_(caregiver_ids),
                CaregiverPatientAssignment.unassigned_at.is_(None),
                ElderlyPatient.household_id != household_id,
                ElderlyPatient.archived_at.is_(None),
            )
            .distinct()
        ).all())

    items = []
    for row in rows:
        matches = assignments[row.patient_id]
        conflicts = []
        if len(matches) > 1:
            conflicts.append("MULTIPLE_ACTIVE_ASSIGNMENTS")
        if any(a.assignment_role != "PRIMARY" for a, _ in matches):
            conflicts.append("NON_PRIMARY_ASSIGNMENT")
        if any(c.role is not UserRole.CAREGIVER or c.account_status is not AccountStatus.ACTIVE
               for _, c in matches):
            conflicts.append("INELIGIBLE_CAREGIVER")
        if any(c.user_id in cross_household for _, c in matches):
            conflicts.append("CROSS_HOUSEHOLD_ASSIGNMENT")
        caregiver = None
        if not matches:
            assignment_status = "UNASSIGNED"
        elif conflicts:
            assignment_status = "CONFLICT"
        else:
            assignment_status = "ASSIGNED"
            caregiver = {"user_id": matches[0][1].user_id, "full_name": matches[0][1].full_name}
        items.append({
            "patient_id": row.patient_id,
            "full_name": row.full_name,
            "birthdate": row.birthdate,
            "archived_at": row.archived_at,
            "assigned_caregiver": caregiver,
            "assignment_status": assignment_status,
            "assignment_conflicts": conflicts,
        })
    return {"household_id": household_id, "items": items, "total": total,
            "limit": limit, "offset": offset}
