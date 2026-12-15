from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.auth.admin_identity import authenticate_admin, select_admin_household
from app.auth.dependencies import bearer_scheme
from app.auth.errors import AuthenticationError
from app.auth.admin_login_limit import reserve_admin_login, AdminLoginLimited, AdminLoginUnavailable
from app.auth.schema import (
    AdminLoginRequest,
    AdminSelectHouseholdRequest,
    AdminSelectionResponse,
    CaregiverLoginResponse,
)
from app.core.config import Settings, get_settings
from app.db.database import get_db


class _AdminAuthRoute(APIRoute):
    """No-store responses and redacted validation errors for these two routes."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                response = await handler(request)
            except RequestValidationError:
                # Default validation errors may echo a password or token.
                response = JSONResponse(
                    status_code=422, content={"detail": "Invalid request."}
                )
            except HTTPException as exc:
                response = JSONResponse(
                    status_code=exc.status_code,
                    content={"detail": exc.detail},
                    headers=exc.headers,
                )
            response.headers["Cache-Control"] = "no-store"
            return response

        return handle


router = APIRouter(prefix="/admin", route_class=_AdminAuthRoute)


@router.post(
    "/login",
    response_model=AdminSelectionResponse,
    responses={
        429: {"description": "Login attempt budget exhausted; retry after the indicated delay."},
        503: {"description": "Administrative login temporarily unavailable."},
    },
)
def admin_login(
    payload: AdminLoginRequest,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    try:
        reserve_admin_login(db, payload.email, settings)
    except AdminLoginLimited as exc:
        raise HTTPException(
            status_code=429, detail="Too many login attempts. Try again later.",
            headers={"Retry-After": str(exc.retry_after)},
        ) from None
    except AdminLoginUnavailable:
        raise HTTPException(
            status_code=503, detail="Administrative login temporarily unavailable.",
        ) from None

    try:
        return authenticate_admin(db, payload, settings)
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=401, detail="Invalid email or password.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


@router.post("/select-household", response_model=CaregiverLoginResponse)
def admin_select_household(
    payload: AdminSelectHouseholdRequest,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    try:
        return select_admin_household(
            db, credentials.credentials if credentials else "",
            payload.household_id, settings,
        )
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=401, detail="Invalid or expired selection credential.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
