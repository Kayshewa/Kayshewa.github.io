"""Digest rendering (spec §9).

Markdown is the source of truth; the HTML variant is the same data in a single
self-contained file for reading on a phone. Neither renderer computes anything — by
the time we get here every number is settled, so the digest can't disagree with the
database about what was found.

Two rules the renderers enforce:

* A comp figure the employer didn't publish always carries ``[est.]``.
* A posting from an unverified ATS token says so, every time it appears.
"""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from .comp import render as render_comp
from .llm import Usage
from .models import CompSource, SourceHealth
from .pipeline import ScoredPosting

#: Roles at or above this final score are surfaced as top matches (spec §7.2).
SURFACE_THRESHOLD = 70

#: Roles in this band go to the watch list rather than the main digest.
WATCH_LIST_MIN = 60


@dataclass(slots=True)
class ClosedPosting:
    """A previously-surfaced posting whose URL stopped resolving."""

    title: str
    company: str
    url: str


@dataclass(slots=True)
class Digest:
    """Everything one digest needs, already decided."""

    run_date: date
    top_matches: list[ScoredPosting] = field(default_factory=list)
    watch_list: list[ScoredPosting] = field(default_factory=list)
    closed: list[ClosedPosting] = field(default_factory=list)
    checked: list[str] = field(default_factory=list)
    no_new_fits: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    health: list[SourceHealth] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)
    postings_checked: int = 0
    llm_usage: Usage | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def source_failures(self) -> list[SourceHealth]:
        """Sources worth telling the reader about — dead, or suspiciously quiet.

        Includes degraded-but-successful fetches: a board that returns 200 and no jobs
        after previously returning jobs is the failure most likely to go unnoticed.
        """
        return [h for h in self.health if not h.ok or h.degraded]

    @property
    def sources_checked(self) -> int:
        return len(self.health)

    @property
    def filename(self) -> str:
        return f"{self.run_date.isoformat()}.md"


def surfacing_candidates(
    scored: list[ScoredPosting],
    new_ids: set[str],
    *,
    include_seen: bool = False,
) -> list[ScoredPosting]:
    """The postings this run could put in front of a reader, best first.

    Shared with the caller so the link check and the digest agree on exactly which
    postings matter — a liveness check against a different set than the one rendered
    would be worse than none, because it would look like coverage it isn't.
    """
    eligible = [
        item
        for item in scored
        if (include_seen or item.posting.id in new_ids) and item.score >= WATCH_LIST_MIN
    ]
    return sorted(eligible, key=lambda item: item.score, reverse=True)


def build(
    scored: list[ScoredPosting],
    *,
    run_date: date,
    new_ids: set[str],
    health: list[SourceHealth],
    postings_checked: int,
    skipped: list[str] | None = None,
    closed: list[ClosedPosting] | None = None,
    unverified: list[str] | None = None,
    llm_usage: Usage | None = None,
    include_seen: bool = False,
) -> Digest:
    """Sort scored postings into top matches and watch list.

    A posting appears in a digest once, when first surfaced (spec §8) — hence the
    ``new_ids`` filter. ``include_seen`` overrides it for testing.
    """
    ranked = surfacing_candidates(scored, new_ids, include_seen=include_seen)

    top = [item for item in ranked if item.score >= SURFACE_THRESHOLD]
    watch = [item for item in ranked if item.score < SURFACE_THRESHOLD]

    companies_with_hits = {item.posting.company for item in top}
    checked = [h.company for h in health if h.ok]
    no_new_fits = [name for name in checked if name not in companies_with_hits]

    return Digest(
        run_date=run_date,
        top_matches=top,
        watch_list=watch,
        closed=list(closed or []),
        checked=checked,
        no_new_fits=no_new_fits,
        skipped=list(skipped or []),
        health=list(health),
        unverified=list(unverified or []),
        postings_checked=postings_checked,
        llm_usage=llm_usage,
    )


# ---- shared field rendering ----------------------------------------------


def location_label(item: ScoredPosting) -> str:
    location = item.posting.location
    if not location:
        return "location not stated"
    return location


def comp_label(item: ScoredPosting) -> str:
    """Comp with ``[est.]`` on anything the employer didn't publish."""
    return render_comp(item.posting.comp)


def posted_label(item: ScoredPosting) -> str:
    posted = item.posting.posted_at
    if posted is None:
        return "date unknown"
    stamp = posted.date().isoformat()
    if "posted_at_approximate" in item.posting.flags:
        return f"{stamp} (approximate)"
    return stamp


def link_suffix(item: ScoredPosting) -> str:
    """``[unverified]`` next to a link whose liveness check failed (spec §12)."""
    return " [unverified]" if "link_unverified" in item.posting.flags else ""


def caveats(item: ScoredPosting) -> list[str]:
    """Flags a reader must see before acting on the row.

    Reads the filter report as well as the posting: the pipeline copies one onto the
    other, but a caveat is too important to depend on that having happened.
    """
    notes: list[str] = []
    flags = set(item.posting.flags) | set(item.report.flags)
    if "unverified_source" in flags:
        notes.append("source not verified — confirm the employer before applying")
    if "link_unverified" in flags:
        notes.append("link did not resolve when checked — the posting may have moved")
    if "timezone_restricted" in flags:
        notes.append("remote, but pinned to a timezone that excludes US Central")
    if "needs_classification" in flags:
        notes.append("title too vague to classify by rule")
    if "llm_failed" in flags:
        notes.append("LLM assessment failed — rule score only")
    if "llm_skipped_call_cap" in flags:
        notes.append("LLM call cap reached — rule score only")
    if "comp_estimated" in flags:
        notes.append("compensation is an estimate, not published")
    if item.posting.comp.source is CompSource.UNKNOWN:
        notes.append("compensation not posted")
    return notes


def _watch_reason(item: ScoredPosting) -> str:
    if item.assessment and item.assessment.watch_outs:
        return item.assessment.watch_outs[0]
    weakest = min(
        (c for c in item.breakdown.components if c.max_points > 0),
        key=lambda c: c.points / c.max_points,
        default=None,
    )
    if weakest is not None:
        return f"weakest on {weakest.name}: {weakest.detail}"
    return "borderline overall"


# ---- markdown -------------------------------------------------------------


def render_markdown(digest: Digest) -> str:
    lines: list[str] = [f"# Job Digest — {digest.run_date.isoformat()}", ""]

    lines.append(
        f"**{len(digest.top_matches)} new roles ≥{SURFACE_THRESHOLD}** · "
        f"{digest.postings_checked} postings checked · "
        f"{digest.sources_checked} sources · "
        f"{len(digest.source_failures)} source failures"
    )
    lines.append("")

    if digest.unverified:
        lines += [
            "> ⚠️ **Unverified ATS tokens:** " + ", ".join(digest.unverified) + ".",
            "> A wrong token returns another company's jobs. Run "
            "`jobhunt sources check --record` before acting on these.",
            "",
        ]

    lines.append("## Top matches")
    lines.append("")
    if not digest.top_matches:
        lines += ["_Nothing cleared the threshold this run._", ""]
    else:
        for index, item in enumerate(digest.top_matches, start=1):
            lines += _markdown_entry(index, item)

    lines += ["## Watch list (60–69)", ""]
    if digest.watch_list:
        for item in digest.watch_list:
            lines.append(
                f"- **{item.posting.title} — {item.posting.company}** "
                f"({item.score}) — {_watch_reason(item)}"
            )
    else:
        lines.append("_Nothing borderline this run._")
    lines.append("")

    if digest.closed:
        lines += ["## Closed since last run", ""]
        for closed in digest.closed:
            lines.append(f"- {closed.title} — {closed.company} (no longer resolving)")
        lines.append("")

    lines += ["## Coverage", ""]
    lines.append(
        "Checked: " + (", ".join(digest.checked) if digest.checked else "nothing") + "."
    )
    if digest.no_new_fits:
        lines.append("No new fits: " + ", ".join(digest.no_new_fits) + ".")
    if digest.skipped:
        lines.append("Skipped: " + ", ".join(digest.skipped) + ".")
    lines.append("")

    failures = digest.source_failures
    if failures or digest.notes:
        lines += ["## Source health", ""]
        for health in failures:
            marker = "degraded" if health.degraded else "failed"
            lines.append(f"⚠️ {health.company} ({marker}): {health.error}")
        for note in digest.notes:
            lines.append(f"⚠️ {note}")
        lines.append("")

    if digest.llm_usage and digest.llm_usage.calls:
        usage = digest.llm_usage
        lines += [
            "## Run cost",
            "",
            f"{usage.calls} LLM calls · {usage.failures} failed · "
            f"~${usage.estimated_usd:.2f} estimated",
            "",
        ]
        if usage.over_budget:
            lines += ["⚠️ This run exceeded the $3 cost warning threshold.", ""]

    return "\n".join(lines).rstrip() + "\n"


def _markdown_entry(index: int, item: ScoredPosting) -> list[str]:
    lines = [
        f"### {index}. {item.posting.title} — {item.posting.company}",
        "",
        f"**{location_label(item)}** · **{comp_label(item)}** · "
        f"Fit **{item.score}/100** · Posted {posted_label(item)}",
        "",
    ]

    why = item.why_it_fits
    if why:
        lines.append(f"*Why it fits:* {why[0]}")
        for extra in why[1:]:
            lines.append(extra)
    else:
        lines.append(
            "*Why it fits:* not assessed — "
            + ", ".join(f"{c.name} {c.points}/{c.max_points}" for c in item.breakdown.components)
        )
    lines.append("")

    watch = item.watch_outs
    lines.append(f"*Watch-outs:* {watch[0] if watch else 'none identified'}")
    lines.append("")

    notes = caveats(item)
    if notes:
        for note in notes:
            lines.append(f"> ⚠️ {note}")
        lines.append("")

    lines += [f"[Apply →]({item.posting.url}){link_suffix(item)}", "", "---", ""]
    return lines


# ---- html -----------------------------------------------------------------

_CSS = """\
:root { color-scheme: light dark; }
* { box-sizing: border-box; }
body {
  font: 16px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  margin: 0; padding: 1.5rem 1rem 4rem; max-width: 46rem; margin-inline: auto;
  background: #fbfaf8; color: #1b1a17;
}
@media (prefers-color-scheme: dark) {
  body { background: #14140f; color: #e9e6df; }
  .card { background: #1e1e18 !important; border-color: #33322a !important; }
  .meta { color: #a8a496 !important; }
  a { color: #8fbcff !important; }
  .warn { background: #2e2413 !important; border-color: #6b5220 !important; color: #f0d9a8 !important; }
}
h1 { font-size: 1.6rem; margin: 0 0 .25rem; }
h2 { font-size: 1.1rem; margin: 2rem 0 .75rem; text-transform: uppercase;
     letter-spacing: .06em; color: #7a7566; }
.summary { color: #55513f; margin: 0 0 1.5rem; }
.card { border: 1px solid #e2ded2; border-radius: 10px; padding: 1rem 1.1rem;
        margin-bottom: 1rem; background: #fff; }
.title { font-weight: 650; font-size: 1.05rem; margin: 0 0 .35rem; }
.meta { color: #6c6858; font-size: .9rem; margin: 0 0 .75rem; }
.score { font-variant-numeric: tabular-nums; font-weight: 700; }
.why { margin: 0 0 .6rem; }
.why li { margin-bottom: .25rem; }
.watch { margin: 0 0 .75rem; }
.label { font-weight: 650; }
.warn { background: #fdf5e3; border: 1px solid #e8d9ab; color: #6b5220;
        border-radius: 8px; padding: .5rem .7rem; margin: .5rem 0; font-size: .88rem; }
a { color: #1a56b8; }
.apply { display: inline-block; font-weight: 650; text-decoration: none;
         border: 1px solid currentColor; border-radius: 6px; padding: .35rem .8rem; }
ul { padding-left: 1.2rem; }
.coverage { font-size: .9rem; color: #6c6858; }
table { width: 100%; border-collapse: collapse; }
.scroll { overflow-x: auto; }
"""


def render_html(digest: Digest) -> str:
    """A single self-contained file — no external assets, readable on a phone."""

    def esc(text: str) -> str:
        return html.escape(str(text), quote=True)

    parts: list[str] = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>Job Digest — {esc(digest.run_date.isoformat())}</title>",
        f"<style>{_CSS}</style></head><body>",
        f"<h1>Job Digest — {esc(digest.run_date.isoformat())}</h1>",
        f'<p class="summary"><strong>{len(digest.top_matches)} new roles '
        f"≥{SURFACE_THRESHOLD}</strong> · {digest.postings_checked} postings checked · "
        f"{digest.sources_checked} sources · {len(digest.source_failures)} source failures</p>",
    ]

    if digest.unverified:
        parts.append(
            '<p class="warn"><strong>Unverified ATS tokens:</strong> '
            + esc(", ".join(digest.unverified))
            + ". A wrong token returns another company's jobs — run "
            "<code>jobhunt sources check --record</code> before acting on these.</p>"
        )

    parts.append("<h2>Top matches</h2>")
    if not digest.top_matches:
        parts.append("<p>Nothing cleared the threshold this run.</p>")
    for item in digest.top_matches:
        parts.append('<div class="card">')
        parts.append(
            f'<p class="title">{esc(item.posting.title)} — {esc(item.posting.company)}</p>'
        )
        parts.append(
            f'<p class="meta">{esc(location_label(item))} · {esc(comp_label(item))} · '
            f'<span class="score">{item.score}/100</span> · '
            f"Posted {esc(posted_label(item))}</p>"
        )
        why = item.why_it_fits
        if why:
            parts.append('<ul class="why">')
            parts += [f"<li>{esc(line)}</li>" for line in why]
            parts.append("</ul>")
        watch = item.watch_outs
        parts.append(
            f'<p class="watch"><span class="label">Watch-outs:</span> '
            f"{esc(watch[0] if watch else 'none identified')}</p>"
        )
        for note in caveats(item):
            parts.append(f'<p class="warn">{esc(note)}</p>')
        parts.append(
            f'<a class="apply" href="{esc(str(item.posting.url))}">Apply →</a>'
            f"{esc(link_suffix(item))}"
        )
        parts.append("</div>")

    parts.append("<h2>Watch list (60–69)</h2>")
    if digest.watch_list:
        parts.append("<ul>")
        for item in digest.watch_list:
            parts.append(
                f"<li><strong>{esc(item.posting.title)} — {esc(item.posting.company)}</strong> "
                f"({item.score}) — {esc(_watch_reason(item))}</li>"
            )
        parts.append("</ul>")
    else:
        parts.append("<p>Nothing borderline this run.</p>")

    if digest.closed:
        parts.append("<h2>Closed since last run</h2><ul>")
        for closed in digest.closed:
            parts.append(
                f"<li>{esc(closed.title)} — {esc(closed.company)} (no longer resolving)</li>"
            )
        parts.append("</ul>")

    parts.append("<h2>Coverage</h2>")
    parts.append(
        '<p class="coverage">Checked: '
        + esc(", ".join(digest.checked) if digest.checked else "nothing")
        + "."
        + (f" No new fits: {esc(', '.join(digest.no_new_fits))}." if digest.no_new_fits else "")
        + (f" Skipped: {esc(', '.join(digest.skipped))}." if digest.skipped else "")
        + "</p>"
    )

    failures = digest.source_failures
    if failures or digest.notes:
        parts.append("<h2>Source health</h2>")
        for health in failures:
            marker = "degraded" if health.degraded else "failed"
            parts.append(
                f'<p class="warn">{esc(health.company)} ({marker}): {esc(health.error or "")}</p>'
            )
        for note in digest.notes:
            parts.append(f'<p class="warn">{esc(note)}</p>')

    if digest.llm_usage and digest.llm_usage.calls:
        usage = digest.llm_usage
        parts.append("<h2>Run cost</h2>")
        parts.append(
            f'<p class="coverage">{usage.calls} LLM calls · {usage.failures} failed · '
            f"~${usage.estimated_usd:.2f} estimated</p>"
        )
        if usage.over_budget:
            parts.append(
                '<p class="warn">This run exceeded the $3 cost warning threshold.</p>'
            )

    parts.append("</body></html>")
    return "\n".join(parts) + "\n"


# ---- persistence ----------------------------------------------------------


def write(digest: Digest, digest_dir: Path, *, fmt: str = "md") -> Path:
    """Write the digest and return its path. Markdown is always written."""
    digest_dir.mkdir(parents=True, exist_ok=True)

    markdown_path = digest_dir / f"{digest.run_date.isoformat()}.md"
    markdown_path.write_text(render_markdown(digest), encoding="utf-8")

    if fmt == "html":
        html_path = digest_dir / f"{digest.run_date.isoformat()}.html"
        html_path.write_text(render_html(digest), encoding="utf-8")
        return html_path

    return markdown_path


def list_digests(digest_dir: Path) -> list[Path]:
    """Every stored digest, newest first."""
    if not digest_dir.is_dir():
        return []
    return sorted(digest_dir.glob("*.md"), reverse=True)


def latest_digest(digest_dir: Path) -> Path | None:
    digests = list_digests(digest_dir)
    return digests[0] if digests else None


def parse_digest_date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()
