# M1B.2 — Admin identity-first authentication

Historical M1B.2 contract on the M1A feature branch. M2H adds rate limiting
and retires CARE_ADMIN password login through the caregiver endpoint. Regular
caregiver and patient access, scoped household switching, roster, monitoring
and notification routes retain their existing behavior.

## 1. POST /api/v1/auth/admin/login

JSON body: **email**, **password** only; email 3–255 characters, password 1–1024.
Email is trimmed and compared case-insensitively; ambiguous normalized identities
are refused. Password is verified with the existing scrypt hash. Only an active
CARE_ADMIN identity with a password is accepted. Other roles, inactive accounts,
unknown email and bad password return the same 401 JSON detail.

Successful response (fictional example):

```json
{
  "actor": {
    "user_id": "40000000-0000-4000-8000-000000000001",
    "full_name": "Alex Demo",
    "role": "CARE_ADMIN"
  },
  "households": [
    {
      "household_id": "10000000-0000-4000-8000-000000000001",
      "household_name": "Lavender House"
    }
  ],
  "selection_token": "<selection-only credential>",
  "expires_at": "2026-12-11T02:05:00Z"
}
```

Households are owned by the authenticated user, ACTIVE and not archived, ordered
by name then UUID. Zero returns 200 with an empty array (no scoped access token).
No household code, resident data, email, password hash or access token is returned.
The client selects automatically for one household, explicitly for multiple,
and shows a no-access/sign-out screen for zero.

## 2. POST /api/v1/auth/admin/select-household

Authorization: Bearer <selection_token>. JSON body: {"household_id": "<UUID>"}.
No email/password or household code. Active admin status and current target
ownership/lifecycle are rechecked. The list at login is informational, not an
authorization grant. Successful response is the existing CaregiverLoginResponse:

```json
{
  "access_token": "<household-scoped access token>",
  "token_type": "bearer",
  "expires_at": "2026-12-11T02:30:00Z",
  "actor": {
    "user_id": "40000000-0000-4000-8000-000000000001",
    "full_name": "Alex Demo",
    "role": "CARE_ADMIN",
    "household_id": "10000000-0000-4000-8000-000000000001",
    "household_name": "Lavender House",
    "household_code": "<existing scoped household code>",
    "patient_id": null
  }
}
```

The scoped token uses the existing configured lifetime and existing M1A
authorization rules. Subsequent switching uses POST /api/v1/auth/household/switch
with that scoped token, not the selection credential.

## Errors and cache behavior

Both endpoints send Cache-Control: no-store on success and handled 401/403/422.
M2H adds admin-login-only 429 (generic detail, Retry-After in seconds) and
503 (generic limiter unavailability), both no-store. See [M2H login abuse
protection](admin-login-abuse-protection.md).
401 login: {"detail":"Invalid email or password."}.
401 selection: {"detail":"Invalid or expired selection credential."}.
Both 401s include WWW-Authenticate: Bearer.
403 selection: {"detail":"Household access unavailable."} for missing, foreign,
inactive or archived targets. 422: {"detail":"Invalid request."} for malformed
or extra body fields; validation details are redacted to avoid echoing credentials.
Unexpected server failures follow existing framework error handling.

## Credential separation and limitations

Selection tokens are HS256 signed using a domain-separated HMAC key derived from
the existing JWT secret, exact type alera-admin-selection+jwt, purpose
admin_household_selection, issuer alera-backend, subject UUID, iat and exp.
No household_id or role claims. Five-minute lifetime, exact timestamp/claim
validation; ordinary access tokens are not accepted here and selection tokens
are rejected by the unchanged access-token decoder. No new secret/configuration.
Selection is stateless: the token can be exchanged again within its lifetime
if current admin/ownership checks still pass. Logout/client discard does not
revoke it on the server. It may select a newly eligible household within that
window; zero eligible households cannot exchange unless eligibility changes.
Password reset does not independently revoke an already issued selection token;
role/account/ownership checks are current. No single-use/revocation promise.
Use TLS, keep tokens in memory, discard selection credentials after success or
sign-out, and return to login on expiry. The fictional web adapter may consume
tokens once; that is not the real server contract. Credential-bearing request
bodies and tokens must not be logged. M2H adds PostgreSQL-backed throttling only to this identity-first login endpoint.
The legacy mobile caregiver login now rejects CARE_ADMIN before password verification
with its existing generic 401. Regular caregiver login, managed setup, patient
enrollment and other endpoints retain their existing behavior. Unexpired legacy
admin tokens remain subject to the existing bearer and switch contracts; see M2H
for cutover implications.
Broader abuse controls and browser integration remain separate review gates.

## Review

Stacked PR targets feature/admin-dashboard-m1a at fbe5a44, not master.
Existing M1A physical-device QA and coordinated release hold remain unchanged.
No production connections, migration, merge or deployment. The web app must
remain fixture-only until the final contract has been independently reviewed.
