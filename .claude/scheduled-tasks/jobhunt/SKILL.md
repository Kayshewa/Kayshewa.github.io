---
name: jobhunt
description: Run the daily targeted job digest — pull open postings from official ATS APIs, score them against the candidate profile, and report only roles not surfaced before. Use on the weekday 07:00 America/Chicago schedule, or when asked for "today's job digest".
---

# Daily job digest

Run `tools/jobhunt` and report what it found. **You are a runner and a reader, not an
author.** Every posting, link, and salary in your report must come out of the tool's
output verbatim. If the tool didn't print it, it doesn't go in the report.

## Run it

```bash
cd tools/jobhunt
uv run jobhunt --quiet run --format html
```

That single command does everything: fetch, filter, score, LLM assessment, closure
detection, and writing the dated digest to `digests/`. It needs `ANTHROPIC_API_KEY` in
the environment for the Stage 2 assessment; without it the run still completes on rule
scores alone and says so.

Then read the digest and relay it:

```bash
uv run jobhunt digest latest
```

Runs are idempotent — a second run the same morning surfaces zero new roles and
rewrites the same file. If you're unsure whether the scheduled run already happened,
just run it. Re-running is always safe.

## Report back

Give the user the digest's content in the conversation — don't just tell them a file
was written. Lead with the count of new roles and the top one or two by score, then
list the rest compactly. Keep the tool's own wording for titles, locations, comp, and
links.

Carry these through exactly as printed, every time they appear:

- **`[est.]`** on any comp figure. It marks a number the employer did not publish. Never
  drop the marker, never round the number, never restate an estimate as a fact.
- **`[unverified]`** on a link the run could not confirm was live. Say it plainly —
  the role is real but the URL may have moved.
- **"degraded"** in the source-health block. A board that returned nothing after
  previously returning jobs may have broken rather than emptied, so the digest is
  probably missing that employer.
- **`unverified_source`** / "unverified ATS tokens" warnings. These mean a board's
  identity was never confirmed, so its postings could belong to a different employer.
- Any **caveat lines** under a role (approximate posting date, missing location, vague
  title). They are the reason the role is trustworthy enough to show at all.

Do not add a salary, a company, a link, or a "this looks like a fit" of your own. If a
role has no comp, say the comp isn't posted.

## When it fails

`jobhunt run` exits non-zero if any source failed. That is not a reason to hide the
digest — the roles that were collected are still real. Report both:

1. The digest as normal.
2. Which sources failed, from the "Source health" block, and that the digest is
   therefore incomplete.

A silently short digest is the failure mode this whole tool exists to prevent, so say
plainly when coverage was reduced.

If the run fails outright (no digest written), report the error text and stop. Don't
retry more than once, and don't reconstruct a digest from a previous day's file.

## Pre-flight, once

Before the first scheduled run on a new machine:

```bash
uv run jobhunt sources check --record
```

This asks each board what employer it belongs to and only records `token_verified: true`
on a match. Until it passes, every posting carries an `unverified_source` flag. If it
exits non-zero, tell the user which tokens are wrong and let them fix the registry —
**do not guess a replacement token.** A wrong token returns another company's jobs and
poisons the digest without any visible error.

## What you must not do

- Don't apply to anything, contact anyone, or draft an outbound message unless asked.
- Don't run `jobhunt publish`, or commit `<repo>/jobhunt/`, unless the user asks in
  this conversation. Publishing puts the digest on a public, indexable URL; that it
  was wanted last week is not consent for today.
- Don't scrape LinkedIn, Indeed, Glassdoor, or ZipRecruiter, or add them as sources.
- Don't edit `config/companies.yaml` to work around a failing source. Report it.
- Don't commit `digests/`, `data/`, or `config/resume.md` — this repository is public
  and `.gitignore` covers them deliberately.

## Useful follow-ups

```bash
uv run jobhunt db stats                                    # surfaced count over time
uv run jobhunt dismiss POSTING_ID                          # never show this one again
uv run jobhunt run --explain --show-rejected --min-score 0 # why a role scored what it did
uv run jobhunt publish                                     # only when asked — see above
```

Full scheduling setup (cron, launchd, timezone handling) is in
`tools/jobhunt/docs/scheduling.md`.
