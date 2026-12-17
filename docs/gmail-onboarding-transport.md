# M2F — opt-in Gmail onboarding transport

Issue #15; base release/m1-m2-consolidated at 030d226a56acf54634675f1b9502f3d433854fe0. Owner-confirmed dedicated sender feasibility is not an integrated delivery or release approval.

## Configuration

Default is disabled. The adapter dependency returns unavailable (existing HTTP 503 before credential mutation) unless all settings are valid. Configure only in a separately approved runtime, using environment secrets, not checked-in dotenv files, OAuth JSON, command-line arguments, screenshots or logs:

| Variable | Purpose |
| --- | --- |
| ONBOARDING_EMAIL_ENABLED | Boolean; default false |
| GMAIL_CLIENT_ID | Desktop OAuth client ID |
| GMAIL_CLIENT_SECRET | OAuth client secret |
| GMAIL_REFRESH_TOKEN | Dedicated sender's privately authorized refresh token |
| GMAIL_SENDER | Exactly alera.notifications@gmail.com |

Keep the OAuth grant limited to https://www.googleapis.com/auth/gmail.send. Never grant mailbox read, compose, modify, or full mailbox scopes. The configured sender is fixed to the owner-approved mailbox; the owner must ensure the refresh token actually belongs to that account (send-only OAuth cannot read profile information). No OAuth consent UI or callback is added to the app. Missing/invalid values fail closed at adapter selection; disabled mode never constructs a client. Do not enable in CI. Test-mode refresh tokens for external Google OAuth apps generally expire after seven days with this scope. Owner-controlled publishing/authorization, refresh longevity, provider quotas and a separately authorized integrated real recipient test remain gates. Rotate/revoke secrets privately on suspected exposure.

## Provider behavior

Existing httpx dependency, TLS verification, no redirects or environment proxy, fixed OAuth token and Gmail users/me/messages/send HTTPS endpoints. Refresh once per explicit delivery; no token cache or persistence, no automatic reauthorization, no automatic send retry (including 401/429/5xx/timeout). Each request uses a 5-second connect/read/write/pool inactivity timeout; not a hard wall-clock deadline. Refresh requests send-only scope and rejects wider scopes if returned; if scope omitted, rely on the owner-approved grant and requested scope. Token response must contain a valid bearer and positive lifetime. Gmail 200 with nonempty message ID confirms submission, not receipt. Rejection, rate limit, OAuth failure, malformed response or uncertain network outcome are sanitized fixed categories. No provider payloads, message IDs, credentials or raw exceptions in application logs/API. Avoid HTTP wire/debug tracing and exception-local collection in any enabled runtime. Plain-text MIME, one registered address, fixed Alera Care sender, no CC/BCC, no clinical/patient data, no links/tracking. The temporary password exists only in transient request memory and the email; DB stores the hash.

## Credential transaction boundary

1. Existing authorized create/resend locks validate scope, uniqueness, pending state and expected revision. Commit new hash and revision with FAILED, reset attempt counters and timestamp. If commit is not acknowledged, do not send. Old bootstrap and password cannot authorize the replacement.
2. No database transaction/row lock spans OAuth or Gmail calls. Another explicit resend or deactivation may proceed while I/O is in flight. No plaintext queue or replay.
3. Reacquire user then membership locks; fresh state must still be the same pending revision, account active membership, registered address and institutional scope, no foreign assignments. Only confirmed acceptance sets SENT. Commit final result; failures/unknown acceptance retain blocked FAILED; stale finalization returns 409 without touching newer state. A final DB commit that fails before applying leaves FAILED; if the commit was applied but acknowledgment lost, read the durable row to resolve outcome (SENT only after provider acceptance). Return generic 503 on commit uncertainty, refresh before explicit resend. No rollback of the already committed replacement. No send occurs after an unacknowledged initial commit.

FAILED now also represents delivery in progress or unconfirmed acceptance; dashboard row schema stays unchanged, but copy should say "Delivery not confirmed; account blocked until successful replacement" rather than conclusively failed/undelivered. A message might arrive late, out of order, or after deactivation; only the current accepted revision can authenticate, and old emailed credentials cannot be recalled. An explicit resend generates a new password and revokes the previous revision; never reuse or replay a prior message. Existing bootstrap/setup/session and deactivation contract unchanged.

## Verification

Mocked HTTP and PostgreSQL regression tests only: adapter off/missing, exact MIME and routes, malformed/failed/unknown responses, no retry, commit-before-I/O and unlocked rows, first/final commit failure, concurrent replacement/deactivation/setup, existing onboarding tests. CI uses disabled real delivery and disposable PostgreSQL. No provider access or secrets are needed.

For local synthetic verification after review, use the authorized disposable database and existing loopback harness (M2E) with an injected httpx.MockTransport or bounded fake; verify no transaction is active during send, confirm failure recovery and stale rejection. Keep real delivery disabled. Never copy owner credentials into the repository or worker; actual controlled email requires separate owner authorization and a private isolated runtime.

References: https://developers.google.com/workspace/gmail/api/guides/sending ; https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/send ; https://developers.google.com/identity/protocols/oauth2/web-server ; https://developers.google.com/identity/protocols/oauth2 .
