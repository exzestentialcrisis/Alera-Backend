from typing import Literal
from uuid import UUID
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class ManagedCaregiverCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    full_name: str = Field(min_length=1, max_length=150)
    email: str = Field(min_length=3, max_length=255, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    phone_number: str = Field(pattern=r"^09[0-9]{9}$")


class CredentialResend(BaseModel):
    model_config = ConfigDict(extra="forbid")
    credential_revision: UUID


class AssignedResident(BaseModel):
    patient_id: UUID
    full_name: str


class AdministrativeCaregiver(BaseModel):
    user_id: UUID
    full_name: str
    email: str | None
    phone_number: str | None
    managed: bool
    status: Literal["PENDING_SETUP", "ACTIVE", "DEACTIVATED"]
    delivery_status: Literal["SENT", "FAILED"] | None
    credential_revision: UUID | None
    last_delivery_attempt_at: datetime | None
    assigned_residents: list[AssignedResident]


class AdministrativeCaregiverRoster(BaseModel):
    household_id: UUID
    household_type: Literal["PERSONAL", "INSTITUTIONAL"] | None
    items: list[AdministrativeCaregiver]
    total: int
    limit: int
    offset: int
