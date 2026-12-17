"""Short-lived, pseudonymous counters for admin identity-first login."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class AdminLoginBudget(Base):
    __tablename__ = "admin_login_budgets"
    __table_args__ = (
        CheckConstraint("attempts > 0", name="ck_admin_login_budget_positive"),
        Index("ix_admin_login_budget_expiry", "expires_at"),
    )

    bucket_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
