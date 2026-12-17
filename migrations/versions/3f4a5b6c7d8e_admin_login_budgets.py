"""Add expiring admin login budgets; no user or clinical data migration."""

import sqlalchemy as sa
from alembic import op

revision = "3f4a5b6c7d8e"
down_revision = "2e3f4a5b6c7d"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "admin_login_budgets",
        sa.Column("bucket_key", sa.String(64), primary_key=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("attempts > 0", name="ck_admin_login_budget_positive"),
    )
    op.create_index("ix_admin_login_budget_expiry", "admin_login_budgets", ["expires_at"])


def downgrade():
    # These are temporary counters, not account or clinical records. Downgrade
    # requires separately approved rollback of the application as well.
    op.drop_index("ix_admin_login_budget_expiry", table_name="admin_login_budgets")
    op.drop_table("admin_login_budgets")
