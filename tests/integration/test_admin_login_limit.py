"""Real PostgreSQL admission tests; no production requests or credentials."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Lock

import pytest
from sqlalchemy import event, func, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.auth import admin_identity, admin_login_limit
from app.auth.admin_login_budget_model import AdminLoginBudget
from app.auth.security import hash_password
from app.core.config import Settings, get_settings
from app.db.database import get_db
from app.household_access.service import issue_access_code
from app.main import create_app
from tests.integration.test_admin_dashboard_m1a import scope
from tests.integration.test_admin_identity_first import authenticate, exchange, LOGIN
from tests.integration.test_caregiver_auth import JWT_SECRET, api_app, login, request

pytestmark = pytest.mark.integration
TABLE = AdminLoginBudget.__table__


def configure(app, **overrides):
    settings = app.state.settings.model_copy(update=overrides)
    app.dependency_overrides[get_settings] = lambda: settings
    return settings


def rows(engine):
    with engine.connect() as conn:
        return {r.bucket_key: r for r in conn.execute(select(TABLE))}


def expire(engine, *keys):
    with engine.begin() as conn:
        conn.execute(update(TABLE).where(TABLE.c.bucket_key.in_(keys)).values(
            expires_at=func.clock_timestamp() - timedelta(seconds=1)
        ))


def assert_limited(response, maximum):
    assert response.status_code == 429
    assert response.json() == {"detail": "Too many login attempts. Try again later."}
    assert response.headers["cache-control"] == "no-store"
    assert 1 <= int(response.headers["retry-after"]) <= maximum
    assert "www-authenticate" not in response.headers


@pytest.mark.parametrize("kind", ["known", "unknown", "invalid", "nul"])
def test_normalized_identity_budget_before_scrypt_and_generic_denial(
    api_app, scope, integration_engine, monkeypatch, kind
):
    configure(api_app, admin_login_identity_limit=2)
    email = {
        "known": scope["admin"].email,
        "unknown": "unknown@example.invalid",
        "invalid": "not-an-email",
        "nul": "invalid\x00@example.invalid",
    }[kind]
    calls = []
    original = admin_identity.verify_password

    def verify(password, encoded):
        calls.append(encoded)
        return original(password, encoded)

    monkeypatch.setattr(admin_identity, "verify_password", verify)
    for identity in (email, " " + email.upper() + " "):
        response = authenticate(api_app, identity, "wrong-password")
        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid email or password."}
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["www-authenticate"] == "Bearer"
    key = admin_login_limit.identity_bucket(email, JWT_SECRET)
    before = rows(integration_engine)
    assert set(before) == {"service", key}
    assert len(key) == 64 and email not in key
    assert before[key].attempts == before["service"].attempts == 2
    for _ in range(2):
        assert_limited(authenticate(api_app, email), 300)
    after = rows(integration_engine)
    assert after == before
    assert len(calls) == 2
    if kind != "known":
        assert calls == [admin_identity._DUMMY_HASH] * 2
    # A blocked identity doesn't consume additional global admission slots.
    assert authenticate(api_app, "separate@example.invalid").status_code == 401
    assert rows(integration_engine)["service"].attempts == 3


def test_success_consumes_budget_and_recovery_does_not_change_account(
    api_app, scope, integration_engine
):
    configure(api_app, admin_login_identity_limit=2)
    admin = scope["admin"]
    email, original_hash, original_status = admin.email, admin.password_hash, admin.account_status
    first = authenticate(api_app, email)
    assert first.status_code == 200
    assert authenticate(api_app, email).status_code == 200
    assert_limited(authenticate(api_app, email), 300)
    # An already issued selection credential is not affected by this limiter.
    assert exchange(api_app, first.json()["selection_token"], scope["first"].household_id).status_code == 200
    key = admin_login_limit.identity_bucket(email, JWT_SECRET)
    expire(integration_engine, key)
    assert authenticate(api_app, email).status_code == 200
    after = rows(integration_engine)
    assert after[key].attempts == 1
    assert after["service"].attempts == 3
    with Session(integration_engine) as independent:
        persisted = independent.get(type(admin), admin.user_id)
        assert persisted.password_hash == original_hash
        assert persisted.account_status == original_status


def test_shared_budget_ignores_forwarded_ips_and_does_not_grow_on_denials(
    api_app, integration_engine, monkeypatch
):
    configure(api_app, admin_login_service_limit=3)
    calls = []

    def verify(*args):
        calls.append(True)
        return False

    monkeypatch.setattr(admin_identity, "verify_password", verify)
    for index in range(3):
        result = request(api_app, "POST", LOGIN,
                         headers={"X-Forwarded-For": f"192.0.2.{index+1}"},
                         json={"email": f"synthetic-{index}@example.invalid", "password": "wrong"})
        assert result.status_code == 401
    before = rows(integration_engine)
    assert len(before) == 4
    for index in range(12):
        result = request(api_app, "POST", LOGIN,
                         headers={"X-Forwarded-For": f"198.51.100.{index+1}", "X-Real-IP": "203.0.113.1"},
                         json={"email": f"blocked-{index}@example.invalid", "password": "wrong"})
        assert_limited(result, 60)
    assert rows(integration_engine) == before
    assert len(calls) == 3

    # Simulate elapsed windows in the disposable database, not a real wait.
    expire(integration_engine, *before)
    assert authenticate(api_app, "new@example.invalid").status_code == 401
    recovered = rows(integration_engine)
    assert set(recovered) == {"service", admin_login_limit.identity_bucket("new@example.invalid", JWT_SECRET)}
    assert recovered["service"].attempts == 1


def test_global_expiry_does_not_clear_identity_budget(api_app, integration_engine):
    configure(api_app, admin_login_identity_limit=1, admin_login_service_limit=1)
    email = "unknown@example.invalid"
    assert authenticate(api_app, email).status_code == 401
    expire(integration_engine, "service")
    assert_limited(authenticate(api_app, email), 300)
    assert "service" not in rows(integration_engine)
    assert authenticate(api_app, "different@example.invalid").status_code == 401


def test_budget_commit_visible_and_advisory_lock_released_before_hash(
    api_app, integration_engine, monkeypatch
):
    email = "unknown@example.invalid"
    key = admin_login_limit.identity_bucket(email, JWT_SECRET)

    def verify(*args):
        with integration_engine.begin() as conn:
            assert conn.execute(text(
                "SELECT pg_try_advisory_xact_lock(1095517522, 1295140864)"
            )).scalar_one() is True
            assert conn.execute(select(TABLE.c.attempts).where(TABLE.c.bucket_key == key)).scalar_one() == 1
            assert conn.execute(select(TABLE.c.attempts).where(TABLE.c.bucket_key == "service")).scalar_one() == 1
        return False

    monkeypatch.setattr(admin_identity, "verify_password", verify)
    assert authenticate(api_app, email).status_code == 401


@pytest.mark.parametrize("shared_identity", [True, False])
def test_concurrent_requests_across_independent_apps_and_sessions(
    db_session, integration_engine, monkeypatch, shared_identity
):
    # Both apps share only PostgreSQL and configuration, not Python limiter state.
    settings = Settings(
        environment="testing", alera_jwt_secret=JWT_SECRET,
        admin_login_identity_limit=2 if shared_identity else 5,
        admin_login_service_limit=30 if shared_identity else 3,
    )
    apps = [create_app(settings), create_app(settings)]

    def independent_db():
        with Session(integration_engine) as db:
            yield db

    for app in apps:
        app.dependency_overrides[get_db] = independent_db
    count = 8
    barrier = Barrier(count)
    mutex = Lock()
    calls = []

    def verify(*args):
        with mutex:
            calls.append(True)
        return False

    monkeypatch.setattr(admin_identity, "verify_password", verify)

    def attempt(index):
        email = "same@example.invalid" if shared_identity else f"identity-{index}@example.invalid"
        barrier.wait(timeout=10)
        return authenticate(apps[index % 2], email)

    with ThreadPoolExecutor(max_workers=count) as executor:
        responses = list(executor.map(attempt, range(count)))
    admitted = 2 if shared_identity else 3
    assert sorted(r.status_code for r in responses) == [401] * admitted + [429] * (count - admitted), [
        (r.status_code, r.text) for r in responses
    ]
    assert len(calls) == admitted
    for response in responses:
        if response.status_code == 429:
            assert_limited(response, 300 if shared_identity else 60)
    persisted = rows(integration_engine)
    assert persisted["service"].attempts == admitted
    assert len(persisted) == (2 if shared_identity else admitted + 1)


def test_new_app_respects_persisted_budget(api_app, integration_engine):
    configure(api_app, admin_login_identity_limit=1)
    email = "persistent@example.invalid"
    assert authenticate(api_app, email).status_code == 401
    replacement = create_app(Settings(
        environment="testing", alera_jwt_secret=JWT_SECRET, admin_login_identity_limit=1,
    ))

    def independent_db():
        with Session(integration_engine) as db:
            yield db

    replacement.dependency_overrides[get_db] = independent_db
    assert_limited(authenticate(replacement, email), 300)


@pytest.mark.parametrize("phase", ["statement", "commit"])
def test_limiter_db_failure_is_sanitized_and_never_authenticates(
    api_app, integration_engine, monkeypatch, phase
):
    email = "failure@example.invalid"
    calls = []

    def verify(*args):
        calls.append(True)
        return False

    monkeypatch.setattr(admin_identity, "verify_password", verify)

    def fail_statement(conn, cursor, statement, parameters, context, executemany):
        if "INSERT INTO admin_login_budgets" in statement:
            raise OperationalError("private statement", {"private": email}, RuntimeError("private failure"))

    def fail_commit(conn):
        raise OperationalError("private commit", {}, RuntimeError("private failure"))

    name, listener = ("before_cursor_execute", fail_statement) if phase == "statement" else ("commit", fail_commit)
    event.listen(integration_engine, name, listener)
    try:
        result = authenticate(api_app, email)
    finally:
        event.remove(integration_engine, name, listener)
    assert result.status_code == 503
    assert result.json() == {"detail": "Administrative login temporarily unavailable."}
    assert result.headers["cache-control"] == "no-store"
    assert calls == []
    # Test failure is injected before commit applies, so no partial reservation.
    assert rows(integration_engine) == {}
    assert authenticate(api_app, email).status_code == 401
    assert len(calls) == 1


def test_busy_limiter_fails_closed_without_waiting_for_password_hash(
    api_app, integration_engine, monkeypatch
):
    def unexpected(*args):
        pytest.fail("Password verification must not run during limiter failure")

    monkeypatch.setattr(admin_identity, "verify_password", unexpected)
    with integration_engine.begin() as conn:
        conn.execute(text(admin_login_limit._LOCK))
        result = authenticate(api_app, "busy@example.invalid")
    assert result.status_code == 503
    assert result.json() == {"detail": "Administrative login temporarily unavailable."}
    assert result.headers["cache-control"] == "no-store"
    assert rows(integration_engine) == {}


def test_missing_key_fails_closed_and_validation_contract_is_unchanged(
    api_app, integration_engine, monkeypatch
):
    configure(api_app, alera_jwt_secret=None)

    def unexpected(*args):
        pytest.fail("Password verification must not run without a limiter key")

    monkeypatch.setattr(admin_identity, "verify_password", unexpected)
    result = authenticate(api_app, "unknown@example.invalid")
    assert result.status_code == 503
    assert result.headers["cache-control"] == "no-store"
    invalid = request(api_app, "POST", LOGIN, json={"email": "x", "password": ""})
    assert invalid.status_code == 422
    assert invalid.json() == {"detail": "Invalid request."}
    assert invalid.headers["cache-control"] == "no-store"
    assert rows(integration_engine) == {}


def test_exhausted_admin_budget_does_not_affect_mobile_auth(
    api_app, db_session, scope, integration_engine, monkeypatch
):
    configure(api_app, admin_login_service_limit=1)
    caregiver = scope["caregiver"]
    caregiver.email = "mobile@example.invalid"
    caregiver.password_hash = hash_password("mobile-password")
    _, readable = issue_access_code(db_session, scope["patient"].patient_id, scope["admin"], 24)
    db_session.commit()
    assert authenticate(api_app, "unknown@example.invalid").status_code == 401
    assert_limited(authenticate(api_app, scope["admin"].email), 60)
    assert login(api_app, scope["first"].household_code, caregiver.email, "mobile-password").status_code == 200
    patient = request(api_app, "POST", "/api/v1/auth/patient/access", json={"access_code": readable})
    assert patient.status_code == 200
    # The alternate endpoint cannot verify an admin password or issue a token
    # even when the web budget is exhausted.
    from app.auth import service

    def unexpected(*args, **kwargs):
        pytest.fail("Retired admin login must not verify passwords or issue tokens")

    monkeypatch.setattr(service, "verify_password", unexpected)
    monkeypatch.setattr(service, "create_access_token", unexpected)
    for password in ("admin-password", "wrong-password"):
        denied = login(api_app, scope["first"].household_code, scope["admin"].email, password)
        assert denied.status_code == 401
        assert denied.json() == {"detail": "Invalid household code, email, or password."}
        assert denied.headers["cache-control"] == "no-store"
        assert denied.headers["www-authenticate"] == "Bearer"
    assert rows(integration_engine)["service"].attempts == 1
    assert_limited(authenticate(api_app, scope["admin"].email), 60)
    expire(integration_engine, "service")
    assert authenticate(api_app, scope["admin"].email).status_code == 200
