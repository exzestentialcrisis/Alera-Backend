from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class ResidentTransfer(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expected_current_assignment_id: UUID
    incoming_caregiver_user_id: UUID
    confirmed: Literal[True]
    reason: str | None = Field(default=None, max_length=500)


class CaregiverDeactivation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_status: Literal["ACTIVE", "PENDING_SETUP"]
    expected_credential_revision: UUID | None = None
    confirmed: Literal[True]


class AssignmentIdentity(BaseModel):
    user_id: UUID
    full_name: str


class CurrentAssignment(BaseModel):
    assignment_id: UUID
    caregiver: AssignmentIdentity
    assigned_at: datetime


class TransferEvent(BaseModel):
    previous_assignment_id: UUID
    assignment_id: UUID
    outgoing_caregiver: AssignmentIdentity
    incoming_caregiver: AssignmentIdentity
    initiated_by: AssignmentIdentity
    effective_at: datetime
    reason: str | None


class ResidentAssignmentHistory(BaseModel):
    patient_id: UUID
    current_assignment: CurrentAssignment | None
    assignment_status: Literal["ASSIGNED", "UNASSIGNED", "CONFLICT", "ARCHIVED"]
    transfers: list[TransferEvent]
