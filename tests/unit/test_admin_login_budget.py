import pytest
from pydantic import ValidationError

from app.auth.admin_login_limit import identity_bucket, normalize_identity
from app.core.config import Settings


def test_key_is_scoped_and_normalized_without_account_lookup():
    key = identity_bucket(" Test@Example.invalid ", "synthetic-key")
    assert len(key) == 64
    assert key == identity_bucket("test@example.invalid", "synthetic-key")
    assert key != identity_bucket("test@example.invalid", "different-key")
    assert key != identity_bucket("different@example.invalid", "synthetic-key")
    assert normalize_identity("  NOT-AN-EMAIL ") == "not-an-email"
    assert identity_bucket("invalid\x00", "synthetic-key") != key


@pytest.mark.parametrize("field,value", [
    ("admin_login_identity_limit", 0),
    ("admin_login_identity_limit", 21),
    ("admin_login_identity_window_seconds", 59),
    ("admin_login_identity_window_seconds", 901),
    ("admin_login_service_limit", 0),
    ("admin_login_service_limit", 121),
    ("admin_login_service_window_seconds", 29),
    ("admin_login_service_window_seconds", 121),
])
def test_rejects_out_of_bounds_settings(field, value):
    with pytest.raises(ValidationError):
        Settings(**{field: value})


def test_conservative_defaults():
    settings = Settings()
    assert settings.admin_login_identity_limit == 5
    assert settings.admin_login_identity_window_seconds == 300
    assert settings.admin_login_service_limit == 30
    assert settings.admin_login_service_window_seconds == 60
