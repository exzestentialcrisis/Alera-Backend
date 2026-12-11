import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.auth.errors import AuthenticationError
from app.auth.security import (
    ADMIN_SELECTION_PURPOSE, JWT_ISSUER, _encode_base64url,
    create_access_token, create_admin_selection_token,
    decode_access_token, decode_admin_selection_token,
)

# Synthetic secret constructed for tests only.
SECRET = "unit-" + "selection-" + "fixture"
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def signed_selection(payload, header=None):
    header = header or {"alg": "HS256", "typ": "alera-admin-selection+jwt"}
    parts = [_encode_base64url(json.dumps(x).encode()) for x in (header, payload)]
    key = hmac.new(SECRET.encode(), b"alera:admin-household-selection:v1", hashlib.sha256).digest()
    signature = hmac.new(key, ".".join(parts).encode(), hashlib.sha256).digest()
    return ".".join([*parts, _encode_base64url(signature)])


def test_token_purpose_scope_and_expiry():
    user = uuid4()
    token, expiry = create_admin_selection_token(user_id=user, secret=SECRET, now=NOW)
    assert expiry == NOW + timedelta(minutes=5)
    assert decode_admin_selection_token(token, secret=SECRET, now=NOW) == user
    assert decode_admin_selection_token(token, secret=SECRET, now=expiry-timedelta(seconds=1)) == user
    with pytest.raises(AuthenticationError):
        decode_admin_selection_token(token, secret=SECRET, now=expiry)
    with pytest.raises(AuthenticationError):
        decode_access_token(token, secret=SECRET, now=NOW)
    scoped, _ = create_access_token(user_id=user, household_id=uuid4(), secret=SECRET,
                                    expires_minutes=30, now=NOW)
    assert decode_access_token(scoped, secret=SECRET, now=NOW)["sub"] == str(user)
    with pytest.raises(AuthenticationError):
        decode_admin_selection_token(scoped, secret=SECRET, now=NOW)


@pytest.mark.parametrize("change", ["purpose", "household", "issuer", "header", "lifetime",
                                    "future", "invalid_subject", "non_integer", "missing"])
def test_signed_but_invalid_selection_claims(change):
    issued = int(NOW.timestamp())
    payload = {"sub": str(uuid4()), "iss": JWT_ISSUER, "purpose": ADMIN_SELECTION_PURPOSE,
               "iat": issued, "exp": issued + 300}
    header = None
    if change == "purpose":
        payload["purpose"] = "unrelated"
    elif change == "household":
        payload["household_id"] = str(uuid4())
    elif change == "issuer":
        payload["iss"] = "other"
    elif change == "header":
        header = {"alg": "HS256", "typ": "JWT"}
    elif change == "lifetime":
        payload["exp"] += 300
    elif change == "future":
        payload["iat"] += 1
        payload["exp"] += 1
    elif change == "invalid_subject":
        payload["sub"] = "not-a-uuid"
    elif change == "non_integer":
        payload["iat"] = str(issued)
    else:
        del payload["purpose"]
    with pytest.raises(AuthenticationError):
        decode_admin_selection_token(signed_selection(payload, header), secret=SECRET, now=NOW)


@pytest.mark.parametrize("value", ["", "bad", "a.b.c", "☃.b.c"])
def test_malformed_selection_is_denied(value):
    with pytest.raises(AuthenticationError):
        decode_admin_selection_token(value, secret=SECRET, now=NOW)
