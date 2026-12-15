# M2H — Direct administrative login abuse protection

Issue #17. Base release/m1-m2-consolidated at 843a27350b913f320f76086831a9cdc792d4f994 (PR #14). This is a release candidate change, not activation. Only POST /api/v1/auth/admin/login is guarded. M2G's Vercel proxy is not a trust boundary for direct requests to Render.

## Pilot policy (proposed defaults, review before deployment)

| Environment variable | Default | Permitted range |
| --- | --- | --- |
| ADMIN_LOGIN_IDENTITY_LIMIT | 5 | 1–20 |
| ADMIN_LOGIN_IDENTITY_WINDOW_SECONDS | 300 | 60–900 |
| ADMIN_LOGIN_SERVICE_LIMIT | 30 | 1–120 |
| ADMIN_LOGIN_SERVICE_WINDOW_SECONDS | 60 | 30–120 |

All schema-valid admissions (including successful authentication, unknown identities, wrong roles, wrong passwords and malformed-but-schema-valid email strings) consume one slot in each applicable budget before account lookup or scrypt. Windows are fixed durations from the first admitted request in each bucket, not sliding or extended by denials. Existing malformed body validation remains redacted 422 without invoking password verification; it does not create limiter state. Existing scrypt N=16384, r=8, p=1 uses approximately 16 MiB working memory per hash; the pilot budget is small compared with expected handful of head caregivers and limits total admitted hash work without introducing a concurrency queue. Thirty admissions/minute is not a cap of thirty requests in every rolling 60 seconds, nor a simultaneous hash cap; bursts can occur near boundaries. Review against synthetic pilot workload and actual host capacity before activating. No disable flag, no permanent account lock, no reset on success.

## Storage and atomicity

One additive table admin_login_budgets, migration 3f4a5b6c7d8e after 2e3f4a5b6c7d. Only a fixed service key or HMAC-SHA256 pseudonym of the exact trimmed/lowercased login identity, positive count, and expiry timestamp are stored. Derive the HMAC key with a distinct domain label from existing ALERA_JWT_SECRET (no new secret or external service); do not store raw identity, password, IP, token, hash of password, individual event history or account existence. Pseudonyms remain sensitive. Keep the existing JWT secret strong, stable and private. Secret rotation resets identity buckets but not the shared budget; unused old buckets expire. Use consistent settings and key across workers.

The request reserves both slots in a separate short PostgreSQL transaction using one dedicated two-integer transaction advisory lock, database clock read after lock acquisition, expiry cleanup, check both limits and insert/increment atomically. Commit must be acknowledged before user lookup/password verification; no database lock held during scrypt. Transaction pooling, multiple processes and Render restarts share committed state in the existing database. No per-process counter, trust in Origin or IP/forwarded headers, or reliance on Vercel. A rejected attempt does not consume further slots, create new identity rows or extend expiry. A successful login does not clear counters, preventing a reset loophole. A failure or crash after reservation still consumes the slot until expiry. Lock acquisition timeout 2s, SQL statement timeout 3s (per statement, not an end-to-end deadline; existing DB connection/pool timeouts remain). Failure to read/write/commit, missing secret or lock timeout returns generic 503 before scrypt; no fallback or automatic retry. An uncertain commit may consume a slot, never grant admission.

Expired buckets are deleted opportunistically inside each reservation transaction, with an expiry index. Under fixed default configuration the global budget bounds retained identity rows to roughly 180 plus the service row (up to about 3720 identities with the widest allowed limits and shortest global window). A denied new identity does not create rows. Expiry is logical even during idle periods; physical deletion happens on the next attempt, so inactive databases may retain expired pseudonyms until maintenance. If the privacy retention policy requires deletion while idle, use owner-approved existing database maintenance: delete only expired rows with the same transaction lock (example below); no new scheduler/service. Normal DB vacuum/backup retention is separate from logical deletion. Never log raw credentials, pseudonyms, SQL parameter values, IPs, or exception locals. Keep SQL_ECHO disabled and hosting logs restricted.

## HTTP contract and recovery

- Existing 200 identity-first response, generic 401 (including dummy scrypt for unknown/passwordless identities), redacted 422 and selection/scoped authorization are unchanged. Invalid PostgreSQL text (NUL or unpaired surrogate) takes the dummy path rather than leaking a database exception.
- 429 JSON {"detail":"Too many login attempts. Try again later."}, Cache-Control: no-store and Retry-After in whole seconds (ceil remaining longest exhausted window). Same wording for service/identity limits, no account-specific metadata or remaining count.
- 503 JSON {"detail":"Administrative login temporarily unavailable."}, Cache-Control: no-store; no raw database failure.
- Browser should display a generic temporary failure or wait indication and never auto-replay. Existing M2G proxy preserves 429 status but strips upstream response headers; forwarding only a validated bounded Retry-After and specific wait copy is a separately reviewed dashboard follow-up if required. It is not part of this backend slice.

Recovery is automatic at expiry even after restart. A denied request never lengthens a window; a targeted attacker can nevertheless consume future windows again. If limiter storage is unavailable, restore database connectivity/schema rather than bypassing it. Active sessions and selection exchange remain unaffected by the limiter. If cleanup is required while idle, an authorized operator can use this transaction on the correct approved database (never execute during development on a live DB):

    BEGIN;
    SET LOCAL lock_timeout = '2s';
    SET LOCAL statement_timeout = '3s';
    SELECT pg_advisory_xact_lock(1095517522, 1295140864);
    DELETE FROM admin_login_budgets WHERE expires_at <= clock_timestamp();
    COMMIT;

Do not clear unexpired budgets as ordinary recovery. Shared budget denial-of-service tradeoff: because no trusted client IP is available, distributed attempts can exhaust service-wide admissions for all admins for the remainder of a short window. This is deliberate bounded fail-closed pilot behavior, not comprehensive DDoS protection or protection against repeated saturation. Per-identity throttling also permits short targeted lockout. It does not cover malformed request flooding, other endpoints, credential theft, or the existing legacy caregiver login that accepts CARE_ADMIN with household code. That mobile contract is explicitly preserved; risk and any broader controls must be reviewed separately. Do not claim that all administrative authentication routes or the entire backend are protected.

## Verification and rollout

CI exercises real disposable PostgreSQL migration, concurrent requests across independent applications/sessions, normalization/unknown/invalid parity, shared limit, spoofed forwarded headers, reservation visible and lock released before hashing, expiry/cleanup, new app state, injected SQL/commit failures, lock timeout and missing key, mobile and selection regressions. No live traffic or credentials. Existing test fixture truncates only the disposable test budget table between tests. Full suite runs via existing CI.

Before separate owner-approved release: review limits and resource implications, validate migration and rollback on synthetic disposable DB, confirm settings/secret consistency, monitor actual host abuse/availability and privacy/retention controls without raw identifiers. Apply additive migration before enabling the new app (otherwise admin login fails closed 503). Keep older worker instances out of service when activating the limiter so all requests use the new code. Rollback of the app/migration requires explicit approval; dropping this table discards temporary counters only, does not restore a protection boundary. No production schema changes, new infrastructure, live test, merge or deployment in this work order.
