# Test fixtures

## ⚠ These were NOT recorded from live responses

The spec (§12) asks for fixtures recorded from real ATS responses. The build environment
had **no network egress to any ATS host** — every request to `boards-api.greenhouse.io`
was refused at the proxy with a 403 policy denial, including through the tooling's own
fetcher. So these files were hand-authored against Greenhouse's documented job-board
schema instead.

What that means in practice:

- The **shape** is right: field names, nesting, and the double-encoded `content` quirk
  all match Greenhouse's published board API.
- The **values** are invented. No job title, URL, salary, or date in these files
  corresponds to a real posting.
- If Greenhouse has drifted from the documented schema, these tests will keep passing
  while the real adapter fails. That is exactly the silent-failure mode the spec warns
  about.

**Re-record before trusting a scheduled run.** On a machine with network access:

```bash
curl -s 'https://boards-api.greenhouse.io/v1/boards/cognite/jobs?content=true' \
  > tests/fixtures/greenhouse_jobs.json
curl -s 'https://boards-api.greenhouse.io/v1/boards/cognite' \
  > tests/fixtures/greenhouse_board.json
```

Then run `uv run pytest`. If anything fails, the adapter — not the fixture — is what
needs fixing.

## Files

| File | Purpose |
|------|---------|
| `greenhouse_jobs.json` | Happy path: five jobs exercising published comp, missing `first_published`, escaped HTML, office-only location, and a req-number title |
| `greenhouse_board.json` | Board metadata whose `name` matches the configured company |
| `greenhouse_board_mismatch.json` | Board metadata for a *different* employer — the token-poisoning case |
| `greenhouse_malformed.json` | Schema drift: `jobs` present but entries missing required fields |
