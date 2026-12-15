# M2A — managed caregiver onboarding contract

Stacked on Backend PR #8 at dd3cf253f05c54db848f5793f4bd4842c328c48d.
No production activation or real email provider. This document is for web and
Flutter implementation review; M2A does not change either client.

## Shared schema and rollout

Migration 1d2e3f4a5b6c adds nullable households.household_type (PERSONAL,
INSTITUTIONAL, NULL unresolved) and managed_caregiver_memberships. No inferred
classification, membership backfill, legacy account conversion or assignment
changes. Explicit institutional classification is required for managed writes
and managed login; owner-approved classification is a separate release step.
The table has user_id PK/FK and household_id FK, active flag, credential revision
UUID, setup completion time, delivery status, last delivery attempt, failed
attempt counter and lockout deadline. One managed account belongs to one
household independently of resident assignments. Existing assignment-based
accounts remain legacy (no membership). No automatic promotion.

Pending accounts are CAREGIVER with account_status INACTIVE; only the setup
login path can authenticate them. Completed accounts are ACTIVE with setup
completion timestamp. DISABLED/ARCHIVED, inactive membership and unavailable
household deny both login and protected bearer access. Existing assignments
continue to determine resident access. Managed cross-household assignments
are rejected; anomalous foreign active assignment fails managed authentication
closed. Active managed staff may use the existing self-assigning Add Patient
flow even with zero residents.

Future SMS uses explicit type: personal household one primary + optional
SMS-only contact, institutional assigned caregiver only, unresolved never
silently classified. No SMS orchestration, notification or clinical rule changes.
Future transfer/deactivation must enforce eligible membership, one active
assignment per resident, atomic removal/transfer, and synchronized account
status/notification eligibility. Existing delivery queries use active account and
assignment, not the new membership flag; a future deactivation operation must
update both together before any real activation. No deactivation API in M2A. Do not downgrade
after managed accounts exist; migration refuses destructive downgrade.

## Web — scoped administrative caregiver endpoints

All under /api/v1/admin/households/{household_id}/caregivers, normal CARE_ADMIN
bearer whose signed household matches the path and current owned active
household. Read legacy assigned staff and explicit managed members; only
managed writes require INSTITUTIONAL. Foreign scope/role/type 403.
GET base: optional search (literal case-insensitive name, max 150), limit
1..100 default 20, offset >=0. Returns household_id, household_type (nullable),
items, total, limit, offset, sorted by lower name and UUID.
GET /{user_id}: same row shape, 404 for unknown/out-of-scope.
POST base: {full_name, email, phone_number}, fixed CAREGIVER, normalized
trimmed lowercase email, 11-digit Philippine mobile 09xxxxxxxxx, name max 150,
email max 255. 201 returns administrative row. Duplicate email (including
legacy/cross-household/case variations) 409; no existing identity reuse.
Managed creation serialized by normalized-email advisory lock, existing
exact DB uniqueness remains; ambiguous historical identities denied at login.
No global normalized index/backfill; direct legacy writers must be reviewed
before release. POST /{user_id}/resend: {credential_revision: current UUID};
200 row. 409 for stale revision or nonpending accounts. No real provider
configured => 503, no mutation.

Row: user_id, full_name, email, phone_number, managed (boolean), status
(PENDING_SETUP/ACTIVE/DEACTIVATED), delivery_status (SENT/FAILED/null legacy),
credential_revision (only pending), last_delivery_attempt_at (nullable),
assigned_residents [{patient_id, full_name}] (active same-household
assignments only). No password/hash, clinical fields or foreign resident data.
All handled responses no-store; invalid request fields redacted.

## Delivery and concurrency

Random 24-byte urlsafe temporary password; existing scrypt hash only. No
plaintext in API, storage or logs. Fake transport injected by tests, default
unavailable. Provider-neutral send seam receives transient registered email,
household code and temporary password (sign-in instructions to be supplied by
future Gmail implementation). SENT means adapter accepted submission, not
recipient receipt. A fake acceptance is not a real email. Failed delivery
persists pending account with FAILED and blocks login; resend can recover.
A failed replacement also rotates password/revision and blocks earlier
credentials. No blind automatic retries. No configured transport => 503
before mutation. Duplicate/cross-household identity rejected rather than
reused. Resend uses expected revision plus user/member row locks; setup and
resend serialize. If send accepted but DB commit fails, transaction rolls back;
the attempted replacement may not work; refresh and explicitly resend.
Existing valid previous credential may remain after rollback. Real transport
must revisit bounded delivery and commit/unknown failure semantics before
activation; no external I/O implemented here. Temporary password has no
automatic expiry per approved spec; revoke by replacement, setup or future
deactivation. Pending password attempts: five consecutive wrong passwords
block that account for one minute; successful login/replacement resets counter.
Broader IP/endpoint abuse limits remain release prerequisites.

## Flutter — mandatory setup

POST /api/v1/auth/caregiver/login body unchanged (household_code/email/password).
Existing normal caregiver and patient response contracts unchanged. M2H retires CARE_ADMIN password login via this endpoint; administrators use identity-first web login and selection.
For eligible pending managed account, 200:
- setup_required: true
- bootstrap_token (NOT access_token), token_type: bearer, expires_at
- actor: existing actor profile (CAREGIVER, household, patient_id null)
- email, phone_number for read-only prefill.

Bootstrap is purpose-limited using separate HMAC-derived key and four-segment
format (credential_revision + signed scoped claims). Expires at min(existing
configured normal session lifetime, 30 minutes); previous revisions invalid
after resend/setup. Normal JWT decoder rejects it, even if an old client
tries to register devices or call care/admin endpoints. No normal token issued
until setup; pending account cannot be assigned. Setup:
POST /api/v1/auth/caregiver/setup, Authorization: Bearer bootstrap_token,
JSON {new_password, confirm_password}; both 12..1024 chars, must match,
non-whitespace and differ from temporary password. 200
{"status":"SETUP_COMPLETE","login_required":true}. Atomic password replacement,
activation, timestamp/revision rotation. Return to normal sign-in with new
password; no bearer issued in setup response. 401 invalid/expired/replaced
bootstrap or account/membership/household unavailable; 422 invalid password.
Never persist bootstrap as normal caregiver session or register FCM, monitor,
fetch roster or process notifications before setup. On interruption sign in
again with current temporary password until completion; after lost setup
response retry normal login with new password. Legacy clients may reject
pending response safely; upgrade required before creating accounts for pilot.

GET /api/v1/auth/caregiver/session with normal bearer returns existing ActorProfile
and proves current CAREGIVER role + eligible scoped managed membership or
legacy active assignment. Use for Flutter restore/notification session
verification instead of treating an empty roster as denial. Per-resident
access still requires existing assignment checks; this proof is not permission
to show a notification for an unassigned patient. Keep target-patient
authorization separate. Normal managed empty dashboard allowed.
No patient authentication/monitoring or existing alert delivery changes.

## Release prerequisites

Independent review, disposable migration CI, coordinated Flutter onboarding
and session proof update, web roster/create/resend UI, explicit household
classification and legacy reconciliation, Gmail send-only OAuth feasibility,
controlled fake then authorized real delivery testing, abuse controls and
existing physical QA/release gates. No production connection, real emails,
new infrastructure, profile editing, transfer/deactivation, SMS work, merge
or deployment in this slice.
