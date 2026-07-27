# Scheduling `jobhunt`

Weekday 07:00 America/Chicago, per the spec. Three ways to run it — pick one.

**Before scheduling anything**, run the pre-flight once:

```bash
cd tools/jobhunt
uv run jobhunt sources check --record   # must exit 0
```

A schedule built on unverified tokens produces a digest that looks trustworthy and
isn't. `sources check` exits non-zero until every enabled board is confirmed.

## Runs are idempotent

Two runs in one morning do not double-surface anything. A posting enters the digest
once, when first surfaced (`status='surfaced'` in SQLite); the second run's digest
reports zero new roles and rewrites the same dated file. Retrying a failed run — or
running by hand after a cron run — is always safe.

`jobhunt run` exits non-zero when any source failed, so a wrapper that alerts on
non-zero exit will tell you about a dead board rather than letting the digest quietly
shrink.

---

## Option 1 — cron (Linux, or macOS if you don't mind sleep gaps)

```cron
# jobhunt — weekday 07:00 America/Chicago
CRON_TZ=America/Chicago
ANTHROPIC_API_KEY=sk-ant-...
0 7 * * 1-5 cd /path/to/Kayshewa.github.io/tools/jobhunt && /path/to/uv run jobhunt --quiet run --format html >> data/cron.log 2>&1
```

Notes:

- `CRON_TZ` is honoured by cronie and Vixie cron. If yours ignores it, schedule in UTC
  and remember it drifts an hour across DST.
- `--quiet` suppresses INFO logging; warnings and errors still print, so the log only
  grows when something needs you.
- Use absolute paths. Cron's `PATH` is minimal and won't find `uv`.
- Put the API key in the crontab or a sourced env file — **never** in the repo.

## Option 2 — launchd (macOS, recommended there)

launchd runs a missed job when the machine wakes; cron silently skips it. Write
`~/Library/LaunchAgents/com.kayshewa.jobhunt.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.kayshewa.jobhunt</string>

  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string>
    <string>-lc</string>
    <string>cd /path/to/Kayshewa.github.io/tools/jobhunt &amp;&amp; uv run jobhunt --quiet run --format html</string>
  </array>

  <key>EnvironmentVariables</key>
  <dict>
    <key>ANTHROPIC_API_KEY</key><string>sk-ant-...</string>
  </dict>

  <!-- 07:00 Mon-Fri, local time (launchd follows the system timezone) -->
  <key>StartCalendarInterval</key>
  <array>
    <dict><key>Weekday</key><integer>1</integer><key>Hour</key><integer>7</integer><key>Minute</key><integer>0</integer></dict>
    <dict><key>Weekday</key><integer>2</integer><key>Hour</key><integer>7</integer><key>Minute</key><integer>0</integer></dict>
    <dict><key>Weekday</key><integer>3</integer><key>Hour</key><integer>7</integer><key>Minute</key><integer>0</integer></dict>
    <dict><key>Weekday</key><integer>4</integer><key>Hour</key><integer>7</integer><key>Minute</key><integer>0</integer></dict>
    <dict><key>Weekday</key><integer>5</integer><key>Hour</key><integer>7</integer><key>Minute</key><integer>0</integer></dict>
  </array>

  <key>StandardOutPath</key><string>/tmp/jobhunt.out.log</string>
  <key>StandardErrorPath</key><string>/tmp/jobhunt.err.log</string>
</dict>
</plist>
```

```bash
launchctl load ~/Library/LaunchAgents/com.kayshewa.jobhunt.plist
launchctl start com.kayshewa.jobhunt      # test it now
launchctl unload ~/Library/LaunchAgents/com.kayshewa.jobhunt.plist   # to stop
```

launchd uses the **system** timezone rather than an explicit one, so this stays correct
across DST as long as the machine is set to Central.

> The plist holds the API key in a plaintext file in your home directory. If that isn't
> acceptable, drop `EnvironmentVariables` and have the shell command source a file you
> control the permissions on (`chmod 600`).

## Option 3 — Claude Code scheduled task

`.claude/scheduled-tasks/jobhunt/SKILL.md` drives the same CLI from a Claude Code
scheduled session — useful if you'd rather read the digest in a conversation than open
a file. It runs the identical commands, so the trust properties are the same.

---

## Publishing on a schedule

The digest reaches the site only when `jobhunt publish` runs and the result is
committed. To have the weekday run do that too, extend the command:

```bash
cd /path/to/Kayshewa.github.io/tools/jobhunt \
  && uv run jobhunt --quiet run --format html \
  && uv run jobhunt publish --yes \
  && cd /path/to/Kayshewa.github.io \
  && git add jobhunt \
  && git diff --cached --quiet || (git commit -m "publish digest $(date +%F)" && git push)
```

Notes:

- `--format html` is required; `publish` copies the rendered HTML and won't invent it
  from Markdown.
- `--yes` skips the confirmation prompt, which no cron job can answer. It is the flag
  that turns publishing into an unattended action — worth a moment's thought before
  adding it, because after this every weekday morning puts a new public page up.
- The `git diff --cached --quiet ||` guard keeps a no-new-roles day from producing an
  empty commit.
- Chaining with `&&` means a failed run never publishes a stale or partial digest.
- This needs push credentials available to cron. An SSH key with no passphrase, or a
  credential helper — the API key rules apply here too, so nothing in the repo.

`jobhunt unpublish --yes` followed by a commit takes it all down again.

## Verifying a schedule

```bash
uv run jobhunt db stats        # postings_surfaced should climb over days
uv run jobhunt digest list     # one file per run day
tail -20 data/cron.log         # quiet unless something failed
```

If `postings_surfaced` stops climbing while `postings_total` grows, the filters or the
score threshold are rejecting everything — inspect with:

```bash
uv run jobhunt run --min-score 0 --explain --show-rejected --dry-run
```
