# Bot integration: events and candidate participation

Use the calendar administrator's confirmed **staging** base URL, ending in
`/api/v1`. Production integration is not enabled. Discovery and participation
have separate server flags; enable discovery first for testing.

Configure the bot with `base_url`, `district`, `campaign` (for example `EV27`),
and an API key from the existing Drupal **key_auth** module. The service user
needs `use key authentication`, `use candidate participation api`, and an enabled
calendar API district/campaign scope. Send `api-key: <key>` over HTTPS on operation
requests only. Do not send keys in query strings or rely on cookies. Do not follow
redirects; obtain the canonical base URL instead.

## Routes

| Method and path (relative to base URL) | Authentication | Successful response |
|---|---|---|
| `GET /events?district=…&campaign=…` | None | `200 {"events": [...]}` — complete snapshot, no pagination |
| `GET /events/{event_id}?district=…&campaign=…` | None | `200 {"event": {...}}` — current details; `404` if unavailable |
| `PUT /candidates/operations/{uuid}` | key_auth | `200` terminal result or `202` pending |
| `GET /candidates/operations/{uuid}` | key_auth | `200` terminal/not-found result or `202` pending |

Percent-encode path IDs and query values. Events use stable node UUID strings;
store them unchanged. Candidate IDs are **numeric calendar node IDs sent as
strings**, e.g. `"456"`, not Discord IDs or Drupal user IDs. Obtain the roster from
the calendar administrator (`scripts/calendar_api_candidates.drush.php`) and
verify Discord-to-candidate links out of band. Do not match by display name alone.

## Event polling and reminders

An event contains `id`, `title`, `start`, `location`, `url`, `district`, `campaign`,
`status` (`scheduled` or `cancelled`), `public`, `registration_open`, and nullable
`registration_closes`. `public` is always true for returned events. Timestamps
include timezone offsets; parse them as instants, preserving DST behavior.

Update cards by event ID on each successful snapshot. Reschedule reminders when
start times change. An explicit cancellation stops reminders and registration.
An event missing from a **successful complete snapshot** is unavailable: remove
its card and stop reminders/registration, without announcing cancellation. A
failed request or malformed response must not be interpreted as an empty snapshot.
The bot owns reminders at seven days and 24 hours; the calendar owns attendance.

Before a new registration, fetch current details and check scheduled status and
`registration_open`; the write still performs authoritative validation. Withdrawal
of existing participation may proceed even after closure, cancellation, or a detail
`404`, subject to server scope checks.

## Participation writes and recovery

For each new user action, durably store a fresh UUID and the following **exactly
five fields** before sending the PUT (`Content-Type: application/json`):

```json
{
  "event_id": "63fa86fe-3fce-4a63-8bbb-d0335802617d",
  "candidate_id": "456",
  "registered": true,
  "district": "test-district",
  "campaign": "EV27"
}
```

Use the JSON boolean `false` to withdraw. Serialize actions for the same
event/candidate: resolve an outstanding operation before sending an opposite action.
Identical desired states are successful no-ops; never reuse an action UUID with a
different payload (`409`).

Operation responses contain `id`, `event_id`, `candidate_id`, `registered`, and
`state`. Failed responses also include an `error` code. **`registered` echoes the
request, including on failure; it is not proof of actual attendance.**

| Result | Bot behavior |
|---|---|
| `200`, `state: confirmed` | Attendance change committed; show success. |
| `200`, `state: failed` | Business rejection; show failure. Do not retry as a new action automatically. |
| `202`, `state: pending` | Persist unresolved status and poll GET with bounded backoff; the calendar recovers interrupted work. Do not resubmit pending writes in the background. |
| Timeout, connection loss, or `5xx` | Outcome uncertain; look up the original UUID before deciding what to retry. |
| GET `200 {"id":"…","state":"not_found"}` | No accepted operation exists; after checking credentials/scope, retry the original UUID and unchanged payload. |
| `400`, `403`, `409` | Fix payload, credential/scope, or UUID conflict respectively; do not treat as confirmation. |

New writes return `503` while participation is disabled. Authentication/framework
errors may not have a JSON body. Preserve unresolved requests across bot restarts.
Key rotation on the same Drupal service user preserves operation access. Operation
history records past requests, not a current attendance list: calendar organisers
may also change attendance directly.

For staging setup and scope assignment, see [README.md](README.md). For the full
wire contract, see [CALENDAR_API.md](../../../../CALENDAR_API.md).
