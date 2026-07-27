# jobhunt

Automated targeted job digest — pulls real, currently-open postings from official ATS
APIs, filters and scores them against a fixed candidate profile, and emits a ranked
Markdown digest of roles it hasn't shown you before.

**Build status: Phases 0-6 complete — but no ATS token has been verified against a live
board.** The build environment had no network egress to any ATS host, so the whole
pipeline was developed and tested offline against fixtures. Run
`jobhunt sources check --record` on a networked machine before trusting any output
(see [Tokens are unverified](#-tokens-are-unverified)).

## The trust problem, and how this handles it

A digest that invents a posting, a link, or a salary is worse than no digest. Three
mechanisms enforce that:

1. **No inferred numbers.** Comp is only ever read from a field the employer published.
   The LLM estimator is a separate path that must name its basis or return nothing, and
   every estimate renders as `[est.]` wherever it appears.
2. **Verified board identity.** An ATS token that points at the wrong employer returns
   somebody else's jobs and poisons the digest silently. `jobhunt sources check` asks
   each board who it belongs to and compares that to the registry. Until a token passes,
   every posting from it carries an `unverified_source` flag.
3. **Loud failure.** A dead source produces a warning and a non-zero exit, never silence.
   A board that returns 200 and *zero jobs* after previously returning jobs is treated
   as suspicious too — that's what a renamed JSON key looks like from the outside, and
   it would otherwise read as a clean run.
4. **Links checked in the run that surfaces them.** Every link about to appear in the
   digest is verified live. One that doesn't resolve is marked `[unverified]` rather
   than dropped — the role is still real, only the URL is doubtful.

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

# 2. Collect, filter, score, assess, and write today's digest.
uv run jobhunt run

# 3. Read it.
uv run jobhunt digest latest

# 4. See why a role scored what it did, and what the filters threw away.
uv run jobhunt run --explain --show-rejected --min-score 0 --dry-run

# 5. Inspect what landed.
uv run jobhunt db stats
uv run jobhunt db postings --limit 30
```

`run` needs `ANTHROPIC_API_KEY` for the Stage 2 assessment. Without it the run still
completes on rule scores alone and says so in the output — the digest is never skipped
because the LLM was unavailable. Add `--no-llm` to skip that stage deliberately.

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
            [--min-score N] [--explain] [--show-rejected] [--include-seen]
            [--no-llm] [--max-llm-calls N] [--no-closure-check] [--no-link-check]
            [--format md|html]
jobhunt companies list [--enabled-only] [--ats ATS]
jobhunt companies add NAME --ats ATS [--token T] [--category C] [--relevance R]
jobhunt companies verify NAME [--board-name N]
jobhunt companies disable NAME
jobhunt companies discover [NAME]... [--all-unresolved] [--careers-url URL] [--ats ATS]
jobhunt sources check [--record] [--no-cache]
jobhunt db init | stats | postings [--company NAME] [--limit N]
jobhunt digest latest | list | show DATE
jobhunt publish [--out DIR] [--limit N] [--yes]
jobhunt unpublish [--out DIR] [--yes]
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

## Publishing digests to the site

`jobhunt publish` copies rendered digests into `<repo>/jobhunt/`, so they're served at
`/jobhunt/` alongside the existing landing page.

```bash
uv run jobhunt run --format html     # publishing needs the HTML render
uv run jobhunt publish               # prompts; --yes to skip
git add jobhunt && git commit -m 'publish digest' && git push
```

**These pages are public and search-indexable.** They name the employers being
tracked, the compensation sought, and the assessment behind each match — readable by
a current employer, by the companies listed, and by anyone who finds the URL. That is
what publishing means here; it is deliberate, not a leak.

Two properties keep the blast radius where you put it:

- **Only rendered digests are copied.** `publish` reads no database, no profile, and
  never `config/resume.md`. If a fact isn't in the digest HTML, it can't reach the site.
- **It's a separate command.** A digest never becomes public as a side effect of
  collecting jobs. `jobhunt unpublish` removes everything it wrote, touching nothing
  else in the directory.

Removing the files stops them being served; anything already crawled or archived
elsewhere is outside the repo's control.

Override the destination with `--out` or `JOBHUNT_SITE_DIR`.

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
digest.py      surfacing rules and the Markdown/HTML render
discover.py    proposes ATS tokens from careers pages or slug probes; never records one
llm.py         Stage 2 fit assessment and comp estimation; failure degrades to rule scores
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
≥60 proceed to it.

| Component | Max | How it's earned |
|-----------|-----|-----------------|
| Role family | 30 | family weight × 30 (CS and Industry Solutions 1.0, TPM/PM 0.9, SE/SA 0.5) |
| Domain | 25 | vertical named in the title 25 · two verticals in the body 22 · one 17 · weak signals only 9 |
| Comp | 20 | published and reaches target 20 · published but short 8 · estimated 12/6 · not posted 6 |
| Location | 15 | Houston 15 · remote-US 12 · remote but TZ-pinned 7 · unstated 6 |
| Seniority | 10 | target level 10 · unstated 5 |

Penalties: −15 development ownership, −10 travel over 50%, −10 clearance required.

`--explain` prints this breakdown per role, so a score is always traceable to a reason.

### Stage 2, and what happens when it isn't available

Roles scoring ≥60 — or ≥40 when the title was too vague for the rules to classify —
go to Claude Sonnet 5 for a fit assessment returned as strict JSON:
a 0-100 fit score, "why it fits" lines, watch-outs, and — only when the model can name
a concrete basis — a comp estimate. The final score is `0.4 × rule + 0.6 × llm`.

Anything ≥70 is surfaced; 60-69 lands on a watch list. Cap spend with
`--max-llm-calls N`; the run warns if projected cost passes $3.

The split gate matters more than it looks. An unclassifiable title forfeits all 30 role
points, so a flat 60 would demand near-perfect domain, comp, location *and* seniority —
which means the postings Stage 2 exists to judge were the ones it never saw. Under
`--max-llm-calls` these still sort below clear matches, so a cap spends on certainties
first.

A missing API key, a transport error, or unparseable JSON never aborts the run — the
posting keeps its rule score, picks up an `llm_failed` flag, and the digest still gets
written. A missing assessment is a smaller loss than a missing digest.

## Resolving ATS tokens

Most of the watchlist can't be fetched because its ATS token is unknown. `discover`
proposes candidates and shows the evidence behind each; it never writes.

```bash
# Best evidence: read the employer's own careers page for an ATS link.
uv run jobhunt companies discover "Baker Hughes" --careers-url https://.../careers

# Weaker: derive slug candidates and ask each ATS who owns them.
uv run jobhunt companies discover "Baker Hughes"

# Work through the backlog.
uv run jobhunt companies discover --all-unresolved --limit 10
```

Each proposal prints the `companies add` command that would accept it. A board whose
reported owner doesn't match is shown as a rejection, not a proposal — and name
matching is strict, so `Delta` cannot claim Delta Air Lines. Workday is never probed:
its token carries a tenant, a data centre, and a site, none of which are guessable, so
it resolves from a careers page or not at all.

Accepting a proposal doesn't make it trusted. `sources check --record` is still the
only thing that sets `token_verified`.

## Scheduling

Weekday 07:00 America/Chicago, three ways — cron, launchd, or a Claude Code scheduled
task. Setup, timezone handling, and DST notes are in
[`docs/scheduling.md`](docs/scheduling.md); the scheduled-task prompt lives in
`.claude/scheduled-tasks/jobhunt/SKILL.md` at the repo root.

Runs are idempotent. A posting enters a digest once, when first surfaced; a second run
the same morning reports zero new roles and rewrites the same dated file. Retrying a
failed run, or running by hand after a cron run, is always safe. Use `--quiet` under
cron so the log only grows when something needs you, and alert on the non-zero exit
`run` returns whenever a source failed.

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
| 3 | Lever, Ashby, SmartRecruiters, Workable, Workday | done |
| 4 | LLM fit assessment + comp estimation | done |
| 5 | Dedup surfacing rules, digest, full CLI | done |
| 6 | Scheduling (cron / launchd / Claude Code scheduled task) | done |

Two things are built but unproven, and both need a networked machine:

- **No ATS token is verified.** All 49 registry entries carry `token_verified: false`,
  and 42 of them have `ats: unknown` — including every operator and OEM, which are the
  strongest Houston and domain matches. Resolving those boards is the highest-value
  next step, and `companies discover --all-unresolved` is the tool for it.
- **Fixtures were hand-authored, not recorded.** `tests/fixtures/README.md` has the
  `curl` commands to re-record them against live responses. Until then the adapters are
  tested against my reading of each API, not the API itself.
