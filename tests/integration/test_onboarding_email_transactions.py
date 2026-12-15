"""Exercise actual committed PostgreSQL state with mocked provider I/O only."""

from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.admin.assignment_schema import CaregiverDeactivation
from app.admin.assignment_service import deactivate_caregiver
from app.admin.caregiver_service import resend_managed_credentials
from app.admin.dependencies import AdminContext
from app.auth.caregiver_setup import complete_setup
from app.auth.errors import AuthenticationError
from app.auth.security import verify_password
from app.core.config import Settings
from app.household_access.model import ManagedCaregiverMembership
from app.households.model import Household
from app.notifications.onboarding_email import (
    DEDICATED_SENDER, SEND_SCOPE, TOKEN_URL, SEND_URL,
    GmailOnboardingEmailTransport, get_onboarding_email_transport,
)
from app.users.model import AccountStatus, User
from tests.integration.test_managed_caregiver_onboarding import (
    INPUT, NEW, SETTINGS, create, pending, resend, setup, transport, institutional,
)
from tests.integration.test_admin_dashboard_m1a import scope
from tests.integration.test_caregiver_auth import api_app, login

pytestmark = pytest.mark.integration


class CallbackTransport:
    def __init__(self, callback):
        self.callback = callback
        self.calls = 0
        self.error = None

    def send_temporary_credentials(self, **kwargs):
        self.calls += 1
        try:
            self.callback(**kwargs)
        except Exception as exc:
            self.error = exc
            raise


def member_by_email(db, email=INPUT["email"]):
    return db.execute(select(User, ManagedCaregiverMembership)
        .join(ManagedCaregiverMembership, ManagedCaregiverMembership.user_id == User.user_id)
        .where(User.email == email)).one()


def test_committed_blocked_state_visible_before_mocked_gmail_send(api_app, db_session, institutional, integration_engine):
    seen = []
    def handler(req):
        # No active transaction on the originating request during either HTTP call.
        assert not db_session.in_transaction()
        with Session(integration_engine) as other:
            user, member = member_by_email(other)
            assert member.delivery_status == "FAILED"
            assert user.account_status is AccountStatus.INACTIVE
            # Prove locks released using NOWAIT against the same rows.
            other.scalar(select(User).where(User.user_id == user.user_id).with_for_update(nowait=True))
            other.scalar(select(ManagedCaregiverMembership).where(
                ManagedCaregiverMembership.user_id == user.user_id).with_for_update(nowait=True))
            other.scalar(select(Household).where(Household.household_id == member.household_id).with_for_update(nowait=True))
            seen.append(member.credential_revision)
        if str(req.url) == TOKEN_URL:
            return httpx.Response(200, json={"access_token": "mock-access", "token_type": "Bearer",
                                              "expires_in": 3600, "scope": SEND_SCOPE})
        assert str(req.url) == SEND_URL
        return httpx.Response(200, json={"id": "mock-accepted"})

    adapter = GmailOnboardingEmailTransport(Settings(onboarding_email_enabled=True,
        gmail_sender=DEDICATED_SENDER, gmail_client_id="mock-id", gmail_client_secret="mock-secret",
        gmail_refresh_token="mock-refresh"), http_transport=httpx.MockTransport(handler))
    api_app.dependency_overrides[get_onboarding_email_transport] = lambda: adapter
    result = create(api_app, institutional)
    assert result.status_code == 201
    row = result.json()
    assert row["delivery_status"] == "SENT"
    assert seen == [UUID(row["credential_revision"])] * 2
    assert not db_session.in_transaction()


@pytest.mark.parametrize("phase", [1, 2])
def test_create_commit_failure_never_unlocks_unconfirmed_revision(api_app, db_session, institutional, integration_engine, monkeypatch, phase):
    real_commit = db_session.commit
    attempts = 0
    sends = []
    def commit():
        nonlocal attempts
        attempts += 1
        if attempts == phase:
            raise RuntimeError("private database failure")
        return real_commit()
    def send(**kwargs):
        sends.append(verify_password(kwargs["temporary_password"], member_hash()))
    def member_hash():
        with Session(integration_engine) as other:
            return member_by_email(other)[0].password_hash
    fake = CallbackTransport(send)
    api_app.dependency_overrides[get_onboarding_email_transport] = lambda: fake
    monkeypatch.setattr(db_session, "commit", commit)
    result = create(api_app, institutional)
    assert result.status_code == 503
    assert "private database failure" not in result.text
    assert sends == ([] if phase == 1 else [True])
    with Session(integration_engine) as other:
        user = other.scalar(select(User).where(User.email == INPUT["email"]))
        if phase == 1:
            assert user is None
        else:
            assert user.account_status is AccountStatus.INACTIVE
            assert other.get(ManagedCaregiverMembership, user.user_id).delivery_status == "FAILED"


def test_resend_final_commit_failure_invalidates_old_bootstrap(api_app, db_session, institutional, transport, integration_engine, monkeypatch):
    row, old, boot = pending(api_app, institutional, transport)
    real_commit = db_session.commit
    attempts = 0
    def commit():
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise RuntimeError("private final commit failure")
        return real_commit()
    monkeypatch.setattr(db_session, "commit", commit)
    result = resend(api_app, institutional, row)
    monkeypatch.setattr(db_session, "commit", real_commit)
    assert result.status_code == 503
    assert "private final commit failure" not in result.text
    with Session(integration_engine) as other:
        user, member = member_by_email(other)
        assert member.credential_revision != UUID(row["credential_revision"])
        assert member.delivery_status == "FAILED"
        assert verify_password(transport.messages[-1][2], user.password_hash)
        revision = str(member.credential_revision)
    assert setup(api_app, boot).status_code == 401
    for temp in (old, transport.messages[-1][2]):
        assert login(api_app, institutional["first"].household_code, row["email"], temp).status_code == 401
    recovered = resend(api_app, institutional, row | {"credential_revision": revision})
    assert recovered.status_code == 200 and recovered.json()["delivery_status"] == "SENT"


@pytest.mark.parametrize("interleave", ["resend", "deactivate", "setup"])
def test_inflight_acceptance_cannot_overwrite_newer_state(api_app, db_session, institutional, transport, integration_engine, interleave):
    row, _, boot = pending(api_app, institutional, transport)
    uid, hid, aid = UUID(row["user_id"]), institutional["first"].household_id, institutional["admin"].user_id
    observed = {}
    def while_inflight(**kwargs):
        assert not db_session.in_transaction()
        with Session(integration_engine, expire_on_commit=False) as other:
            user, member = member_by_email(other)
            revision = member.credential_revision
            assert revision != UUID(row["credential_revision"])
            assert member.delivery_status == "FAILED"
            assert verify_password(kwargs["temporary_password"], user.password_hash)
            # The old bootstrap and current blocked password cannot complete setup.
            with pytest.raises(AuthenticationError):
                complete_setup(other, boot, NEW, SETTINGS)
            other.rollback()
            household = other.get(Household, hid)
            if interleave == "deactivate":
                ctx = AdminContext(actor=other.get(User, aid), household=household)
                observed["row"] = deactivate_caregiver(other, ctx, hid, uid,
                    CaregiverDeactivation(expected_status="PENDING_SETUP",
                                          expected_credential_revision=revision, confirmed=True))
            else:
                observed["row"] = resend_managed_credentials(other, household, uid, revision, transport)
                if interleave == "setup":
                    # Complete the newer revision, not the still in-flight one.
                    from app.auth.caregiver_setup import create_bootstrap
                    current = other.get(ManagedCaregiverMembership, uid)
                    newer = create_bootstrap(other.get(User, uid), household, current, SETTINGS)
                    observed["setup"] = complete_setup(other, newer["bootstrap_token"], NEW, SETTINGS)
    fake = CallbackTransport(while_inflight)
    api_app.dependency_overrides[get_onboarding_email_transport] = lambda: fake
    result = resend(api_app, institutional, row)
    assert fake.error is None and fake.calls == 1
    assert result.status_code == 409
    with Session(integration_engine) as other:
        user, member = member_by_email(other)
        assert member.credential_revision != UUID(row["credential_revision"])
        if interleave == "deactivate":
            assert user.account_status is AccountStatus.DISABLED and not member.active
            assert member.delivery_status == "FAILED"
        elif interleave == "setup":
            assert user.account_status is AccountStatus.ACTIVE and member.setup_completed_at is not None
            assert verify_password(NEW, user.password_hash)
        else:
            assert member.delivery_status == "SENT"
            assert member.credential_revision == observed["row"]["credential_revision"]
            assert verify_password(transport.messages[-1][2], user.password_hash)
    assert setup(api_app, boot).status_code == 401
