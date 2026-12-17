# M2D — resident transfer and managed caregiver deactivation

Stacked on M2A PR #10, base `859aff2ac6ec1eb5c2dafaf62942b84bcf09206b`.
Scope: Backend issue #12. Administrative only; no clinical or SMS policy change,
no provider activation, no resident registration UI or endpoint, no production migration.

## Web API

All paths below are relative to `/api/v1/admin/households/{household_id}`.
Normal CARE_ADMIN bearer, signed household matches path and current active owned
household. Wrong role/scope 403, invalid/disabled bearer 401, missing or out-of-scope
resident/account 404; handled responses no-store, invalid requests 422 with
redacted details. Transfer and deactivate require explicit INSTITUTIONAL type;
PERSONAL/unresolved return 403. Reads do not classify households.

GET `/residents/{patient_id}/assignment-history` returns 200:
```json
{
  "patient_id": "uuid",
  "assignment_status": "ASSIGNED",
  "current_assignment": {
    "assignment_id": "uuid",
    "caregiver": {"user_id": "uuid", "full_name": "Caregiver"},
    "assigned_at": "2026-12-15T00:00:00Z"
  },
  "transfers": []
}
```
Structural status ASSIGNED (exactly one active primary), UNASSIGNED, CONFLICT
(multiple active or nonprimary), ARCHIVED. current_assignment is null except
ASSIGNED. Use existing resident roster's eligibility/conflict information as
well; structural status alone does not authorize transfer. Transfers sorted
newest first (same time tie by UUID), include explicit transfer events only;
legacy historical rows are retained without inferring unrecorded transfers.
Archived residents' explicit history remains readable. Identity names reflect
current user records; IDs and effective timestamps are immutable attribution.

POST `/residents/{patient_id}/transfer` body:
```json
{
  "expected_current_assignment_id": "uuid",
  "incoming_caregiver_user_id": "uuid",
  "confirmed": true,
  "reason": "Optional administrative reason"
}
```
Reason optional/null, trimmed, at most 500 characters; blank becomes null.
Do not enter clinical or other sensitive details. Confirmation must be true.
200 returns one TransferEvent (same shape as each history item):
```json
{
  "previous_assignment_id": "uuid",
  "assignment_id": "uuid",
  "outgoing_caregiver": {"user_id": "uuid", "full_name": "Previous"},
  "incoming_caregiver": {"user_id": "uuid", "full_name": "Replacement"},
  "initiated_by": {"user_id": "uuid", "full_name": "Head caregiver"},
  "effective_at": "2026-12-15T00:00:00Z",
  "reason": null
}
```
409 detail object {code,message}: RESIDENT_ARCHIVED, ASSIGNMENT_CONFLICT
(zero/multiple/nonprimary active rows, ineligible or cross-household outgoing),
STALE_ASSIGNMENT, SAME_CAREGIVER, INELIGIBLE_CAREGIVER. Incoming identity must be
an active CAREGIVER with active completed managed membership in this household,
no foreign active assignment. Unknown/foreign/ineligible target uses the same
generic 409. Refresh history/roster on conflicts; do not automatically retry.
The expected assignment ID (not just caregiver ID) rejects ABA stale transfers.

Legacy accounts: M2A explicitly allows assignment-based legacy staff read-only
in managed administration. A clean active legacy primary can be the outgoing
caregiver, but never a managed replacement or deactivation target. Foreign active
rows, including unresolved archived-patient assignment rows, fail closed for
managed mutation. No legacy conversion, unrelated household revocation or data
cleanup. Existing mobile self-assigning Add Patient remains available using its
current legacy/managed authorization; no new admin unassigned creation path.
Legacy personal/unresolved assignment operations retain existing behavior.

POST `/caregivers/{user_id}/deactivate` body:
```json
{"expected_status":"ACTIVE","confirmed":true}
```
For PENDING_SETUP require `expected_credential_revision` equal to the current
pending credential_revision from the caregiver detail/roster. For ACTIVE omit
it or send null. 200 returns the existing AdministrativeCaregiver row with
status DEACTIVATED, credential_revision null, assigned_residents empty.
409 detail {code,message}: LEGACY_ACCOUNT_NOT_MANAGED, ASSIGNMENT_CONFLICT,
CAREGIVER_NOT_DEACTIVATABLE, STALE_CAREGIVER_STATE, or
ACTIVE_RESIDENTS_ASSIGNED with additional `blocking_residents` array of
{patient_id,full_name} in current household only. All active assigned residents
of any role must be transferred individually; archived residents do not block.
No forced unassignment, deletion, reactivation or password recovery endpoint.
Pending setup/resend/login and old normal tokens fail after committed disable.
Refresh detail when stale; no automatic retries.

## Transaction and history

Additive migration 2e3f4a5b6c7d adds nullable previous_assignment_id (self FK,
unique) and transfer_reason to existing assignment rows. No backfill or
classification. Outgoing unassigned_at = incoming assigned_at; incoming actor
and reason recorded, previous assignment and relationship label retained.
New relationship label is null, not copied from another caregiver.
The migration refuses downgrade if explicit transfer history exists.

Admin writer lock order: admin user -> household. Institutional writes serialized
on household row, with resident and current assignment rows locked for transfer;
caregiver user locks acquired in UUID order, followed by membership locks.
Self-assigning patient creation locks household -> actor -> membership; existing
assignment creation takes admin -> household -> caregiver -> membership ->
resident. Setup and resend serialize on user -> membership, recheck state.
All locks are transactional; existing institutional unassign path is rejected
and initial assignment creation cannot add a second active/nonprimary assignment.
No global unique-primary constraint imposed on unresolved/personal legacy rows.
All supported assignment writers must use this protocol, including future M3.
Direct SQL/imports and legacy data reconciliation are separate release gates.

Transfer changes only assignment rows; preserves resident identity, health
records, monitoring preferences, devices, access codes, alerts/reminders and
action attribution. Existing patient-specific access queries use active
assignment; after commit outgoing loses that resident and incoming gains it.
Existing push queries for alerts, missed reminders and help requests select
current active assigned caregiver and active account on delivery. No historical
notification recall or delivery guarantees; an already-selected in-flight
provider submission cannot be undone. No new push generated by transfer itself.
Future SMS outbox must recheck household classification, active resident, current
single primary assignment, active eligible account and alert state at dispatch,
with transfer-aware serialization and no stale recipient replay. Existing
legacy SMS transport and patient contact data left unchanged; do not enable
institutional live SMS until reviewed replacement routing is ready.

No production access, real messages, merge or deployment. Independent review,
CI, legacy reconciliation/classification and coordinated client verification
remain required before activation.
