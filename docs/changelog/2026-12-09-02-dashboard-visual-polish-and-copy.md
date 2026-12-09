# Quieter dashboard style and shorter interface text

- **Date:** 2026-12-09
- **Type:** code
- **Module:** M8 dashboard
- **Commits:** 4243b49

## What changed
Visual style. The brand (IBM Plex Sans, navy sidebar, cyan accent), the layouts and the order of sections are unchanged.
- Labels are sentence case, without uppercase and wide tracking. Weights are 400 and 500, with no `font-semibold`. Headings lost their negative tracking.
- Radius tokens are 4/8/12 px (were 2/4/6): controls 8, cards and tables 12. The hard `2px 2px 0` shadow is replaced by a soft neutral one, `--shadow-raised`, used only on the account menu, the toast and the mobile drawer.
- Sidebar rows are 36 px tall with 2 px between them. The active item is a lighter row with a cyan bar on its left, instead of a solid cyan block.
- Icons are 16 or 18 px with a 1.5 stroke. The loading skeleton no longer pulses. Table cells have 12 px vertical padding.

Interface text, about 70 strings in 30 files:
- Page descriptions are one short line each. The "Updated … checks again every 15 s" and "Loaded …" lines are removed, as are the explanatory footnotes (connection sessions, "last heard from", log row counts, how the model pipeline classifies).
- Technical terms are replaced. "Fixed path, through a gateway" / "Mobile path, through the phone" became "Connected through: Gateway / Phone" (new `connectionLabel` in `lib/labels.ts`). "Gateway (fixed path)" became "Gateway". "ECG segments" became "ECG recordings". The ECG strip caption keeps 25 mm/s · 10 mm/mV and drops the sample rate and the assumed gain. The doctor's wearable card no longer shows the gateway ID.
- Empty states say what will appear there. "Audit Log", "Attack Tests" and "ECG Recordings" are sentence case.
- The invite code's confirm button reads "Copied" (was "I have passed it on"). The Copy button shows a check after copying instead of changing its label.
- The account page no longer shows the account ID.
- Kept: the safety notices (shortened), and the terms administrators need, such as IDS/IPS, certificate fingerprint, revocation list, and device and gateway IDs on admin pages.

## Why
The dashboard showed implementation detail (polling intervals, paths, broker and identity-provider terms) and long explanations that clinicians and patients do not need. The visual changes remove the remaining generic styling: uppercase labels, heavy weights, very square corners and the solid active state.

## Evidence
Run locally, not stored:
- `npm run lint`, `npm run typecheck`: clean.
- `vitest`: 117 passed.
- Sample-mode Playwright: 54 passed, desktop and phone, after updating the tests that matched old wording.
- Screenshots of the doctor, org and system dashboards, a patient page, the alerts page and the gateways page, checked by eye.
- The edited API-mode tests in `web/dashboard/e2e/api/` were not run: they need the cloud stack.
