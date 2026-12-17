"""Link administrative resident transfers without altering legacy assignments."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "2e3f4a5b6c7d"
down_revision = "1d2e3f4a5b6c"
branch_labels = None
depends_on = None


def upgrade():
    table = "caregiver_patient_assignments"
    op.add_column(table, sa.Column("previous_assignment_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column(table, sa.Column("transfer_reason", sa.String(500), nullable=True))
    op.create_foreign_key("fk_caregiver_assignment_previous", table, table,
                          ["previous_assignment_id"], ["assignment_id"])
    op.create_unique_constraint("uq_caregiver_assignment_previous", table, ["previous_assignment_id"])


def downgrade():
    table = "caregiver_patient_assignments"
    if op.get_bind().execute(sa.text(
        "SELECT EXISTS (SELECT 1 FROM caregiver_patient_assignments WHERE previous_assignment_id IS NOT NULL)"
    )).scalar():
        raise RuntimeError("Resident transfer history exists; downgrade requires a reviewed recovery plan.")
    op.drop_constraint("uq_caregiver_assignment_previous", table, type_="unique")
    op.drop_constraint("fk_caregiver_assignment_previous", table, type_="foreignkey")
    op.drop_column(table, "transfer_reason")
    op.drop_column(table, "previous_assignment_id")
