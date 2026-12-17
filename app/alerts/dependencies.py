from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.database import get_db
from app.users.model import User
from app.household_access.membership import managed_membership, managed_operational


async def get_development_actor(
    actor_id: Annotated[UUID, Header(alias="X-Alera-Actor-Id")],
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> User:
    """Legacy fixture-only identity; never enable on a deployed service."""
    if settings.environment != "testing" or not settings.allow_legacy_test_actor:
        raise HTTPException(status_code=403, detail="Development identity unavailable.")
    actor = db.get(User, actor_id)
    if actor is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Actor user not found.",
        )
    member = managed_membership(db, actor.user_id)
    if member is not None and not managed_operational(db, actor, member, member.household_id):
        raise HTTPException(403, "Development identity unavailable.")
    return actor
