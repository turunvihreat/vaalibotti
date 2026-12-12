# Calendar API integration

The supplied [BOT_INTEGRATION.md](BOT_INTEGRATION.md) is the authoritative wire
contract. It replaces the former proposed `/api/v1/ev27` endpoints. This repository
implements the bot client and an HTTP test fixture; it does not provision the calendar.

## Configuration and routes

`EV27_CALENDAR_URL` is the canonical HTTPS API base ending in `/api/v1`.
Redirects are rejected. Discovery and participation have independent bot and server
flags; start with discovery in staging. Production remains disabled.

| Method and relative path | Authentication | Response |
| --- | --- | --- |
| GET `/events?district=…` | Public; no key sent | 200 `{"events": [...]}` complete snapshot |
| GET `/events/{event_id}?district=…` | Public; no key sent | 200 `{"event": {...}}`, or 404 |
| PUT `/candidates/operations/{uuid}` | `api-key` header | 200 terminal, 202 pending |
| GET `/candidates/operations/{uuid}` | `api-key` header | 200 terminal/not_found, 202 pending |

Use the event UUID returned by the deployed API unchanged for discovery, details,
and reminders. Numeric event NIDs remain accepted by the client when supported by
the server. Candidate node IDs remain numeric strings.
Verify Discord identity links out of band using the administrator's candidate roster.
The Drupal key_auth service user needs `use key authentication`,
`use candidate participation api`, and an enabled district scope.

Events contain `id`, `title`, `start`, `location`, `url`, `district`,
`status`, `public`, `registration_open`, and nullable/optional `registration_closes`.
IDs are at most 100 characters, titles 256, locations 1000; URLs use HTTPS, timestamps
include offsets, and flags are JSON booleans. Status is `scheduled` or `cancelled`.
The API returns only publicly approved events. The bot validates a complete snapshot
before applying it; malformed/failed responses never erase cached state.

## Participation and recovery

Before PUT, persist a UUID and exactly these fields:

```json
{
  "event_id": "e89d2c95-396e-4d8e-a0ea-b3dab7fe79c0",
  "candidate_id": "456",
  "registered": true,
  "district": "09"
}
```

Responses contain `id`, `event_id`, `candidate_id`, `registered`, and `state`.
States are `confirmed`, `pending`, and `failed`; failures include an `error` code.
`registered` echoes the request, including failures, and is not current attendance.
Unknown GET requests return 200 `{"id":"<uuid>","state":"not_found"}`.

The bot resolves outstanding operations before new actions, persists bounded polling
backoff across restarts, and never automatically resends writes. Explicit retries
may resend the original UUID/payload after `not_found` and reauthorization.
400/403/409 require operator attention; transport errors and 5xx remain uncertain.
No success is reported until a matching `confirmed` response is received.
Endpoint/scope changes cannot replay unresolved requests against another calendar.
The calendar owns canonical attendance; operation history is not an attendance list.

New registrations require live eligible event details. Withdrawals bypass discovery
and detail requirements, including detail 404; server scope checks remain authoritative.

## Discord behavior

Missing events retain cards with actions disabled and reminders stopped. Explicit
cancellations update cards; failed snapshots preserve existing state. These choices
are bot policy and intentionally differ from the API document's card-removal advice.

Scheduled reminders remain at seven days and 24 hours, with no catch-up after downtime.
Delivered reminder kinds are not reset by rescheduling. `/ek27 muistuta` sends an
additional administrator-requested reminder without changing the existing card or
scheduled reminder claims. See [README.md](README.md) for rollout and recovery.

Scheduled and manual reminders use `EV27_REMINDER_CHANNEL_ID`, falling back to
`EV27_CHANNEL_ID` when omitted. Event cards remain in `EV27_CHANNEL_ID`.

Operation identifiers remain UUIDs. Changing the event identifier scheme must not
rewrite existing operation UUIDs or their immutable payloads. Resolve outstanding
requests against their original API before changing identifiers.
