"""Command line interface.

Phase 0/1 surface: ``run`` (fetch → normalize → store, no filtering yet),
``companies``, ``sources check``, and ``db``. Filtering, scoring, and the digest arrive
in later phases; the commands that would lie about being implemented are absent rather
than stubbed.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click

from . import __version__
from .comp import render as render_comp
from .config import Config, ConfigError, load_config, save_companies
from .db import Database, open_db, utcnow
from .digest import SURFACE_THRESHOLD, ClosedPosting
from .discover import discover
from .publish import available, missing_html, publish, unpublish
from .digest import build as build_digest
from .digest import latest_digest, list_digests, surfacing_candidates, write as write_digest
from .http import HttpClient
from .llm import COST_WARNING_USD, LLMClient, LLMUnavailable, Usage
from .logging import configure, get_logger
from .models import ATS, Category, Company, PostingStatus
from .pipeline import (
    Closure,
    CollectionResult,
    assess,
    collect,
    detect_closures,
    detect_coverage_regressions,
    run_stats,
    verify_links,
)
from .sources import adapter_for
from .sources.base import SourceError

log = get_logger("cli")


class Context:
    """Shared CLI state, built once in the group callback."""

    def __init__(self, config: Config) -> None:
        self.config = config


pass_ctx = click.make_pass_decorator(Context)


def _load(config_dir: Path | None, data_dir: Path | None) -> Config:
    try:
        return load_config(config_dir, data_dir)
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc


@click.group()
@click.version_option(__version__, prog_name="jobhunt")
@click.option("--config-dir", type=click.Path(path_type=Path), default=None, help="Override config/ location.")
@click.option("--data-dir", type=click.Path(path_type=Path), default=None, help="Override data/ location.")
@click.option("-v", "--verbose", is_flag=True, help="Debug logging.")
@click.option("-q", "--quiet", is_flag=True, help="Warnings and errors only (for cron).")
@click.option("--log-json", is_flag=True, help="Emit logs as JSON lines.")
@click.pass_context
def main(
    ctx: click.Context,
    config_dir: Path | None,
    data_dir: Path | None,
    verbose: bool,
    quiet: bool,
    log_json: bool,
) -> None:
    """Automated targeted job digest."""
    configure(verbose=verbose, quiet=quiet, json_format=log_json)
    ctx.obj = Context(_load(config_dir, data_dir))


# ---- run -----------------------------------------------------------------


@main.command("run")
@click.option("--dry-run", is_flag=True, help="Fetch and score, but write nothing to the DB or disk.")
@click.option("--company", "company_names", multiple=True, help="Limit to these companies (repeatable).")
@click.option("--no-cache", is_flag=True, help="Bypass the 6-hour response cache.")
@click.option("--limit", type=int, default=20, show_default=True, help="How many postings to print.")
@click.option("--min-score", type=int, default=60, show_default=True, help="Hide roles scoring below this.")
@click.option("--explain", is_flag=True, help="Show the score breakdown for each role.")
@click.option("--show-rejected", is_flag=True, help="List what the hard filters dropped, and why.")
@click.option("--include-seen", is_flag=True, help="Re-surface postings already shown in a past digest.")
@click.option("--no-llm", is_flag=True, help="Skip the LLM stage; rule scores only.")
@click.option("--max-llm-calls", type=int, default=None, help="Cap the number of LLM calls this run.")
@click.option("--no-closure-check", is_flag=True, help="Skip liveness checks on postings that vanished.")
@click.option("--no-link-check", is_flag=True, help="Skip liveness checks on links about to be surfaced.")
@click.option("--format", "fmt", type=click.Choice(["md", "html"]), default="md", show_default=True)
@pass_ctx
def run_cmd(
    ctx: Context,
    dry_run: bool,
    company_names: tuple[str, ...],
    no_cache: bool,
    limit: int,
    min_score: int,
    explain: bool,
    show_rejected: bool,
    include_seen: bool,
    no_llm: bool,
    max_llm_calls: int | None,
    no_closure_check: bool,
    no_link_check: bool,
    fmt: str,
) -> None:
    """Fetch, filter, score, and write today's digest."""
    config = ctx.config
    targets = _resolve_companies(config, company_names)

    fetchable = [c for c in targets if c.fetchable]
    if not fetchable:
        raise click.ClickException(
            "no fetchable companies — every match is disabled or has no ATS token resolved."
        )

    unverified = [c.name for c in fetchable if not c.token_verified]
    started = utcnow()

    options = ReportOptions(
        limit=limit,
        min_score=min_score,
        explain=explain,
        show_rejected=show_rejected,
        unverified=unverified,
    )
    notes: list[str] = []

    with HttpClient(cache_dir=config.cache_dir, use_cache=not no_cache) as http:
        if dry_run:
            result = collect(config, http, db=None, companies=targets, now=started)
            _run_llm_stage(result, config, no_llm, max_llm_calls, notes)
            _report(result, options, dry_run=True)
            _echo_digest_summary(result, notes)
            return

        with open_db(config.db_path) as db:
            run_id = db.start_run(started)
            result = collect(config, http, db=db, companies=targets, now=started)

            notes.extend(detect_coverage_regressions(db, result.health))

            usage = _run_llm_stage(result, config, no_llm, max_llm_calls, notes)

            candidates = surfacing_candidates(
                result.scored, result.new_ids, include_seen=include_seen
            )
            if not no_link_check:
                dead = verify_links(candidates, http)
                if dead:
                    notes.append(
                        f"{dead} of {len(candidates)} surfacing links did not resolve — "
                        "they are marked [unverified] in the digest"
                    )

            closures: list[Closure] = []
            if not no_closure_check:
                seen = {posting.id for posting in result.postings}
                closures = detect_closures(db, http, seen)

            digest = build_digest(
                result.scored,
                run_date=started.date(),
                new_ids=result.new_ids,
                health=result.health,
                postings_checked=len(result.postings),
                skipped=result.skipped,
                closed=[
                    ClosedPosting(title=c.title, company=c.company, url=c.url) for c in closures
                ],
                unverified=unverified,
                llm_usage=usage,
                include_seen=include_seen,
            )
            digest.notes = notes

            path = write_digest(digest, config.digest_dir, fmt=fmt)
            db.mark_surfaced([item.posting.id for item in digest.top_matches])

            stats = run_stats(result, started)
            db.record_health(run_id, result.health)
            db.finish_run(run_id, stats)

            _report(result, options, dry_run=False)
            click.echo()
            click.echo(
                f"Digest: {len(digest.top_matches)} new roles ≥{SURFACE_THRESHOLD}, "
                f"{len(digest.watch_list)} on the watch list → {path}"
            )
            _echo_digest_summary(result, notes)

    if result.sources_failed:
        sys.exit(1)


def _run_llm_stage(
    result: CollectionResult,
    config: Config,
    no_llm: bool,
    max_llm_calls: int | None,
    notes: list[str],
) -> Usage | None:
    """Run Stage 2 if it's available. A missing key degrades the run, never kills it."""
    if no_llm:
        notes.append("LLM stage skipped (--no-llm) — scores are rule-based only")
        return None
    try:
        llm = LLMClient()
    except LLMUnavailable as exc:
        notes.append(f"LLM stage unavailable: {exc}")
        log.warning("llm stage unavailable", extra={"reason": str(exc)})
        return None

    assess(result, llm, config, max_calls=max_llm_calls)
    if llm.usage.over_budget:
        notes.append(
            f"run cost ~${llm.usage.estimated_usd:.2f}, above the "
            f"${COST_WARNING_USD:.0f} warning threshold"
        )
    return llm.usage


def _echo_digest_summary(result: CollectionResult, notes: list[str]) -> None:
    for note in notes:
        click.secho(f"⚠ {note}", fg="yellow")


def _resolve_companies(config: Config, names: tuple[str, ...]) -> list[Company]:
    if not names:
        return config.companies
    resolved: list[Company] = []
    for name in names:
        company = config.company(name)
        if company is None:
            raise click.ClickException(f"unknown company: {name}")
        resolved.append(company)
    return resolved


@dataclass(slots=True)
class ReportOptions:
    limit: int
    min_score: int
    explain: bool
    show_rejected: bool
    unverified: list[str]


def _report(result: CollectionResult, options: ReportOptions, *, dry_run: bool) -> None:
    click.echo()
    mode = " (dry run — nothing stored)" if dry_run else ""
    click.echo(
        f"{len(result.postings)} postings from {result.sources_ok} sources{mode} · "
        f"{len(result.new_ids)} new · {len(result.scored)} passed filters · "
        f"{len(result.rejected)} dropped · {result.sources_failed} source failures"
    )

    if options.unverified:
        click.echo()
        click.secho("⚠ unverified ATS tokens: " + ", ".join(options.unverified), fg="yellow")
        click.secho(
            "  A wrong token returns another company's jobs. Run `jobhunt sources check --record`.",
            fg="yellow",
        )

    ranked = result.ranked(options.min_score)
    if ranked:
        click.echo()
        assessed = sum(1 for item in ranked if item.assessment is not None)
        basis = (
            f"{assessed} LLM-assessed" if assessed else "rule score only, no LLM assessment"
        )
        click.echo(f"Roles scoring ≥{options.min_score} ({basis}):")
        for item in ranked[: options.limit]:
            posting = item.posting
            location = posting.location or "location not stated"
            posted = posting.posted_at.date().isoformat() if posting.posted_at else "date unknown"
            click.echo()
            click.secho(
                f"  {item.score:>3}/100  {posting.company} — {posting.title}", bold=True
            )
            click.echo(f"           {location} · {render_comp(item.report.comp)} · posted {posted}")
            click.echo(f"           {posting.url}")
            if posting.flags:
                click.echo(f"           flags: {', '.join(posting.flags)}")
            if options.explain:
                click.echo(item.breakdown.explain())
        if len(ranked) > options.limit:
            click.echo(f"\n  … {len(ranked) - options.limit} more (raise --limit)")
    elif result.scored:
        best = max(item.score for item in result.scored)
        click.echo(f"\nNothing scored ≥{options.min_score}. Best was {best}/100.")

    if options.show_rejected and result.rejected:
        click.echo()
        click.echo("Dropped by the hard filters:")
        for rejected in result.rejected[: options.limit]:
            click.echo(f"  · {rejected.posting.title} — {rejected.reason}")
        if len(result.rejected) > options.limit:
            click.echo(f"  … {len(result.rejected) - options.limit} more")

    if result.skipped:
        click.echo()
        click.echo(f"Skipped: {', '.join(result.skipped)}")

    failures = [h for h in result.health if not h.ok]
    if failures:
        click.echo()
        click.secho("Source health:", fg="red")
        for health in failures:
            marker = "degraded" if health.degraded else "failed"
            click.secho(f"  ⚠ {health.company} ({marker}): {health.error}", fg="red")


# ---- companies -----------------------------------------------------------


@main.group("companies")
def companies_group() -> None:
    """Manage the company registry."""


@companies_group.command("list")
@click.option("--enabled-only", is_flag=True, help="Hide disabled entries.")
@click.option("--ats", "ats_filter", default=None, help="Filter by ATS.")
@pass_ctx
def companies_list(ctx: Context, enabled_only: bool, ats_filter: str | None) -> None:
    """Show the registry."""
    rows = ctx.config.companies
    if enabled_only:
        rows = [c for c in rows if c.enabled]
    if ats_filter:
        rows = [c for c in rows if c.ats.value == ats_filter.lower()]

    if not rows:
        click.echo("no companies match")
        return

    click.echo(f"{'company':<22} {'ats':<16} {'token':<20} {'on':<4} {'verified':<9} relevance")
    for company in rows:
        click.echo(
            f"{company.name:<22} {company.ats.value:<16} {(company.token or '-'):<20} "
            f"{('yes' if company.enabled else 'no'):<4} "
            f"{('yes' if company.token_verified else 'NO'):<9} {company.domain_relevance:.1f}"
        )
    click.echo()
    click.echo(
        f"{len(rows)} shown · {sum(1 for c in rows if c.fetchable)} fetchable · "
        f"{sum(1 for c in rows if not c.token_verified)} with unverified tokens"
    )


@companies_group.command("add")
@click.argument("name")
@click.option("--ats", required=True, type=click.Choice([a.value for a in ATS]))
@click.option("--token", default=None, help="ATS board token.")
@click.option("--category", type=click.Choice([c.value for c in Category]), default=Category.AI_SAAS.value)
@click.option("--relevance", type=float, default=0.5, help="0-1 domain relevance.")
@click.option("--notes", default="")
@pass_ctx
def companies_add(
    ctx: Context,
    name: str,
    ats: str,
    token: str | None,
    category: str,
    relevance: float,
    notes: str,
) -> None:
    """Add a company. The token starts unverified — that is deliberate."""
    config = ctx.config
    if config.company(name) is not None:
        raise click.ClickException(f"{name} is already in the registry")

    company = Company(
        name=name,
        ats=ATS(ats),
        token=token,
        category=Category(category),
        domain_relevance=relevance,
        enabled=True,
        token_verified=False,
        notes=notes,
    )
    save_companies(config.config_dir, [*config.companies, company])
    click.echo(f"added {name} ({ats}, token={token or 'none'}) — token unverified")
    click.echo("run `jobhunt sources check --record` before trusting its postings")


@companies_group.command("verify")
@click.argument("name")
@click.option("--board-name", default=None, help="What the board calls itself, for the record.")
@pass_ctx
def companies_verify(ctx: Context, name: str, board_name: str | None) -> None:
    """Record that you confirmed this board belongs to this employer.

    For Lever, Ashby, and Workday there is no employer name in the API to check
    against, so this is the only way a token becomes trusted. Only run it after
    actually opening a posting URL from `sources check` and recognising the employer.
    """
    config = ctx.config
    company = config.company(name)
    if company is None:
        raise click.ClickException(f"unknown company: {name}")

    updated = [
        c.model_copy(update={"token_verified": True, "board_name": board_name or c.board_name})
        if c.name == company.name
        else c
        for c in config.companies
    ]
    save_companies(config.config_dir, updated)
    click.echo(f"marked {company.name} as verified — its postings will no longer be flagged")


@companies_group.command("disable")
@click.argument("name")
@pass_ctx
def companies_disable(ctx: Context, name: str) -> None:
    """Stop fetching a company without deleting its history."""
    config = ctx.config
    company = config.company(name)
    if company is None:
        raise click.ClickException(f"unknown company: {name}")

    updated = [
        c.model_copy(update={"enabled": False}) if c.name == company.name else c
        for c in config.companies
    ]
    save_companies(config.config_dir, updated)
    click.echo(f"disabled {company.name}")


@companies_group.command("discover")
@click.argument("names", nargs=-1)
@click.option("--all-unresolved", is_flag=True, help="Every company with no ATS resolved.")
@click.option("--careers-url", default=None, help="Read this page for an ATS link (one company only).")
@click.option("--ats", "ats_filter", multiple=True, type=click.Choice([a.value for a in ATS if a != ATS.UNKNOWN]), help="Probe only these ATSes.")
@click.option("--limit", type=int, default=10, show_default=True, help="Max companies to work through.")
@click.option("--no-cache", is_flag=True, help="Bypass the response cache.")
@pass_ctx
def companies_discover(
    ctx: Context,
    names: tuple[str, ...],
    all_unresolved: bool,
    careers_url: str | None,
    ats_filter: tuple[str, ...],
    limit: int,
    no_cache: bool,
) -> None:
    """Propose ATS tokens for companies that have none. Never writes anything.

    Most of the watchlist can't be fetched because its ATS token is unknown. This
    proposes candidates and shows the evidence for each; you decide. Nothing is
    recorded, because a token that turns out to belong to a different employer would
    poison the digest silently (spec §13).
    """
    config = ctx.config

    if all_unresolved:
        targets = [c for c in config.companies if c.enabled and c.ats is ATS.UNKNOWN][:limit]
    elif names:
        targets = [_lookup(config, name) for name in names]
    else:
        raise click.ClickException("name at least one company, or pass --all-unresolved")

    if careers_url and len(targets) != 1:
        raise click.ClickException("--careers-url applies to a single company")
    if not targets:
        click.echo("nothing to discover — every enabled company already has an ATS")
        return

    wanted = [ATS(value) for value in ats_filter] or None
    found = 0

    with HttpClient(cache_dir=config.cache_dir, use_cache=not no_cache) as http:
        for company in targets:
            click.secho(f"\n{company.name}", bold=True)
            result = discover(http, company.name, careers_url=careers_url, ats_filter=wanted)

            for error in result.errors:
                click.secho(f"  ! {error}", fg="yellow")

            for proposal in result.proposals:
                found += 1
                click.secho(
                    f"  → {proposal.ats.value:<16} {proposal.token:<28} {proposal.evidence.value}",
                    fg="green" if proposal.rank <= 1 else "yellow",
                )
                if proposal.board_name:
                    click.echo(f"      board reports '{proposal.board_name}'")
                if proposal.postings is not None:
                    click.echo(f"      {proposal.postings} postings")
                if proposal.detail:
                    click.echo(f"      {proposal.detail}")
                click.echo(f"      {proposal.as_command()}")

            for rejection in result.rejected:
                click.secho(
                    f"  ✗ {rejection.ats.value:<16} {rejection.token:<28} "
                    f"belongs to '{rejection.board_name}' — not yours",
                    fg="red",
                )

            if not result.proposals:
                click.echo(f"  nothing found in {result.tried} probe(s)")

    click.echo()
    if found:
        click.echo(
            f"{found} proposal(s). Nothing was written — add the ones you trust, then run "
            "`jobhunt sources check --record` to verify them."
        )
    else:
        click.echo("no proposals. Try --careers-url with the company's own careers page.")


def _lookup(config: Config, name: str) -> Company:
    company = config.company(name)
    if company is None:
        # Discovery is for companies that may not be in the registry yet, so an
        # unknown name is a normal input rather than an error.
        return Company(name=name)
    return company


# ---- publish -------------------------------------------------------------


@main.command("publish")
@click.option("--out", type=click.Path(path_type=Path), default=None, help="Where to write (default: <repo>/jobhunt).")
@click.option("--limit", type=int, default=None, help="Publish only the N most recent digests.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt (for scripts).")
@pass_ctx
def publish_cmd(ctx: Context, out: Path | None, limit: int | None, yes: bool) -> None:
    """Copy rendered digests into the public site directory.

    Separate from ``run`` on purpose: this is the step that makes a digest
    world-readable, and it should be something you asked for rather than something
    that happened. Only already-rendered HTML digests are copied — nothing here reads
    the database, the profile, or your resume.
    """
    site_dir = out or ctx.config.site_dir
    ready = available(ctx.config.digest_dir)

    if not ready:
        pending = missing_html(ctx.config.digest_dir)
        if pending:
            raise click.ClickException(
                f"{len(pending)} digest(s) exist but only as Markdown. "
                "Re-run with `jobhunt run --format html` to render one for publishing."
            )
        raise click.ClickException(f"no digests to publish in {ctx.config.digest_dir}")

    count = len(ready) if limit is None else min(limit, len(ready))
    if not yes:
        click.echo(
            f"About to publish {count} digest(s) to {site_dir}.\n"
            "These pages become public and search-indexable: they name the employers "
            "being tracked, the compensation sought, and the assessment behind each "
            "match."
        )
        click.confirm("Continue?", abort=True)

    result = publish(ctx.config.digest_dir, site_dir, limit=limit)

    click.echo(f"published {result.count} digest(s) → {site_dir}")
    if result.index:
        click.echo(f"index: {result.index}")
    for stem in result.skipped:
        click.secho(
            f"  ⚠ {stem} has no HTML — re-run that day with --format html to include it",
            fg="yellow",
        )
    click.echo("\nNot live yet — commit and push the site directory to publish.")


@main.command("unpublish")
@click.option("--out", type=click.Path(path_type=Path), default=None, help="Where to clear (default: <repo>/jobhunt).")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@pass_ctx
def unpublish_cmd(ctx: Context, out: Path | None, yes: bool) -> None:
    """Remove every published digest and the index."""
    site_dir = out or ctx.config.site_dir
    if not site_dir.is_dir():
        click.echo(f"nothing published at {site_dir}")
        return

    if not yes:
        click.confirm(f"Remove published digests from {site_dir}?", abort=True)

    removed = unpublish(site_dir)
    click.echo(f"removed {removed} file(s) from {site_dir}")
    click.echo(
        "Commit and push to take them off the site. Anything already crawled or "
        "archived elsewhere is outside the repo's control."
    )


# ---- sources -------------------------------------------------------------


@main.group("sources")
def sources_group() -> None:
    """Adapter health and token verification."""


@sources_group.command("check")
@click.option("--record", is_flag=True, help="Write token_verified back to companies.yaml on a match.")
@click.option("--no-cache", is_flag=True, help="Bypass the response cache.")
@pass_ctx
def sources_check(ctx: Context, record: bool, no_cache: bool) -> None:
    """Pre-flight: confirm every enabled board is reachable and belongs to the right employer.

    This is the gate that makes the digest trustworthy. Greenhouse reports the board
    owner's own name; if it doesn't match the configured company, the token is pointed at
    somebody else's jobs and the run would be poisoned silently.
    """
    config = ctx.config
    targets = [c for c in config.companies if c.fetchable]
    if not targets:
        raise click.ClickException("no fetchable companies configured")

    verified: dict[str, str] = {}
    problems = 0

    with HttpClient(cache_dir=config.cache_dir, use_cache=not no_cache) as http:
        for company in targets:
            adapter_cls = adapter_for(company.ats)
            if adapter_cls is None:
                click.secho(f"  ? {company.name:<20} no adapter for {company.ats.value}", fg="yellow")
                problems += 1
                continue

            adapter = adapter_cls(http)
            try:
                identity = adapter.board_identity(company)
            except SourceError as exc:
                click.secho(f"  ✗ {company.name:<20} {exc}", fg="red")
                problems += 1
                continue

            if identity is None:
                # Lever, Ashby, and Workday publish no employer name, so no automated
                # check is possible. Fetch the board and show a real posting URL so a
                # human can confirm it once, then record it with `companies verify`.
                problems += _report_unnamed_board(adapter, company)
                continue

            if _names_match(company.name, identity):
                click.secho(f"  ✓ {company.name:<20} board reports '{identity}'", fg="green")
                verified[company.name] = identity
            else:
                click.secho(
                    f"  ✗ {company.name:<20} board reports '{identity}' — TOKEN POINTS ELSEWHERE",
                    fg="red",
                )
                problems += 1

    if record and verified:
        updated = [
            c.model_copy(update={"token_verified": True, "board_name": verified[c.name]})
            if c.name in verified
            else c
            for c in config.companies
        ]
        save_companies(config.config_dir, updated)
        click.echo(f"\nrecorded {len(verified)} verified token(s) in companies.yaml")
    elif verified and not record:
        click.echo(f"\n{len(verified)} token(s) matched — re-run with --record to persist")

    if problems:
        click.secho(f"\n{problems} source(s) need attention", fg="red")
        sys.exit(1)
    click.secho("\nall sources healthy", fg="green")


def _report_unnamed_board(adapter: Any, company: Company) -> int:
    """Show enough for a human to verify a board that won't name its owner.

    Returns 1 if this company still needs attention, 0 if it was verified earlier.
    """
    try:
        postings = adapter.fetch(company)
    except SourceError as exc:
        click.secho(f"  ✗ {company.name:<20} {exc}", fg="red")
        return 1

    if not postings:
        click.secho(
            f"  ? {company.name:<20} board resolved but is empty — can't confirm ownership",
            fg="yellow",
        )
        return 1

    if company.token_verified:
        click.secho(
            f"  ✓ {company.name:<20} {len(postings)} postings (verified by hand earlier)",
            fg="green",
        )
        return 0

    click.secho(
        f"  ? {company.name:<20} {adapter.name} publishes no employer name — "
        f"{len(postings)} postings found",
        fg="yellow",
    )
    click.echo(f"      check: {postings[0].url}")
    click.echo(f"      then:  jobhunt companies verify \"{company.name}\"")
    return 1


def _names_match(configured: str, reported: str) -> bool:
    """Loose match — boards render names with punctuation and suffixes we don't store."""

    def key(value: str) -> str:
        lowered = "".join(ch for ch in value.lower() if ch.isalnum() or ch.isspace())
        for noise in (" inc", " llc", " ltd", " corp", " corporation", " limited", " plc"):
            lowered = lowered.replace(noise, "")
        return " ".join(lowered.split())

    left, right = key(configured), key(reported)
    return left == right or left in right or right in left


# ---- db ------------------------------------------------------------------


@main.group("db")
def db_group() -> None:
    """Database inspection."""


@db_group.command("init")
@pass_ctx
def db_init(ctx: Context) -> None:
    """Create the database and apply migrations."""
    with open_db(ctx.config.db_path) as db:
        click.echo(f"{ctx.config.db_path} ready at schema v{db.schema_version}")


@db_group.command("stats")
@pass_ctx
def db_stats(ctx: Context) -> None:
    """Row counts by status."""
    with open_db(ctx.config.db_path) as db:
        for key, value in db.stats().items():
            click.echo(f"{key:<20} {value}")
        click.echo(f"{'schema_version':<20} {db.schema_version}")


@db_group.command("postings")
@click.option("--company", default=None)
@click.option("--limit", type=int, default=20, show_default=True)
@pass_ctx
def db_postings(ctx: Context, company: str | None, limit: int) -> None:
    """List stored postings, newest first."""
    with open_db(ctx.config.db_path) as db:
        rows = db.list_postings(company=company, limit=limit)
    if not rows:
        click.echo("no postings stored yet — run `jobhunt run`")
        return
    for row in rows:
        flag = "" if row["company_token_verified"] else "  [unverified source]"
        click.echo(f"{row['id'][:12]}  {row['company']:<16} {row['title']}{flag}")
        click.echo(f"              {row['location'] or 'location not stated'} · {row['url']}")


@main.group("digest")
def digest_group() -> None:
    """Read past digests."""


@digest_group.command("latest")
@pass_ctx
def digest_latest(ctx: Context) -> None:
    """Print the most recent digest."""
    path = latest_digest(ctx.config.digest_dir)
    if path is None:
        raise click.ClickException(
            f"no digests in {ctx.config.digest_dir} — run `jobhunt run` first"
        )
    click.echo(path.read_text(encoding="utf-8"))


@digest_group.command("list")
@pass_ctx
def digest_list(ctx: Context) -> None:
    """List stored digests, newest first."""
    paths = list_digests(ctx.config.digest_dir)
    if not paths:
        click.echo(f"no digests in {ctx.config.digest_dir}")
        return
    for path in paths:
        click.echo(f"{path.stem}  {path}")


@digest_group.command("show")
@click.argument("digest_date")
@pass_ctx
def digest_show(ctx: Context, digest_date: str) -> None:
    """Print the digest for a date (YYYY-MM-DD)."""
    path = ctx.config.digest_dir / f"{digest_date}.md"
    if not path.exists():
        raise click.ClickException(f"no digest for {digest_date}")
    click.echo(path.read_text(encoding="utf-8"))


@main.command("dismiss")
@click.argument("posting_id")
@pass_ctx
def dismiss(ctx: Context, posting_id: str) -> None:
    """Never surface a posting again."""
    with open_db(ctx.config.db_path) as db:
        row = _resolve_posting(db, posting_id)
        db.set_status(row["id"], PostingStatus.DISMISSED)
        click.echo(f"dismissed {row['title']} — {row['company']}")


def _resolve_posting(db: Database, posting_id: str) -> Any:
    row = db.get_posting(posting_id)
    if row is not None:
        return row
    matches = [r for r in db.list_postings() if r["id"].startswith(posting_id)]
    if not matches:
        raise click.ClickException(f"no posting with id {posting_id}")
    if len(matches) > 1:
        raise click.ClickException(f"id prefix {posting_id} is ambiguous ({len(matches)} matches)")
    return matches[0]


if __name__ == "__main__":  # pragma: no cover
    main()
