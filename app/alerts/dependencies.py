from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.database import get_db
from app.users.model import User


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
    return actor
