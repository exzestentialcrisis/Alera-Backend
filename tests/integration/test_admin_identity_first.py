from datetime import timedelta
from uuid import uuid4

import pytest

from app.auth.security import (
    create_admin_selection_token, decode_access_token, hash_password,
)
from app.core.time import utc_now
from app.households.model import HouseholdStatus
from app.users.model import AccountStatus, User, UserRole
from tests.integration.test_admin_dashboard_m1a import (
    HOUSEHOLDS, SWITCH, roster, scope, web_admin_session,
)
from tests.integration.test_caregiver_auth import JWT_SECRET, api_app, login, request
from tests.integration.test_patient_creation import headers

pytestmark = pytest.mark.integration
LOGIN = "/api/v1/auth/admin/login"
SELECT = "/api/v1/auth/admin/select-household"


def authenticate(app, email, password="admin-password"):
    return request(app, "POST", LOGIN, json={"email": email, "password": password})


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def exchange(app, token, household_id):
    return request(app, "POST", SELECT, headers=bearer(token),
                   json={"household_id": str(household_id)})


def test_identity_first_then_scoped_selection_and_switch(api_app, scope):
    admin, first, second = (scope[k] for k in ("admin", "first", "second"))
    sign_in = authenticate(api_app, "  " + admin.email.upper() + "  ")
    assert sign_in.status_code == 200
    assert sign_in.headers["cache-control"] == "no-store"
    body = sign_in.json()
    assert set(body) == {"actor", "households", "selection_token", "expires_at"}
    assert body["actor"] == {
        "user_id": str(admin.user_id), "full_name": admin.full_name, "role": "CARE_ADMIN",
    }
    assert body["households"] == [
        {"household_id": str(first.household_id), "household_name": "Alpha"},
        {"household_id": str(second.household_id), "household_name": "Beta"},
    ]
    chosen = exchange(api_app, body["selection_token"], second.household_id)
    assert chosen.status_code == 200
    assert chosen.headers["cache-control"] == "no-store"
    result = chosen.json()
    assert set(result) == {"access_token", "token_type", "expires_at", "actor"}
    assert result["actor"] == {
        "user_id": str(admin.user_id), "full_name": admin.full_name, "role": "CARE_ADMIN",
        "household_id": str(second.household_id), "household_name": "Beta",
        "household_code": second.household_code, "patient_id": None,
    }
    assert result["token_type"] == "bearer"
    claims = decode_access_token(result["access_token"], secret=JWT_SECRET)
    assert claims["household_id"] == str(second.household_id)
    auth = bearer(result["access_token"])
    assert request(api_app, "GET", roster(first), headers=auth).status_code == 403
    listing = request(api_app, "GET", roster(second), headers=auth)
    assert listing.status_code == 200
    assert [r["patient_id"] for r in listing.json()["items"]] == [
        str(scope["second_patient"].patient_id)
    ]
    assert request(api_app, "GET", "/api/v1/patients", headers=auth).status_code == 403
    switched = request(api_app, "POST", SWITCH, headers=auth,
                       json={"household_id": str(first.household_id)})
    assert switched.status_code == 200
    assert switched.json()["actor"]["household_id"] == str(first.household_id)
    # Stateless replay is intentionally documented; no token store is added.
    assert exchange(api_app, body["selection_token"], first.household_id).status_code == 200


@pytest.mark.parametrize("count", [0, 1])
def test_zero_or_one_eligible_household(api_app, db_session, scope, count):
    scope["second"].household_status = HouseholdStatus.INACTIVE
    if count == 0:
        scope["first"].archived_at = utc_now()
    db_session.commit()
    response = authenticate(api_app, scope["admin"].email)
    assert response.status_code == 200
    body = response.json()
    assert "access_token" not in body
    expected = [{"household_id": str(scope["first"].household_id),
                 "household_name": "Alpha"}] if count else []
    assert body["households"] == expected
    selected = exchange(api_app, body["selection_token"], scope["first"].household_id)
    assert selected.status_code == (200 if count else 403)


@pytest.mark.parametrize("case", [
    "unknown", "bad_password", "caregiver", "patient", "disabled", "inactive",
    "archived", "passwordless", "ambiguous",
])
def test_generic_login_denials(api_app, db_session, scope, case):
    user = scope["admin"]
    email, password = user.email, "admin-password"
    if case == "unknown":
        email = "unknown@example.invalid"
    elif case == "bad_password":
        password = "incorrect"
    elif case in {"caregiver", "patient"}:
        user = scope["caregiver" if case == "caregiver" else "patient_user"]
        user.email = email = f"{case}@example.invalid"
        user.password_hash = hash_password(password)
    elif case in {"disabled", "inactive", "archived"}:
        user.account_status = AccountStatus[case.upper()]
    elif case == "passwordless":
        user.password_hash = None
    elif case == "ambiguous":
        db_session.add(User(full_name="Duplicate Demo", email=email.upper(),
                            role=UserRole.CARE_ADMIN, password_hash=hash_password(password)))
    db_session.commit()
    response = authenticate(api_app, email, password)
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid email or password."}
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("target", ["foreign", "inactive", "archived", "missing"])
def test_selection_denies_unavailable_targets(api_app, scope, target):
    token = authenticate(api_app, scope["admin"].email).json()["selection_token"]
    target_id = uuid4() if target == "missing" else scope[target].household_id
    response = exchange(api_app, token, target_id)
    assert response.status_code == 403
    assert response.json() == {"detail": "Household access unavailable."}
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("change", ["role", "disabled", "ownership", "archived", "inactive"])
def test_selection_rechecks_current_permissions(api_app, db_session, scope, change):
    token = authenticate(api_app, scope["admin"].email).json()["selection_token"]
    admin, target = scope["admin"], scope["first"]
    if change == "role":
        admin.role = UserRole.CAREGIVER
    elif change == "disabled":
        admin.account_status = AccountStatus.DISABLED
    elif change == "ownership":
        target.created_by_user_id = scope["other_admin"].user_id
    elif change == "archived":
        target.archived_at = utc_now()
    else:
        target.household_status = HouseholdStatus.INACTIVE
    db_session.commit()
    response = exchange(api_app, token, target.household_id)
    assert response.status_code == (401 if change in {"role", "disabled"} else 403)
    assert response.headers["cache-control"] == "no-store"


def test_selection_credential_rejected_by_protected_routes(api_app, scope):
    token = authenticate(api_app, scope["admin"].email).json()["selection_token"]
    auth = bearer(token)
    patient_id = scope["patient"].patient_id
    for path in [
        "/_test/current-actor", HOUSEHOLDS, roster(scope["first"]),
        "/api/v1/patients", f"/api/v1/patients/{patient_id}/monitoring-devices",
        "/api/v1/alerts", "/api/v1/health-events/history?metric_type=HEART_RATE",
        f"/api/v1/reminder-templates?patient_id={patient_id}&limit=1",
    ]:
        assert request(api_app, "GET", path, headers=auth).status_code == 401, path
    assert request(api_app, "POST", SWITCH, headers=auth,
                   json={"household_id": str(scope["first"].household_id)}).status_code == 401
    assert request(api_app, "POST", "/api/v1/devices/fcm-token", headers=auth,
                   json={"token": "synthetic-token", "platform": "ANDROID"}).status_code == 401


@pytest.mark.parametrize("kind", ["missing", "expired", "tampered", "access"])
def test_selection_rejects_invalid_credentials(api_app, scope, kind):
    admin, target = scope["admin"], scope["first"]
    if kind == "missing":
        response = request(api_app, "POST", SELECT, json={"household_id": str(target.household_id)})
    else:
        if kind == "expired":
            token, _ = create_admin_selection_token(
                user_id=admin.user_id, secret=JWT_SECRET, now=utc_now()-timedelta(minutes=6),
            )
        elif kind == "tampered":
            token = authenticate(api_app, admin.email).json()["selection_token"]
            head, payload, signature = token.split(".")
            token = ".".join((head, payload, ("A" if signature[0] != "A" else "B") + signature[1:]))
        else:
            token = web_admin_session(api_app, admin, target).json()["access_token"]
        response = exchange(api_app, token, target.household_id)
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid or expired selection credential."}
    assert response.headers["cache-control"] == "no-store"


def test_validation_is_redacted_and_does_not_accept_household_code(api_app, scope):
    invalid = request(api_app, "POST", LOGIN, json={
        "email": scope["admin"].email, "password": "x" * 1025,
        "household_code": scope["first"].household_code,
    })
    assert invalid.status_code == 422
    assert invalid.json() == {"detail": "Invalid request."}
    assert invalid.headers["cache-control"] == "no-store"
    token = authenticate(api_app, scope["admin"].email).json()["selection_token"]
    invalid = request(api_app, "POST", SELECT, headers=bearer(token),
                      json={"household_id": "invalid", "selection_token": token})
    assert invalid.status_code == 422
    assert invalid.json() == {"detail": "Invalid request."}
    assert invalid.headers["cache-control"] == "no-store"


def test_existing_mobile_caregiver_and_patient_bearers_remain_valid(api_app, db_session, scope):
    caregiver = scope["caregiver"]
    caregiver.email = "caregiver-mobile@example.invalid"
    caregiver.password_hash = hash_password("mobile-fixture")
    db_session.commit()
    response = login(api_app, scope["first"].household_code, caregiver.email, "mobile-fixture")
    assert response.status_code == 200
    assert response.json()["actor"]["role"] == "CAREGIVER"
    auth = bearer(response.json()["access_token"])
    assert request(api_app, "GET", "/api/v1/patients", headers=auth).status_code == 200
    assert request(api_app, "GET", "/api/v1/health-events/history",
                   headers=headers(scope["patient_user"], scope["first"]),
                   params={"metric_type": "HEART_RATE"}).status_code == 200


def test_legacy_admin_bearer_expiry_and_switch_contract(api_app, scope):
    # Construct synthetic legacy tokens with the same existing JWT format;
    # the retired password endpoint cannot issue them anymore.
    from app.auth.security import create_access_token

    admin, first, second = (scope[k] for k in ("admin", "first", "second"))
    issued = utc_now()
    token, expires = create_access_token(
        user_id=admin.user_id, household_id=first.household_id,
        secret=JWT_SECRET, expires_minutes=1, now=issued,
    )
    auth = bearer(token)
    assert request(api_app, "GET", HOUSEHOLDS, headers=auth).status_code == 200
    assert request(api_app, "GET", roster(second), headers=auth).status_code == 403
    assert request(api_app, "GET", "/api/v1/auth/caregiver/session", headers=auth).status_code == 403
    switched = request(api_app, "POST", SWITCH, headers=auth,
                       json={"household_id": str(second.household_id)})
    assert switched.status_code == 200
    claims = decode_access_token(switched.json()["access_token"], secret=JWT_SECRET)
    assert claims["household_id"] == str(second.household_id)
    assert claims["exp"] > int(expires.timestamp())
    assert request(api_app, "GET", roster(second),
                   headers=bearer(switched.json()["access_token"])).status_code == 200
    expired, _ = create_access_token(
        user_id=admin.user_id, household_id=first.household_id,
        secret=JWT_SECRET, expires_minutes=1, now=issued-timedelta(minutes=2),
    )
    assert request(api_app, "GET", HOUSEHOLDS, headers=bearer(expired)).status_code == 401
    assert request(api_app, "POST", SWITCH, headers=bearer(expired),
                   json={"household_id": str(second.household_id)}).status_code == 401
