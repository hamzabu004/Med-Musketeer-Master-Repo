# Plain-language error messages in the dashboard

- **Date:** 2026-12-09
- **Type:** code
- **Module:** M8 dashboard
- **Commits:** 9512c05

## What changed
- `userMessage` in `web/dashboard/src/api/errors.ts` no longer shows the API's own text. Each refusal the cloud API or the sample data can send (about 25) maps to a short sentence. For example, `identity provider: User already exists (V3-DKcYh)` becomes "An account with this email address already exists."
- Validation errors (422) name the form field as the form labels it ("Check this field: Pseudonym") instead of the API's field name and pydantic's message.
- An unlisted message falls back to a general sentence for its status, so a new refusal in the API cannot put internals on screen. 429 and 501 got their own sentences.
- The sign-in page no longer quotes the server's configuration error (`authentication is not configured`). It asks the user to contact the system administrator, and the server's text goes to the browser console.
- The API's responses are unchanged.

## Why
Users saw identity-provider codes, database rule names and field names such as `credential_ref` in error notices.

## Evidence
Run locally, not stored:
- `vitest`: 117 passed, including new cases that feed internal-looking messages and check that none reach the user.
- `npm run lint`, `npm run typecheck`: clean.
- Sample-mode Playwright: 54 passed, desktop and phone.
