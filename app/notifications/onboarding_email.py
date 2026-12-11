"""Provider-neutral synchronous credential delivery seam.

No provider implementation or credentials are configured in M2A. Tests inject
a bounded in-memory fake. Never log the arguments or retain plaintext outside
the transient send call. Real transport requires a separately reviewed release.
"""
from typing import Protocol


class OnboardingEmailTransport(Protocol):
    def send_temporary_credentials(self, *, email: str, household_code: str, temporary_password: str) -> None:
        """Return only on accepted delivery submission; raise on failure."""
        ...


def get_onboarding_email_transport() -> OnboardingEmailTransport | None:
    return None
