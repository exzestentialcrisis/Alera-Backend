"""Add explicit household classification and managed caregiver membership."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "1d2e3f4a5b6c"
down_revision = "b5c9d3e7f1a2"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("households", sa.Column("household_type", sa.String(20), nullable=True))
    op.create_check_constraint("ck_households_type", "households", "household_type IN ('PERSONAL', 'INSTITUTIONAL')")
    op.create_table(
        "managed_caregiver_memberships",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.user_id"), primary_key=True),
        sa.Column("household_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("households.household_id"), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("credential_revision", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("setup_completed_at", sa.DateTime(timezone=True)),
        sa.Column("delivery_status", sa.String(10), nullable=False),
        sa.Column("last_delivery_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("failed_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("blocked_until", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("delivery_status IN ('SENT', 'FAILED')", name="ck_managed_delivery"),
        sa.CheckConstraint("failed_attempts >= 0", name="ck_managed_failed_attempts"),
    )
    op.create_index("ix_managed_caregiver_household", "managed_caregiver_memberships", ["household_id"])


def downgrade():
    # Losing the only membership/setup record for a managed account could
    # turn a temporary password into an ordinary legacy password.
    if op.get_bind().execute(sa.text("SELECT EXISTS (SELECT 1 FROM managed_caregiver_memberships)")).scalar():
        raise RuntimeError("Managed accounts exist; downgrade requires a reviewed recovery plan.")
    op.drop_index("ix_managed_caregiver_household", table_name="managed_caregiver_memberships")
    op.drop_table("managed_caregiver_memberships")
    op.drop_constraint("ck_households_type", "households", type_="check")
    op.drop_column("households", "household_type")
