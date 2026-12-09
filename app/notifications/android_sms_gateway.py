"""Isolated SMSGate cloud transport. No dispatch, retry or routing policy."""

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

from app.core.time import utc_now


@dataclass(frozen=True)
class AndroidSMSGatewayConfig:
    enabled: bool = False
    access_token: SecretStr | None = field(default=None, repr=False)
    device_id: str | None = None
    sim_number: int | None = None
    base_url: str = field(
        default="https://api.sms-gate.app/3rdparty/v1", repr=False
    )
    timeout_seconds: float = 10.0

    @property
    def configured(self) -> bool:
        if not self.enabled or not isinstance(self.access_token, SecretStr):
            return False
        token = self.access_token.get_secret_value()
        if not token or not token.isascii() or any(
            not 33 <= ord(character) <= 126 for character in token
        ):
            return False
        if not isinstance(self.device_id, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,21}", self.device_id
        ):
            return False
        if type(self.sim_number) is not int or self.sim_number not in (1, 2, 3):
            return False
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(self.timeout_seconds)
            or not 0 < self.timeout_seconds <= 30
        ):
            return False
        try:
            url = urlsplit(self.base_url)
            parsed = httpx.URL(self.base_url)
            return bool(
                url.scheme == "https"
                and url.hostname
                and not url.username
                and not url.password
                and "@" not in url.netloc
                and not url.query
                and not url.fragment
                and url.path.rstrip("/").endswith("/3rdparty/v1")
                and parsed.host
                and not any(c.isspace() for c in self.base_url)
                and "?" not in self.base_url
                and "#" not in self.base_url
            )
        except (ValueError, TypeError, httpx.InvalidURL):
            return False


class GatewayState(StrEnum):
    PENDING = "Pending"
    PROCESSED = "Processed"
    SENT = "Sent"
    DELIVERED = "Delivered"
    FAILED = "Failed"
    CANCELLING = "Cancelling"
    CANCELLED = "Cancelled"


class GatewayOutcome(StrEnum):
    ACCEPTED = "accepted"
    OBSERVED = "observed"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    UNCERTAIN = "uncertain"
    NOT_FOUND = "not_found"
    NOT_PENDING = "not_pending"
    NOT_CONFIGURED = "not_configured"
    INVALID_INPUT = "invalid_input"
    EXPIRED = "expired"


class GatewayError(StrEnum):
    CONFIGURATION = "configuration"
    INPUT = "input"
    EXPIRY = "expiry"
    BAD_REQUEST = "bad_request"
    UNAUTHORIZED = "unauthorized"
    FORBIDDEN = "forbidden"
    DUPLICATE_ID = "duplicate_id"
    NOT_FOUND = "not_found"
    NOT_PENDING = "not_pending"
    TIMEOUT = "timeout"
    TRANSPORT = "transport"
    UNEXPECTED_HTTP = "unexpected_http"
    INVALID_RESPONSE = "invalid_response"


@dataclass(frozen=True)
class GatewayResult:
    """Only safe, bounded metadata; never raw response, credentials or SMS content."""

    outcome: GatewayOutcome
    state: GatewayState | None = None
    error: GatewayError | None = None
    http_status: int | None = None


class AndroidSMSGateway:
    """One request per operation, using caller-persisted opaque IDs (e.g. UUID4).

    A fresh scoped access token must be supplied by the caller. No token refresh,
    automatic retry, redirect, environment proxy or implicit device/SIM fallback.
    """

    def __init__(
        self,
        config: AndroidSMSGatewayConfig,
        *,
        transport: httpx.BaseTransport | None = None,
    ):
        self.config = config
        self._transport = transport

    @property
    def configured(self) -> bool:
        return self.config.configured

    @staticmethod
    def _valid_id(message_id: str) -> bool:
        return isinstance(message_id, str) and bool(
            re.fullmatch(r"[A-Za-z0-9_-]{1,36}", message_id)
        )

    def _preflight(self, message_id: str) -> GatewayResult | None:
        if not self.configured:
            return GatewayResult(
                GatewayOutcome.NOT_CONFIGURED, error=GatewayError.CONFIGURATION
            )
        if not self._valid_id(message_id):
            return GatewayResult(
                GatewayOutcome.INVALID_INPUT, error=GatewayError.INPUT
            )
        return None

    def submit(
        self, *, message_id: str, phone_number: str, message: str,
        valid_until: datetime,
    ) -> GatewayResult:
        """Submit one E.164 recipient and an absolute, timezone-aware deadline.

        EXPIRED means this call made no request, not that an earlier accepted
        message was cancelled or expired on the device.
        """
        failure = self._preflight(message_id)
        if failure:
            return failure
        if (
            not isinstance(phone_number, str)
            or not re.fullmatch(r"\+[1-9][0-9]{1,14}", phone_number)
            or not isinstance(message, str)
            or not message.strip()
            or len(message) > 65535
            or not isinstance(valid_until, datetime)
            or valid_until.utcoffset() is None
        ):
            return GatewayResult(
                GatewayOutcome.INVALID_INPUT, error=GatewayError.INPUT
            )
        try:
            message.encode("utf-8")
        except UnicodeError:
            return GatewayResult(
                GatewayOutcome.INVALID_INPUT, error=GatewayError.INPUT
            )
        expires = valid_until.astimezone(timezone.utc)
        if expires <= utc_now():
            return GatewayResult(
                GatewayOutcome.EXPIRED, error=GatewayError.EXPIRY
            )
        return self._request(
            "POST", message_id,
            payload={
                "id": message_id,
                "deviceId": self.config.device_id,
                "simNumber": self.config.sim_number,
                "phoneNumbers": [phone_number],
                "textMessage": {"text": message},
                "validUntil": expires.isoformat().replace("+00:00", "Z"),
                "withDeliveryReport": True,
            },
        )

    def lookup(self, message_id: str) -> GatewayResult:
        failure = self._preflight(message_id)
        return failure if failure else self._request("GET", message_id)

    def cancel_pending(self, message_id: str) -> GatewayResult:
        """Ask the gateway to cancel pending work; confirmation is separate."""
        failure = self._preflight(message_id)
        return failure if failure else self._request("DELETE", message_id)

    def _request(
        self, method: str, message_id: str, *, payload: dict | None = None,
    ) -> GatewayResult:
        url = self.config.base_url.rstrip("/") + "/messages"
        if method != "POST":
            url += "/" + message_id
        try:
            with httpx.Client(
                transport=self._transport,
                timeout=httpx.Timeout(self.config.timeout_seconds),
                trust_env=False,
                follow_redirects=False,
            ) as client:
                response = client.request(
                    method, url,
                    headers={
                        "Authorization": "Bearer " + self.config.access_token.get_secret_value(),
                        "Accept": "application/json",
                    },
                    **({"json": payload} if payload is not None else {}),
                )
        except httpx.TimeoutException:
            return GatewayResult(GatewayOutcome.UNCERTAIN, error=GatewayError.TIMEOUT)
        except (httpx.HTTPError, httpx.InvalidURL):
            return GatewayResult(GatewayOutcome.UNCERTAIN, error=GatewayError.TRANSPORT)

        status = response.status_code
        expected = 202 if method == "POST" else 200
        if status != expected:
            return self._http_failure(method, status)

        try:
            body = response.json()
            if not isinstance(body, dict) or body.get("id") != message_id:
                raise ValueError
            # The actual cloud response contains deviceId. Cancellation docs
            # also show a minimal response, so absence alone is not an error.
            if "deviceId" in body and body["deviceId"] != self.config.device_id:
                raise ValueError
            state = GatewayState(body.get("state"))
        except (ValueError, TypeError):
            return GatewayResult(
                GatewayOutcome.UNCERTAIN, error=GatewayError.INVALID_RESPONSE,
                http_status=status,
            )

        if method == "POST":
            outcome = GatewayOutcome.ACCEPTED
        elif method == "GET":
            outcome = GatewayOutcome.OBSERVED
        elif state == GatewayState.CANCELLING:
            outcome = GatewayOutcome.CANCEL_REQUESTED
        elif state == GatewayState.CANCELLED:
            outcome = GatewayOutcome.CANCELLED
        else:
            # A racing send must not be described as successfully cancelled.
            return GatewayResult(
                GatewayOutcome.UNCERTAIN, state=state,
                error=GatewayError.INVALID_RESPONSE, http_status=status,
            )
        return GatewayResult(outcome, state=state, http_status=status)

    @staticmethod
    def _http_failure(method: str, status: int) -> GatewayResult:
        rejection = {
            400: GatewayError.BAD_REQUEST,
            401: GatewayError.UNAUTHORIZED,
            403: GatewayError.FORBIDDEN,
        }
        if status in rejection:
            return GatewayResult(
                GatewayOutcome.REJECTED, error=rejection[status], http_status=status,
            )
        if status == 409:
            # Duplicate ID means an earlier submission may exist; reconcile.
            if method == "POST":
                return GatewayResult(
                    GatewayOutcome.UNCERTAIN, error=GatewayError.DUPLICATE_ID,
                    http_status=status,
                )
            if method == "DELETE":
                return GatewayResult(
                    GatewayOutcome.NOT_PENDING, error=GatewayError.NOT_PENDING,
                    http_status=status,
                )
        if status == 404 and method in ("GET", "DELETE"):
            # An absent lookup is not evidence that it is safe to resend.
            return GatewayResult(
                GatewayOutcome.NOT_FOUND, error=GatewayError.NOT_FOUND,
                http_status=status,
            )
        # Includes 5xx (even 503), 429, redirects, unexpected 2xx and proxy
        # failures. We cannot establish a pre-insert failure from status alone.
        return GatewayResult(
            GatewayOutcome.UNCERTAIN, error=GatewayError.UNEXPECTED_HTTP,
            http_status=status,
        )
