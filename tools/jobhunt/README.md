# jobhunt

Automated targeted job digest — pulls real, currently-open postings from official ATS
APIs, filters and scores them against a fixed candidate profile, and emits a ranked
Markdown digest of roles it hasn't shown you before.

**Build status: Phases 0-2 complete.** Collection, hard filters, and rule scoring work
end to end; the LLM stage and the Markdown digest are not built yet (see
[Roadmap](#roadmap)).

## The trust problem, and how this handles it

A digest that invents a posting, a link, or a salary is worse than no digest. Three
mechanisms enforce that:

1. **No inferred numbers.** Comp is only ever read from a field the employer published.
   The estimator (Phase 4) will be a separate, explicitly-labelled path, and every
   estimate renders as `[est.]`.
2. **Verified board identity.** An ATS token that points at the wrong employer returns
   somebody else's jobs and poisons the digest silently. `jobhunt sources check` asks
   each board who it belongs to and compares that to the registry. Until a token passes,
   every posting from it carries an `unverified_source` flag.
3. **Loud failure.** A dead source produces a warning and a non-zero exit, never silence.

## Install

Requires Python 3.11+.

```bash
cd tools/jobhunt
uv sync --all-groups        # or: python -m venv .venv && pip install -e ".[dev]"
```

## First run

```bash
# 1. Confirm the ATS tokens actually belong to the companies they claim to.
#    NOTE: no token in config/companies.yaml has been verified yet — see the warning below.
uv run jobhunt sources check --record

# 2. Collect, filter, and score.
uv run jobhunt run --company Cognite --company Databricks --company Samsara

# 3. See why a role scored what it did, and what the filters threw away.
uv run jobhunt run --explain --show-rejected --min-score 0

# 4. Inspect what landed.
uv run jobhunt db stats
uv run jobhunt db postings --limit 30
```

Sample output:

```
   97/100  Cognite — Principal Value Engineer, Energy
           Houston, TX · $210K–$260K · posted 2026-07-10
  role            30/30  Industry Solutions / Value Engineering (weight 1.0)
  domain          22/25  two verticals in the description: Oil & gas, Industrial AI
  comp            20/20  published, reaches $220,000
  location        15/15  Houston metro
  seniority       10/10  target level
  TOTAL           97/100
```

### ⚠ Tokens are unverified

The build environment had no network egress to any ATS host, so **no token in
`config/companies.yaml` was confirmed against a live board**. They were seeded from
memory. Run `jobhunt sources check --record` on a networked machine before trusting any
output; it prints the name each board reports for itself and only writes
`token_verified: true` on a match.

## Commands

```
jobhunt run [--dry-run] [--company NAME]... [--no-cache] [--limit N]
            [--min-score N] [--explain] [--show-rejected]
jobhunt companies list [--enabled-only] [--ats ATS]
jobhunt companies add NAME --ats ATS [--token T] [--category C] [--relevance R]
jobhunt companies disable NAME
jobhunt sources check [--record] [--no-cache]
jobhunt db init | stats | postings [--company NAME] [--limit N]
jobhunt dismiss POSTING_ID
```

Global flags: `--config-dir`, `--data-dir`, `-v/--verbose`, `-q/--quiet` (for cron),
`--log-json`.

## Configuration

Everything tunable is YAML; nothing about the candidate or the thresholds is hardcoded.

| File | What it drives |
|------|----------------|
| `config/profile.yaml` | Candidate profile — domains, strengths, anti-targets |
| `config/filters.yaml` | Comp floor, freshness window, location and seniority rules |
| `config/roles.yaml` | Role-family title patterns |
| `config/domains.yaml` | Vertical keyword sets, dev-heaviness, travel, and clearance signals |
| `config/companies.yaml` | The watchlist: ATS, token, relevance, verification state |
| `config/resume.md` | Optional free text, used only for "why it fits" lines. **Gitignored.** |

Override locations with `JOBHUNT_CONFIG_DIR` / `JOBHUNT_DATA_DIR`.

## This repository is public

`Kayshewa.github.io` is a public GitHub Pages site. `.gitignore` covers `data/`,
`digests/`, `.cache/`, `.env`, and `config/resume.md` — a committed digest or resume
would be world-readable. Don't remove those entries.

## Fetch etiquette

Implemented in `jobhunt/http.py`: identifying User-Agent with contact address, one
request per second per host, exponential backoff on 429/5xx (3 attempts), 10s connect /
30s read timeouts, and a 6-hour on-disk response cache so re-runs don't hammer anyone.

LinkedIn, Indeed, Glassdoor, and ZipRecruiter are **not** scraped and won't be — their
terms prohibit it and a scraper would fail silently, which is the worst outcome for a
scheduled task.

## Architecture

```
cli.py         Click commands
pipeline.py    fetch → normalize → filter → score → store; one source failing degrades the run
filters.py     the five hard filters, each a pure predicate
scoring.py     the Stage 1 rule score, with a per-component explanation
comp.py        published-range parsing; never infers a number
location.py    Houston / remote-US / TZ-restricted / hybrid / on-site classification
classify.py    role-family and seniority from the title
sources/       one adapter per ATS behind SourceAdapter; parsing quirks stay inside the adapter
normalize.py   RawPosting → Posting, plus the dedup identity hash
models.py      Pydantic models for every payload — no raw dict indexing outside adapters
db.py          SQLite, versioned migrations
http.py        rate limiting, retries, caching
config.py      YAML → validated models
```

**Dedup identity** is `sha256(company | normalized_title | coarse_location)`. Titles are
normalized first — `Sr.`/`Senior`, req numbers, and trailing location suffixes all vary
between boards for the same req — so one job cross-posted twice collapses to one row.

## Tests

```bash
uv run pytest
uv run pytest --cov=jobhunt --cov-report=term-missing
uv run mypy
```

Tests never touch the network; ATS responses are served from fixtures via `respx`. See
`tests/fixtures/README.md` for how the fixtures were produced and why they need
re-recording.

## Scoring

Stage 1 is cheap, deterministic, and gates the expensive LLM stage — only roles scoring
≥60 will proceed to it in Phase 4.

| Component | Max | How it's earned |
|-----------|-----|-----------------|
| Role family | 30 | family weight × 30 (CS and Industry Solutions 1.0, TPM/PM 0.9, SE/SA 0.5) |
| Domain | 25 | vertical named in the title 25 · two verticals in the body 22 · one 17 · weak signals only 9 |
| Comp | 20 | published and reaches target 20 · published but short 8 · estimated 12/6 · not posted 6 |
| Location | 15 | Houston 15 · remote-US 12 · remote but TZ-pinned 7 · unstated 6 |
| Seniority | 10 | target level 10 · unstated 5 |

Penalties: −15 development ownership, −10 travel over 50%, −10 clearance required.

`--explain` prints this breakdown per role, so a score is always traceable to a reason.

### What the filters keep on purpose

When a signal is *missing* the posting survives and gets flagged, because a role dropped
for a blank field is an opportunity lost silently. Only an explicit disqualifying signal
rejects. So: no location stated, no comp published, no seniority in the title, and
titles too vague to classify all pass through carrying a flag. An unpublished salary
never rejects — only a *published* ceiling below the floor does.

## Roadmap

| Phase | Scope | Status |
|-------|-------|--------|
| 0 | Skeleton, config, logging, SQLite | done |
| 1 | Greenhouse adapter end to end | done |
| 2 | Hard filters + rule scoring | done |
| 3 | Lever, Ashby, SmartRecruiters, Workable, Workday | not started |
| 4 | LLM fit assessment + comp estimation | not started |
| 5 | Dedup surfacing rules, digest, full CLI | not started |
| 6 | Scheduling (cron / Claude Code scheduled task) | not started |
