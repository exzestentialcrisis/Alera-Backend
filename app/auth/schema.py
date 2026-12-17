from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.admin.schema import AdminHousehold
from app.users.model import UserRole


class CaregiverLoginRequest(BaseModel):
    household_code: str = Field(min_length=1, max_length=32)
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=1024)


class HouseholdValidationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    household_code: str = Field(
        min_length=1,
        max_length=32,
        description="Household code, canonically formatted as XXXX-XXXX.",
        examples=["4V8F-29HC"],
    )


class HouseholdValidationResponse(BaseModel):
    valid: Literal[True] = True
    household_name: str


class ActorProfile(BaseModel):
    user_id: UUID
    full_name: str
    role: UserRole
    household_id: UUID
    household_name: str
    household_code: str
    patient_id: UUID | None = None


class CaregiverLoginResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_at: datetime
    actor: ActorProfile


class PatientAccessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Authentication normalizes malformed values to the generic 401 response.
    access_code: str = Field(
        description="One-time patient access code, for example XXXX-XXXX-XXXX."
    )


class HouseholdSwitchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    household_id: UUID


class AdminLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=1024)


class AdminIdentity(BaseModel):
    user_id: UUID
    full_name: str
    role: Literal["CARE_ADMIN"]


class AdminSelectionResponse(BaseModel):
    actor: AdminIdentity
    households: list[AdminHousehold]
    selection_token: str
    expires_at: datetime


class AdminSelectHouseholdRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    household_id: UUID


class CaregiverBootstrapResponse(BaseModel):
    setup_required: Literal[True]
    bootstrap_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_at: datetime
    actor: ActorProfile
    email: str
    phone_number: str | None


class CaregiverSetupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    new_password: str = Field(min_length=12, max_length=1024)
    confirm_password: str = Field(min_length=12, max_length=1024)


class CaregiverSetupResponse(BaseModel):
    status: Literal["SETUP_COMPLETE"]
    login_required: Literal[True]
