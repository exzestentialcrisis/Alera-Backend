import base64
import json
from email import policy
from email.parser import BytesParser
from urllib.parse import parse_qs

import httpx
import pytest

from app.core.config import Settings
from app.notifications import onboarding_email as delivery

# Deliberately noncredential placeholders; no actual OAuth material.
CONFIG = dict(onboarding_email_enabled=True, gmail_sender=delivery.DEDICATED_SENDER,
              gmail_client_id="mock-id", gmail_client_secret="mock-secret",
              gmail_refresh_token="mock-refresh")
TOKEN = dict(access_token="mock-access", token_type="Bearer", expires_in=3600,
             scope=delivery.SEND_SCOPE)
RECIPIENT = "fictional@example.invalid"
ARGS = dict(email=RECIPIENT, household_code="QA00-TEST", temporary_password="synthetic-only-value")


@pytest.mark.parametrize("changes", [
    {"onboarding_email_enabled": False}, {"gmail_sender": None},
    {"gmail_sender": "other@example.invalid"}, {"gmail_client_id": None},
    {"gmail_client_secret": ""}, {"gmail_refresh_token": " "},
])
def test_disabled_or_incomplete_config_never_constructs_transport(monkeypatch, changes):
    settings = Settings(**(CONFIG | changes))
    monkeypatch.setattr(delivery, "get_settings", lambda: settings)
    assert delivery.get_onboarding_email_transport() is None
    with pytest.raises(delivery.OnboardingDeliveryError, match="unavailable"):
        delivery.GmailOnboardingEmailTransport(settings)
    assert "mock-secret" not in repr(settings)
    assert "mock-refresh" not in repr(settings)


def adapter(handler):
    return delivery.GmailOnboardingEmailTransport(
        Settings(**CONFIG), http_transport=httpx.MockTransport(handler))


def test_refresh_and_send_single_plaintext_registered_recipient(monkeypatch):
    settings = Settings(**CONFIG)
    monkeypatch.setattr(delivery, "get_settings", lambda: settings)
    assert isinstance(delivery.get_onboarding_email_transport(), delivery.GmailOnboardingEmailTransport)
    calls = []

    def handler(req):
        calls.append(req)
        assert req.method == "POST"
        assert all(value == 5.0 for value in req.extensions["timeout"].values())
        if str(req.url) == delivery.TOKEN_URL:
            assert parse_qs(req.content.decode()) == {
                "client_id": ["mock-id"], "client_secret": ["mock-secret"],
                "refresh_token": ["mock-refresh"], "grant_type": ["refresh_token"],
                "scope": [delivery.SEND_SCOPE],
            }
            return httpx.Response(200, json=TOKEN)
        assert str(req.url) == delivery.SEND_URL
        assert req.headers["Authorization"] == "Bearer mock-access"
        raw = json.loads(req.content)
        assert set(raw) == {"raw"}
        msg = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw["raw"]))
        assert msg["From"].addresses[0].addr_spec == delivery.DEDICATED_SENDER
        assert msg["From"].addresses[0].display_name == "Alera Care"
        assert len(msg["To"].addresses) == 1 and msg["To"].addresses[0].addr_spec == RECIPIENT
        assert msg["Cc"] is None and msg["Bcc"] is None
        assert not msg.is_multipart() and msg.get_content_type() == "text/plain"
        content = msg.get_content()
        for value in (*ARGS.values(), "Account Information Setup", "12 characters", "sign in again"):
            assert value in content
        assert "mock-access" not in content
        return httpx.Response(200, json={"id": "mock-message"})

    transport = adapter(handler)
    # A fresh refresh on each explicit send; no persistent/cache token.
    transport.send_temporary_credentials(**ARGS)
    transport.send_temporary_credentials(**ARGS)
    assert [str(r.url) for r in calls] == [delivery.TOKEN_URL, delivery.SEND_URL] * 2


@pytest.mark.parametrize("response", [
    (400, {"error": "invalid_grant", "error_description": "PRIVATE"}),
    (429, {"error": "PRIVATE"}), (302, {}),
    (200, {"access_token": "PRIVATE"}),
    (200, TOKEN | {"scope": delivery.SEND_SCOPE + " https://mail.google.com/"}),
    (200, TOKEN | {"access_token": "PRIVATE\r\ninjection"}),
    (200, TOKEN | {"expires_in": 0}), (200, []),
])
def test_oauth_failure_no_send(response, caplog):
    calls = []
    def handler(req):
        calls.append(str(req.url))
        return httpx.Response(response[0], json=response[1], headers={"Location": "https://example.invalid/"})
    with pytest.raises(delivery.OnboardingDeliveryError, match="^oauth_unavailable$") as exc:
        adapter(handler).send_temporary_credentials(**ARGS)
    assert calls == [delivery.TOKEN_URL]
    assert "PRIVATE" not in str(exc.value) + caplog.text
    assert "mock-refresh" not in caplog.text


@pytest.mark.parametrize("status,body,error", [
    (401, {"error": "PRIVATE"}, "send_rejected"),
    (403, {"error": "PRIVATE"}, "send_rejected"),
    (429, {"error": "PRIVATE"}, "rate_limited"),
    (503, {"error": "PRIVATE"}, "send_unknown"),
    (302, {}, "send_rejected"),
    (200, {"id": ""}, "send_unknown"),
    (200, [], "send_unknown"),
    (200, None, "send_unknown"),
])
def test_no_send_replay_on_rejection_or_uncertainty(status, body, error, caplog):
    calls = []
    def handler(req):
        calls.append(str(req.url))
        if str(req.url) == delivery.TOKEN_URL:
            return httpx.Response(200, json=TOKEN)
        if body is None:
            return httpx.Response(status, content=b"PRIVATE malformed")
        return httpx.Response(status, json=body, headers={"Location": "https://example.invalid/"})
    with pytest.raises(delivery.OnboardingDeliveryError, match="^" + error + "$") as exc:
        adapter(handler).send_temporary_credentials(**ARGS)
    assert calls == [delivery.TOKEN_URL, delivery.SEND_URL]
    for private in ("PRIVATE", "mock-access", "mock-secret", ARGS["temporary_password"], RECIPIENT):
        assert private not in str(exc.value) + caplog.text


@pytest.mark.parametrize("stage", ["refresh", "send"])
def test_timeout_does_not_retry(stage, caplog):
    calls = []
    def handler(req):
        calls.append(str(req.url))
        if stage == "refresh" or str(req.url) == delivery.SEND_URL:
            raise httpx.ReadTimeout("PRIVATE", request=req)
        return httpx.Response(200, json=TOKEN)
    with pytest.raises(delivery.OnboardingDeliveryError, match="oauth_unavailable" if stage == "refresh" else "send_unknown"):
        adapter(handler).send_temporary_credentials(**ARGS)
    assert calls == ([delivery.TOKEN_URL] if stage == "refresh" else [delivery.TOKEN_URL, delivery.SEND_URL])
    assert "PRIVATE" not in caplog.text


@pytest.mark.parametrize("recipient", ["a@example.invalid,b@example.invalid", "a@example.invalid\r\nBcc: b@example.invalid",
                                        "Display <a@example.invalid>", "a@example.invalid (comment)"])
def test_only_one_registered_mailbox(recipient):
    calls = []
    def handler(req):
        calls.append(req)
        raise AssertionError("unexpected request")
    with pytest.raises(delivery.OnboardingDeliveryError, match="invalid_recipient"):
        adapter(handler).send_temporary_credentials(**(ARGS | {"email": recipient}))
    assert calls == []
