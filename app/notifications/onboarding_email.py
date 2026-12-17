"""Send-only, opt-in onboarding delivery. No provider data in errors or logs."""

import base64
import re
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from typing import Protocol

import httpx

from app.core.config import Settings, get_settings

TOKEN_URL = "https://oauth2.googleapis.com/token"
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
DEDICATED_SENDER = "alera.notifications@gmail.com"
TIMEOUT = httpx.Timeout(5.0)


class OnboardingEmailTransport(Protocol):
    def send_temporary_credentials(self, *, email: str, household_code: str, temporary_password: str) -> None:
        """Return only on accepted delivery submission; raise on failure."""
        ...


class OnboardingDeliveryError(RuntimeError):
    """Only fixed, safe error categories; never wrap provider response text."""


def _configured(settings: Settings) -> bool:
    if not settings.onboarding_email_enabled or settings.gmail_sender != DEDICATED_SENDER:
        return False
    for value in (settings.gmail_client_id, settings.gmail_client_secret, settings.gmail_refresh_token):
        if value is None:
            return False
        raw = value.get_secret_value()
        if not raw or len(raw) > 8192 or not raw.isascii() or any(c.isspace() or not c.isprintable() for c in raw):
            return False
    return True


def _message(email: str, household_code: str, temporary_password: str) -> str:
    # The existing schema is deliberately simple. Parse a single mailbox
    # strictly here; never allow header injection, display names or recipients
    # other than the registered address.
    if any(ord(c) < 32 or ord(c) == 127 for c in email):
        raise OnboardingDeliveryError("invalid_recipient")
    try:
        recipient = Address(addr_spec=email)
        if not recipient.username or not recipient.domain or recipient.addr_spec != email:
            raise ValueError("invalid mailbox")
        msg = EmailMessage(policy=policy.SMTP)
        msg["From"] = Address("Alera Care", addr_spec=DEDICATED_SENDER)
        msg["To"] = recipient
        msg["Subject"] = "Your Alera caregiver account"
        msg.set_content(
            "Your head caregiver has created your Alera caregiver account.\n\n"
            f"Household code: {household_code}\n"
            f"Registered email: {email}\n"
            f"Temporary password: {temporary_password}\n\n"
            "Open the Alera caregiver mobile app and sign in using the details above.\n"
            "Complete Account Information Setup by choosing and confirming a new password "
            "of at least 12 characters, different from your temporary password.\n"
            "Then sign in again using your new password.\n\n"
            "Keep these details private. If replacement credentials are issued, "
            "previous temporary credentials no longer work. If you did not expect "
            "this message or cannot sign in, contact your head caregiver.\n"
        )
        return base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
    except Exception:
        raise OnboardingDeliveryError("invalid_recipient") from None


class GmailOnboardingEmailTransport:
    def __init__(self, settings: Settings, *, http_transport: httpx.BaseTransport | None = None):
        if not _configured(settings):
            raise OnboardingDeliveryError("unavailable")
        self._settings = settings
        # Test seam only. Production uses httpx's normal TLS verification.
        self._http_transport = http_transport

    def _refresh(self, client: httpx.Client) -> str:
        settings = self._settings
        try:
            response = client.post(TOKEN_URL, data={
                "client_id": settings.gmail_client_id.get_secret_value(),
                "client_secret": settings.gmail_client_secret.get_secret_value(),
                "refresh_token": settings.gmail_refresh_token.get_secret_value(),
                "grant_type": "refresh_token",
                "scope": SEND_SCOPE,
            })
            if response.status_code != 200:
                raise OnboardingDeliveryError("oauth_unavailable")
            body = response.json()
            token = body.get("access_token")
            scope = body.get("scope", SEND_SCOPE)
            expiry = body.get("expires_in")
            if (not isinstance(token, str) or not 1 <= len(token) <= 8192
                    or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token)
                    or str(body.get("token_type", "")).lower() != "bearer"
                    or type(expiry) is not int or expiry <= 0
                    or not isinstance(scope, str) or set(scope.split()) != {SEND_SCOPE}):
                raise OnboardingDeliveryError("oauth_unavailable")
            return token
        except Exception:
            raise OnboardingDeliveryError("oauth_unavailable") from None

    def send_temporary_credentials(self, *, email: str, household_code: str, temporary_password: str) -> None:
        if not _configured(self._settings):
            raise OnboardingDeliveryError("unavailable")
        raw = _message(email, household_code, temporary_password)
        # One refresh and at most one send per explicit operation. No cached
        # access token, retries, redirects, environment proxy or alternate URL.
        try:
            with httpx.Client(transport=self._http_transport, timeout=TIMEOUT,
                              follow_redirects=False, trust_env=False) as client:
                token = self._refresh(client)
                try:
                    response = client.post(SEND_URL, headers={"Authorization": "Bearer " + token},
                                           json={"raw": raw})
                except Exception:
                    raise OnboardingDeliveryError("send_unknown") from None
                if response.status_code == 429:
                    raise OnboardingDeliveryError("rate_limited")
                if response.status_code >= 500:
                    raise OnboardingDeliveryError("send_unknown")
                if response.status_code != 200:
                    raise OnboardingDeliveryError("send_rejected")
                try:
                    message_id = response.json().get("id")
                    if not isinstance(message_id, str) or not message_id.strip():
                        raise ValueError("missing acceptance")
                except Exception:
                    raise OnboardingDeliveryError("send_unknown") from None
        except OnboardingDeliveryError:
            raise
        except Exception:
            raise OnboardingDeliveryError("send_unknown") from None


def get_onboarding_email_transport() -> OnboardingEmailTransport | None:
    settings = get_settings()
    if not _configured(settings):
        return None
    return GmailOnboardingEmailTransport(settings)
