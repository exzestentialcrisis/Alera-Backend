import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time import utc_now
from app.db.base import Base


class CaregiverPatientAssignment(Base):
    __tablename__ = "caregiver_patient_assignments"
    __table_args__ = (
        Index(
            "uq_caregiver_patient_assignments_active",
            "caregiver_user_id",
            "patient_id",
            unique=True,
            postgresql_where=text("unassigned_at IS NULL"),
        ),
        Index(
            "ix_caregiver_patient_assignments_patient_active",
            "patient_id",
            postgresql_where=text("unassigned_at IS NULL"),
        ),
        Index(
            "uq_caregiver_patient_assignments_active_backup",
            "patient_id",
            unique=True,
            postgresql_where=text(
                "unassigned_at IS NULL AND assignment_role = 'BACKUP'"
            ),
        ),
        UniqueConstraint("previous_assignment_id", name="uq_caregiver_assignment_previous"),
        CheckConstraint(
            "assignment_role IN ('PRIMARY', 'BACKUP')",
            name="ck_caregiver_patient_assignments_role",
        ),
    )

    assignment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    caregiver_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.user_id"), nullable=False
    )
    patient_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("elderly_patients.patient_id"), nullable=False
    )
    assigned_by_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.user_id"), nullable=False
    )
    relationship_label: Mapped[str | None] = mapped_column(
        String(50),
        nullable=True,
    )
    assignment_role: Mapped[str] = mapped_column(
        String(20), nullable=False, default="PRIMARY", server_default="PRIMARY"
    )
    assigned_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    unassigned_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Populated only by atomic administrative transfers. Existing assignment
    # rows remain intact, with no inferred history or rewritten attribution.
    previous_assignment_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("caregiver_patient_assignments.assignment_id",
                   name="fk_caregiver_assignment_previous"),
        nullable=True,
    )
    transfer_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)


class PatientAccessCode(Base):
    __tablename__ = "patient_access_codes"
    __table_args__ = (
        Index("ix_patient_access_codes_patient_created", "patient_id", "created_at"),
        Index(
            "ix_patient_access_codes_active_selector",
            "access_code_selector",
            postgresql_where=text("used_at IS NULL AND revoked_at IS NULL"),
        ),
    )

    access_code_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    patient_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("elderly_patients.patient_id"), nullable=False
    )
    code_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    access_code_selector: Mapped[str | None] = mapped_column(String(4), nullable=True)
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.user_id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def is_valid(self, *, at: datetime | None = None) -> bool:
        now = at or utc_now()
        return (
            self.used_at is None and self.revoked_at is None and self.expires_at > now
        )

    @property
    def status(self) -> str:
        if self.revoked_at is not None:
            return "REVOKED"
        if self.used_at is not None:
            return "USED"
        if self.expires_at <= utc_now():
            return "EXPIRED"
        return "VALID"


class ManagedCaregiverMembership(Base):
    """Explicit single-household membership; legacy accounts have no row."""

    __tablename__ = "managed_caregiver_memberships"
    __table_args__ = (
        Index("ix_managed_caregiver_household", "household_id"),
        CheckConstraint("delivery_status IN ('SENT', 'FAILED')", name="ck_managed_delivery"),
        CheckConstraint("failed_attempts >= 0", name="ck_managed_failed_attempts"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.user_id"), primary_key=True
    )
    household_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("households.household_id"), nullable=False
    )
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    credential_revision: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), default=uuid.uuid4, nullable=False)
    setup_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivery_status: Mapped[str] = mapped_column(String(10), nullable=False)
    last_delivery_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    failed_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    blocked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
