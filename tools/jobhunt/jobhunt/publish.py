"""Copy rendered digests into the public site directory.

This is the one part of the tool that makes something world-readable, so it is a
separate command rather than a step of ``run``. Publishing on a schedule is possible
(see ``docs/scheduling.md``) but has to be asked for; a digest never reaches the web
as a side effect of collecting jobs.

Two rules hold the blast radius:

* **Only already-rendered digests are copied.** Nothing here reads the database, the
  profile, or ``config/resume.md``. If a fact isn't in the HTML the digest renderer
  produced, it cannot appear on the site.
* **Publishing is reversible and enumerable.** Everything written lands in one
  directory, listed in one index, and ``unpublish`` removes the lot.

What lands on the site is a record of an active job search — employers, comp
expectations, and assessment text — under a public URL that search engines will
index. That is the intended behaviour here, and it is worth knowing rather than
discovering.
"""

from __future__ import annotations

import html
import re
import shutil
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from .logging import get_logger

log = get_logger("publish")

#: Digest filenames are dates. Anything else in the directory is not ours to copy.
_DIGEST_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}$")

#: Written next to the published digests so a later `unpublish` knows what it owns,
#: and so a human reading the repo can tell the directory is generated.
README_NAME = "README.md"

_INDEX_CSS = """\
:root { color-scheme: light dark; }
* { box-sizing: border-box; }
body {
  font: 16px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  margin: 0; padding: 2rem 1rem 5rem; max-width: 44rem; margin-inline: auto;
  background: #fbfaf8; color: #1b1a17;
}
@media (prefers-color-scheme: dark) {
  body { background: #14140f; color: #e9e6df; }
  a.entry { background: #1e1e18 !important; border-color: #33322a !important; }
  a.entry:hover { border-color: #4d4b3e !important; }
  .muted { color: #a8a496 !important; }
  a { color: #8fbcff; }
}
h1 { font-size: 1.7rem; margin: 0 0 .4rem; }
.lede { color: #55513f; margin: 0 0 2rem; }
.muted { color: #7a7566; }
a.entry {
  display: flex; justify-content: space-between; align-items: baseline; gap: 1rem;
  border: 1px solid #e2ded2; border-radius: 10px; background: #fff;
  padding: .9rem 1.1rem; margin-bottom: .6rem; text-decoration: none; color: inherit;
}
a.entry:hover { border-color: #c9c3b0; }
a.entry .date { font-weight: 600; }
footer { margin-top: 3rem; font-size: .85rem; }
"""


@dataclass(slots=True)
class PublishResult:
    published: list[Path] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    index: Path | None = None

    @property
    def count(self) -> int:
        return len(self.published)


def available(digest_dir: Path) -> list[date]:
    """Every digest date that has been rendered to HTML, newest first."""
    if not digest_dir.is_dir():
        return []
    dates: list[date] = []
    for path in digest_dir.glob("*.html"):
        if _DIGEST_NAME.match(path.stem):
            dates.append(date.fromisoformat(path.stem))
    return sorted(dates, reverse=True)


def missing_html(digest_dir: Path) -> list[str]:
    """Digest dates that exist only as Markdown, so there is nothing to publish.

    Named separately because the fix is a command the reader has to run
    (``jobhunt run --format html``), not something publishing can do for them —
    re-rendering an old digest would mean rebuilding it from today's data.
    """
    if not digest_dir.is_dir():
        return []
    rendered = {path.stem for path in digest_dir.glob("*.html")}
    return sorted(
        (path.stem for path in digest_dir.glob("*.md") if path.stem not in rendered),
        reverse=True,
    )


def publish(digest_dir: Path, site_dir: Path, *, limit: int | None = None) -> PublishResult:
    """Copy rendered digests into ``site_dir`` and write an index over them."""
    result = PublishResult(skipped=missing_html(digest_dir))
    dates = available(digest_dir)
    if limit is not None:
        dates = dates[:limit]

    if not dates:
        return result

    site_dir.mkdir(parents=True, exist_ok=True)
    for stamp in dates:
        name = f"{stamp.isoformat()}.html"
        target = site_dir / name
        shutil.copyfile(digest_dir / name, target)
        result.published.append(target)
        log.info("published digest", extra={"date": stamp.isoformat(), "path": str(target)})

    result.index = site_dir / "index.html"
    result.index.write_text(render_index(dates), encoding="utf-8")
    (site_dir / README_NAME).write_text(_readme(), encoding="utf-8")
    return result


def unpublish(site_dir: Path) -> int:
    """Remove every published digest and the index. Returns how many files went.

    Deletes only the files publishing creates — dated digests, the index, and the
    generated README — so an unrelated file that ended up in the directory survives
    rather than being swept up by a wildcard.
    """
    if not site_dir.is_dir():
        return 0

    removed = 0
    for path in sorted(site_dir.glob("*.html")):
        if path.name == "index.html" or _DIGEST_NAME.match(path.stem):
            path.unlink()
            removed += 1

    readme = site_dir / README_NAME
    if readme.is_file():
        readme.unlink()
        removed += 1

    log.info("unpublished", extra={"removed": removed, "path": str(site_dir)})
    return removed


def render_index(dates: list[date]) -> str:
    """A dated list of published digests, self-contained and readable on a phone."""

    def esc(text: str) -> str:
        return html.escape(str(text), quote=True)

    newest = dates[0] if dates else None
    parts = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>Job Digest</title>",
        f"<style>{_INDEX_CSS}</style></head><body>",
        "<h1>Job Digest</h1>",
        '<p class="lede">Open roles pulled from employers\' own applicant tracking '
        "systems, scored against a fixed profile, and listed the day they first "
        "appeared. Every link goes to the employer's posting; every figure the "
        "employer did not publish is marked <code>[est.]</code>.</p>",
    ]

    if newest is not None:
        parts.append(
            f'<p class="muted">Most recent: <a href="{esc(newest.isoformat())}.html">'
            f"{esc(newest.strftime('%-d %B %Y'))}</a> · {len(dates)} "
            f"digest{'s' if len(dates) != 1 else ''} published.</p>"
        )

    for stamp in dates:
        parts.append(
            f'<a class="entry" href="{esc(stamp.isoformat())}.html">'
            f'<span class="date">{esc(stamp.strftime("%-d %B %Y"))}</span>'
            f'<span class="muted">{esc(stamp.isoformat())}</span></a>'
        )

    parts.append(
        '<footer class="muted">Generated by '
        '<a href="https://github.com/Kayshewa/Kayshewa.github.io/tree/main/tools/jobhunt">'
        "jobhunt</a>. Postings are copied from public job-board APIs and are only as "
        "current as the run that collected them.</footer>"
    )
    parts.append("</body></html>")
    return "\n".join(parts)


def _readme() -> str:
    return (
        "# Published job digests\n\n"
        "**Generated — do not edit by hand.** Every file here is written by\n"
        "`jobhunt publish` and will be overwritten on the next run.\n\n"
        "These pages are public and indexable: they name the employers being tracked,\n"
        "the compensation being sought, and the assessment text behind each match.\n"
        "That is deliberate, but it is worth re-reading before adding to it.\n\n"
        "To take the whole thing down:\n\n"
        "```bash\n"
        "cd tools/jobhunt && uv run jobhunt unpublish\n"
        "git commit -am 'remove published digests' && git push\n"
        "```\n\n"
        "Removing the files stops them being served. Anything already crawled by a\n"
        "search engine or archived elsewhere is outside the repo's control.\n"
    )
