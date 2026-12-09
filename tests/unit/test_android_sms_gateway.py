import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.notifications import android_sms_gateway as gateway
from app.notifications.android_sms_gateway import (
    AndroidSMSGateway,
    AndroidSMSGatewayConfig,
    GatewayError,
    GatewayOutcome,
    GatewayResult,
    GatewayState,
)

NOW = datetime(2026, 12, 9, 2, 0, tzinfo=timezone.utc)
ID = str(uuid4())
DEVICE = "synthetic-device"
PHONE = "+639000000001"
TEXT = "Synthetic care alert, not a real notification."
TOKEN = "fake-" + "credential-for-unit-tests"


@pytest.fixture(autouse=True)
def freeze_time(monkeypatch):
    monkeypatch.setattr(gateway, "utc_now", lambda: NOW)


@pytest.fixture
def config():
    return AndroidSMSGatewayConfig(
        enabled=True, access_token=SecretStr(TOKEN), device_id=DEVICE,
        sim_number=2, base_url="https://gateway.example.invalid/3rdparty/v1",
        timeout_seconds=2.5,
    )


@pytest.fixture
def fake(config):
    requests = []

    def make(handler, *, settings=config):
        def capture(request):
            requests.append(request)
            return handler(request)
        return AndroidSMSGateway(settings, transport=httpx.MockTransport(capture))

    return make, requests


def submit(adapter, **changes):
    return adapter.submit(**{
        "message_id": ID, "phone_number": PHONE, "message": TEXT,
        "valid_until": NOW + timedelta(minutes=5), **changes,
    })


def response(status=202, state="Pending", **fields):
    return httpx.Response(
        status, json={"id": ID, "deviceId": DEVICE, "state": state, **fields}
    )


def test_submit_exact_contract_and_stable_client_id(fake):
    make, requests = fake
    adapter = make(lambda _: response())
    assert adapter.configured
    # A second invocation is an explicit caller action, not an adapter retry.
    # Both invocations retain the exact caller-persisted opaque ID and deadline.
    for _ in range(2):
        assert submit(adapter) == GatewayResult(
            GatewayOutcome.ACCEPTED, GatewayState.PENDING, http_status=202
        )
    assert len(requests) == 2
    for request in requests:
        assert request.method == "POST"
        assert str(request.url) == "https://gateway.example.invalid/3rdparty/v1/messages"
        assert request.headers["authorization"] == "Bearer " + TOKEN
        assert request.extensions["timeout"] == {
            "connect": 2.5, "read": 2.5, "write": 2.5, "pool": 2.5,
        }
        assert json.loads(request.content) == {
            "id": ID, "deviceId": DEVICE, "simNumber": 2,
            "phoneNumbers": [PHONE], "textMessage": {"text": TEXT},
            "validUntil": "2026-12-09T02:05:00Z",
            "withDeliveryReport": True,
        }


@pytest.mark.parametrize("changes", [
    {"enabled": False}, {"access_token": None}, {"access_token": SecretStr("")},
    {"access_token": SecretStr("bad\nheader")}, {"device_id": None},
    {"device_id": "x" * 22}, {"sim_number": None}, {"sim_number": 0},
    {"sim_number": True}, {"timeout_seconds": 0}, {"timeout_seconds": 31},
    {"timeout_seconds": float("inf")}, {"timeout_seconds": float("nan")},
    {"base_url": "http://gateway.example.invalid/3rdparty/v1"},
    {"base_url": "https://user:secret@gateway.example.invalid/3rdparty/v1"},
    {"base_url": "https://gateway.example.invalid/3rdparty/v1?token=secret"},
    {"base_url": "https://gateway.example.invalid/3rdparty/v1#secret"},
    {"base_url": "https://gateway.example.invalid"},
])
def test_missing_or_invalid_config_never_calls_http(fake, config, changes):
    make, requests = fake
    adapter = make(lambda _: pytest.fail("unexpected HTTP"), settings=replace(config, **changes))
    assert not adapter.configured
    for operation in (lambda: submit(adapter), lambda: adapter.lookup(ID),
                      lambda: adapter.cancel_pending(ID)):
        assert operation() == GatewayResult(
            GatewayOutcome.NOT_CONFIGURED, error=GatewayError.CONFIGURATION
        )
    assert requests == []


def test_default_disabled():
    assert not AndroidSMSGatewayConfig().configured


@pytest.mark.parametrize("changes", [
    {"message_id": ""}, {"message_id": "../messages"}, {"message_id": "x" * 37},
    {"message_id": "a?b"}, {"phone_number": "09123456789"},
    {"phone_number": "+63 9000000001"}, {"message": " "},
    {"message": "x" * 65536}, {"valid_until": NOW.replace(tzinfo=None)},
])
def test_invalid_inputs_make_no_request(fake, changes):
    make, requests = fake
    adapter = make(lambda _: pytest.fail("unexpected HTTP"))
    assert submit(adapter, **changes).outcome == GatewayOutcome.INVALID_INPUT
    if "message_id" in changes:
        assert adapter.lookup(changes["message_id"]).outcome == GatewayOutcome.INVALID_INPUT
        assert adapter.cancel_pending(changes["message_id"]).outcome == GatewayOutcome.INVALID_INPUT
    assert requests == []


@pytest.mark.parametrize("deadline", [NOW, NOW - timedelta(microseconds=1)])
def test_expired_never_submitted(fake, deadline):
    make, requests = fake
    adapter = make(lambda _: pytest.fail("unexpected HTTP"))
    assert submit(adapter, valid_until=deadline) == GatewayResult(
        GatewayOutcome.EXPIRED, error=GatewayError.EXPIRY
    )
    assert requests == []


def test_absolute_expiry_converts_timezone_and_preserves_precision(fake):
    make, requests = fake
    deadline = (NOW + timedelta(seconds=1, microseconds=123456)).astimezone(
        timezone(timedelta(hours=8))
    )
    assert submit(make(lambda _: response()), valid_until=deadline).outcome == GatewayOutcome.ACCEPTED
    assert json.loads(requests[0].content)["validUntil"] == "2026-12-09T02:00:01.123456Z"


@pytest.mark.parametrize("exc,error", [
    (httpx.ReadTimeout, GatewayError.TIMEOUT),
    (httpx.WriteTimeout, GatewayError.TIMEOUT),
    (httpx.ConnectTimeout, GatewayError.TIMEOUT),
    (httpx.PoolTimeout, GatewayError.TIMEOUT),
    (httpx.ConnectError, GatewayError.TRANSPORT),
    (httpx.RemoteProtocolError, GatewayError.TRANSPORT),
    (httpx.ReadError, GatewayError.TRANSPORT),
])
def test_transport_failures_uncertain_and_never_retried(fake, exc, error):
    make, requests = fake
    def handler(request):
        raise exc(TOKEN + PHONE + TEXT, request=request)
    adapter = make(handler)
    for operation in (lambda: submit(adapter), lambda: adapter.lookup(ID),
                      lambda: adapter.cancel_pending(ID)):
        assert operation() == GatewayResult(GatewayOutcome.UNCERTAIN, error=error)
    assert [request.method for request in requests] == ["POST", "GET", "DELETE"]


@pytest.mark.parametrize("status,error", [
    (400, GatewayError.BAD_REQUEST), (401, GatewayError.UNAUTHORIZED),
    (403, GatewayError.FORBIDDEN),
])
def test_confirmed_rejection(fake, status, error):
    make, requests = fake
    result = submit(make(lambda _: httpx.Response(status, json={"message": TEXT})))
    assert result == GatewayResult(GatewayOutcome.REJECTED, error=error, http_status=status)
    assert len(requests) == 1


@pytest.mark.parametrize("status,error", [
    (409, GatewayError.DUPLICATE_ID), (408, GatewayError.UNEXPECTED_HTTP),
    (429, GatewayError.UNEXPECTED_HTTP), (500, GatewayError.UNEXPECTED_HTTP),
    (502, GatewayError.UNEXPECTED_HTTP), (503, GatewayError.UNEXPECTED_HTTP),
    (504, GatewayError.UNEXPECTED_HTTP), (404, GatewayError.UNEXPECTED_HTTP),
    (200, GatewayError.UNEXPECTED_HTTP), (204, GatewayError.UNEXPECTED_HTTP),
    (307, GatewayError.UNEXPECTED_HTTP),
])
def test_ambiguous_submission_status_never_retried_or_redirected(fake, status, error):
    make, requests = fake
    result = submit(make(lambda _: httpx.Response(
        status, headers={"Location": "https://other.example.invalid/"},
        json={"message": "upstream diagnostic"},
    )))
    assert result == GatewayResult(GatewayOutcome.UNCERTAIN, error=error, http_status=status)
    assert len(requests) == 1


@pytest.mark.parametrize("body", [
    None, [], {"state": "Pending"}, {"id": "different", "state": "Pending"},
    {"id": ID}, {"id": ID, "state": "FutureUnknown"},
    {"id": ID, "state": ["Pending"]},
    {"id": ID, "state": "Pending", "deviceId": "wrong-device"},
])
def test_malformed_or_mismatched_acceptance_is_uncertain(fake, body):
    make, requests = fake
    result = submit(make(lambda _: httpx.Response(202, json=body)))
    assert result == GatewayResult(
        GatewayOutcome.UNCERTAIN, error=GatewayError.INVALID_RESPONSE, http_status=202
    )
    assert len(requests) == 1


def test_non_json_response_is_uncertain(fake):
    make, requests = fake
    result = submit(make(lambda _: httpx.Response(202, text="not JSON")))
    assert result.error == GatewayError.INVALID_RESPONSE
    assert result.outcome == GatewayOutcome.UNCERTAIN
    assert len(requests) == 1


@pytest.mark.parametrize("state", list(GatewayState))
def test_lookup_preserves_provider_states(fake, state):
    make, requests = fake
    adapter = make(lambda _: response(200, state.value, recipients=[{
        "phoneNumber": PHONE, "state": state.value, "error": TEXT,
    }]))
    assert adapter.lookup(ID) == GatewayResult(GatewayOutcome.OBSERVED, state, http_status=200)
    assert requests[0].method == "GET"
    assert requests[0].url.path.endswith("/messages/" + ID)
    assert requests[0].content == b""
    assert len(requests) == 1


def test_failed_state_after_acceptance_is_not_pre_send_rejection(fake):
    make, _ = fake
    assert submit(make(lambda _: response(202, "Failed"))) == GatewayResult(
        GatewayOutcome.ACCEPTED, GatewayState.FAILED, http_status=202
    )


def test_duplicate_id_reconcile_by_lookup_without_resending(fake):
    make, requests = fake
    def handler(request):
        return httpx.Response(409, json={"message": "duplicate"}) if request.method == "POST" else response(200, "Sent")
    adapter = make(handler)
    assert submit(adapter).error == GatewayError.DUPLICATE_ID
    assert adapter.lookup(ID).state == GatewayState.SENT
    assert [r.method for r in requests] == ["POST", "GET"]


def test_not_found_does_not_establish_pre_send_rejection(fake):
    make, requests = fake
    adapter = make(lambda _: httpx.Response(404))
    assert adapter.lookup(ID) == GatewayResult(
        GatewayOutcome.NOT_FOUND, error=GatewayError.NOT_FOUND, http_status=404
    )
    assert adapter.cancel_pending(ID).outcome == GatewayOutcome.NOT_FOUND
    assert len(requests) == 2


def test_two_phase_cancellation_and_confirmation(fake):
    make, requests = fake
    adapter = make(lambda request: httpx.Response(
        200, json={"id": ID, "state": "Cancelling" if request.method == "DELETE" else "Cancelled"}
    ))
    assert adapter.cancel_pending(ID) == GatewayResult(
        GatewayOutcome.CANCEL_REQUESTED, GatewayState.CANCELLING, http_status=200
    )
    assert adapter.lookup(ID) == GatewayResult(
        GatewayOutcome.OBSERVED, GatewayState.CANCELLED, http_status=200
    )
    assert [r.method for r in requests] == ["DELETE", "GET"]
    assert all(r.url.path.endswith("/messages/" + ID) and r.content == b"" for r in requests)


def test_cancel_already_processed_is_not_pending(fake):
    make, requests = fake
    adapter = make(lambda _: httpx.Response(409))
    assert adapter.cancel_pending(ID) == GatewayResult(
        GatewayOutcome.NOT_PENDING, error=GatewayError.NOT_PENDING, http_status=409
    )
    assert len(requests) == 1


def test_cancel_race_response_does_not_claim_cancelled(fake):
    make, _ = fake
    result = make(lambda _: response(200, "Sent")).cancel_pending(ID)
    assert result.outcome == GatewayOutcome.UNCERTAIN
    assert result.state == GatewayState.SENT


def test_cancel_confirmed_response(fake):
    make, _ = fake
    assert make(lambda _: response(200, "Cancelled")).cancel_pending(ID) == GatewayResult(
        GatewayOutcome.CANCELLED, GatewayState.CANCELLED, http_status=200
    )


def test_redaction_of_config_results_exceptions_and_logs(fake, config, caplog):
    make, _ = fake
    raw = TOKEN + " " + PHONE + " " + TEXT
    def handler(request):
        if request.method == "POST":
            raise httpx.ReadTimeout(raw, request=request)
        return httpx.Response(400, json={"message": raw, "data": raw})
    adapter = make(handler)
    with caplog.at_level("INFO"):
        output = repr(config) + repr(submit(adapter)) + repr(adapter.lookup(ID)) + caplog.text
    for sensitive in (TOKEN, PHONE, TEXT):
        assert sensitive not in output
