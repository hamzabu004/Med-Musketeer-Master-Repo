# Patient alerts grouped by day

- **Date:** 2026-12-09
- **Type:** code
- **Module:** M8 dashboard
- **Commits:** 3abd12a

## What changed
- `AlertTable` takes a `groupByDay` option. With it, alerts sit under a heading per calendar day: "Today", "Yesterday", or the date with its weekday ("Monday, 7 Dec 2026"), followed by the day's count. Rows under a heading show only the time.
- The patient's Alerts page and the "Latest alerts" list on their dashboard use it. The doctor's and administrators' tables are unchanged.
- Days follow Pakistan time (`dayKey`, `formatDay`, `formatTime` in `lib/date-time.ts`).

## Why
A patient reads their alerts as a history. Grouping by day makes it clear when each alert happened without reading full timestamps.

## Evidence
Run locally, not stored:
- `vitest`: 119 passed, with new tests for the day labels across the Karachi midnight.
- Sample-mode Playwright: 54 passed. The patient test now counts alert rows, not table rows, and checks the first day heading.
