# Lists by period, grouped by day

- **Date:** 2026-12-09
- **Type:** code
- **Module:** M7 cloud, M8 dashboard
- **Commits:** 3abd12a

## What changed
Cloud API:
- Eight list endpoints take optional `since` (inclusive) and `until` (exclusive) query parameters: `GET /alerts`, `/patients/{id}/alerts`, `/patients/{id}/segments`, `/audit`, `/admin/audit`, `/admin/security-events`, `/gateways/{id}/connectivity` and `/gateways/{id}/alerts`. A window with `since` not before `until` is refused with 422 "since must be before until". `limit` is unchanged.
- One dependency in `app/db.py` (`Period`, `Window`) builds the conditions for every endpoint.
- `src/api/openapi.json` and `schema.d.ts` in the dashboard were regenerated from the app. The only difference is the two new parameters.

Dashboard:
- A period picker offers "Last 7 days" (the default), "Last 30 days", "Last 90 days" and a custom range of two dates. It is on the doctor's dashboard, Alerts page and patient page; the patient's Alerts and ECG pages; the org admin's audit log, gateway page and patient history; and the system admin's audit log, security events and attack-test results. Days are Pakistan days: a preset starts at midnight, and a custom range runs to the end of its last day.
- The period applies to unacknowledged alerts too, as decided: an open alert older than the period appears only when the period is widened.
- Every record table (alerts, ECG recordings, audit logs, security events, gateway alerts and connectivity, attack-test results) is grouped by day under "Today", "Yesterday" or the date, with a count. Rows show the time only. This replaces the patient-only `groupByDay` option of 2026-12-09-03.
- The dashboard previews (patient's latest alerts, org and system "Latest changes") show the last 7 days.
- A list that comes back full (1000 records) says so and suggests a shorter period.
- Lists keep their rows on screen while another period loads (`useResource` option `keep`).
- The sample data applies the same window and refuses an empty one, as the API does.
- Not filtered by period, because they are not record lists: patients, accounts, devices, organisations, credentials and disorders. Also not filtered: the "unacknowledged" count in a patient's page header.
- Attack tests are not served by the cloud yet, so their period is applied in the browser.

## Why
The tables showed the newest 200 to 1000 records with no way to see older ones, and long lists were hard to scan. A date filter in the API keeps older records reachable however busy a log is.

## Evidence
Run locally, not stored:
- Cloud: `pytest tests` (unit and integration, with a throwaway TimescaleDB under podman): 430 passed, including a new test of the window on all eight endpoints and the 422.
- Dashboard: `npm run lint`, typecheck clean. `vitest`: 125 passed, with new tests for the period maths across Karachi midnight, the day groups and the sample-data window.
- Sample-mode Playwright: 54 passed, after leaving day headings out of the row counts.
- The edited API-mode Playwright tests were not run: they need the cloud stack.
