from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class AdminHousehold(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    household_id: UUID
    household_name: str


class AdminHouseholds(BaseModel):
    active_household_id: UUID
    items: list[AdminHousehold]


class AssignedCaregiver(BaseModel):
    user_id: UUID
    full_name: str


AssignmentConflict = Literal[
    "MULTIPLE_ACTIVE_ASSIGNMENTS",
    "NON_PRIMARY_ASSIGNMENT",
    "INELIGIBLE_CAREGIVER",
    "CROSS_HOUSEHOLD_ASSIGNMENT",
]


class AdminResident(BaseModel):
    patient_id: UUID
    full_name: str
    birthdate: date | None
    archived_at: datetime | None
    assigned_caregiver: AssignedCaregiver | None
    assignment_status: Literal["ASSIGNED", "UNASSIGNED", "CONFLICT"]
    assignment_conflicts: list[AssignmentConflict]


class AdminResidentRoster(BaseModel):
    household_id: UUID
    items: list[AdminResident]
    total: int
    limit: int
    offset: int
