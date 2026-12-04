# ERPNext station events

Copyright 2026 mzyox. This directory retains the [MIT License](LICENSE).
If you distribute this app together with ERPNext, comply with the applicable
GPL terms, including notices and corresponding source for the combined work.
See [third-party notices](../../THIRD_PARTY_NOTICES.md).

Authenticated station gateways report a unit or work order operation with
`POST /api/method/iuos_mes.station_event.record`. Use an ERPNext manufacturing
operator with write permission for the target document and submit permission for
native Job Card completion. Install or update the app with the site's normal
migration, or run `scripts/industrial.ps1 -Action InstallMes` on the validation stack.

| JSON field | Value |
| --- | --- |
| `event_id` | Stable, site-wide unique identifier for one delivery. Retain it on retries. |
| `record_type`, `name` | `Job Card` or `IUOS Dispatch Execution`, and the ERPNext document name. |
| `workstation` | Assigned Job Card workstation or dispatch resource ID. |
| `order_id`, `operation_id` | Job Card's `work_order` and `operation`, or the dispatch's `order_id` and `operation_id`. The dispatch identifies its unit. |
| `action`, `occurred_at` | `start` or `complete` and a timezone-aware ISO timestamp at whole-second precision. Future reports are rejected. |
| `quantity` | Positive integer units processed. Start reports identify the assigned quantity. Native Job Cards complete their assigned quantity in full. |

The ERPNext response contains a `message` receipt with the normalized event,
the accepted `state`, the reporting user and the document's `modified` value
at booking. The same normalized event returns its original receipt, including
after the operation advances. Reusing an event ID with changed data returns
HTTP 409. Authorization failures return HTTP 403. Invalid assignments, stock,
route, capacity or transitions return HTTP 409 and leave the document and
event ledger unchanged. The event table and the native report share the same
MariaDB transaction. IUOS obtains actuals from its ERPNext execution adapter.
