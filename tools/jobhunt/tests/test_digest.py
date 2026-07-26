"""Digest rendering and surfacing rules (spec §8, §9)."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from jobhunt.config import Config
from jobhunt.digest import (
    SURFACE_THRESHOLD,
    ClosedPosting,
    Digest,
    build,
    latest_digest,
    list_digests,
    render_html,
    render_markdown,
    write,
)
from jobhunt.filters import apply_filters
from jobhunt.llm import LLMAssessment, Usage
from jobhunt.models import CompRange, CompSource, Posting, SourceHealth
from jobhunt.pipeline import ScoredPosting
from jobhunt.scoring import rule_score

NOW = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)
RUN_DATE = date(2026, 7, 25)

STRONG = (
    "Partner with upstream oil & gas operators and refining customers on predictive "
    "maintenance and asset performance management for reliability engineering teams."
)


def posting(**overrides: object) -> Posting:
    defaults: dict[str, object] = {
        "id": "a" * 64,
        "company": "Example Corp",
        "title": "Principal Value Engineer, Energy",
        "normalized_title": "principal value engineer energy",
        "location": "Houston, TX",
        "url": "https://boards.greenhouse.io/examplecorp/jobs/1",
        "source": "greenhouse",
        "external_id": "1",
        "posted_at": NOW - timedelta(days=5),
        "first_seen": NOW,
        "last_seen": NOW,
        "description_text": STRONG,
        "comp": CompRange(low=220000, high=280000, source=CompSource.PUBLISHED),
    }
    defaults.update(overrides)
    return Posting.model_validate(defaults)


def scored(
    config: Config, post: Posting | None = None, *, assessment: LLMAssessment | None = None
) -> ScoredPosting:
    post = post or posting()
    report = apply_filters(post, config, now=NOW)
    breakdown = rule_score(post, report, config, company_relevance=1.0)
    company = config.companies[0]
    return ScoredPosting(
        posting=post, report=report, breakdown=breakdown, company=company, assessment=assessment
    )


def assessment(fit: int = 90) -> LLMAssessment:
    return LLMAssessment(
        fit_score=fit,
        why_it_fits=[
            "Eight years in oil & gas maps directly onto this team's upstream customers.",
            "The PEMS emissions work is the same measurement problem this product sells.",
        ],
        watch_outs=["The posting does not say how much of the role is pre-sales."],
        dev_heaviness="low",
        comp_assessment="Posting publishes $220,000-$280,000.",
    )


# ---- surfacing rules -----------------------------------------------------


def test_only_new_postings_are_surfaced(config: Config) -> None:
    """A posting appears in a digest once, when first surfaced (spec §8)."""
    item = scored(config, assessment=assessment())
    fresh = build(
        [item], run_date=RUN_DATE, new_ids={item.posting.id}, health=[], postings_checked=1
    )
    repeat = build([item], run_date=RUN_DATE, new_ids=set(), health=[], postings_checked=1)

    assert len(fresh.top_matches) == 1
    assert repeat.top_matches == []


def test_include_seen_overrides_the_once_rule(config: Config) -> None:
    item = scored(config, assessment=assessment())
    digest = build(
        [item],
        run_date=RUN_DATE,
        new_ids=set(),
        health=[],
        postings_checked=1,
        include_seen=True,
    )
    assert len(digest.top_matches) == 1


def test_threshold_splits_top_matches_from_the_watch_list(config: Config) -> None:
    strong = scored(config, assessment=assessment(95))
    weak = scored(
        config,
        posting(id="b" * 64, external_id="2", title="Solutions Architect"),
        assessment=assessment(55),
    )
    digest = build(
        [strong, weak],
        run_date=RUN_DATE,
        new_ids={strong.posting.id, weak.posting.id},
        health=[],
        postings_checked=2,
    )

    assert [i.posting.id for i in digest.top_matches] == [strong.posting.id]
    assert [i.posting.id for i in digest.watch_list] == [weak.posting.id]
    assert digest.watch_list[0].score >= 60


def test_top_matches_are_ranked(config: Config) -> None:
    low = scored(config, posting(id="b" * 64, external_id="2"), assessment=assessment(75))
    high = scored(config, assessment=assessment(98))
    digest = build(
        [low, high],
        run_date=RUN_DATE,
        new_ids={low.posting.id, high.posting.id},
        health=[],
        postings_checked=2,
    )
    scores = [item.score for item in digest.top_matches]
    assert scores == sorted(scores, reverse=True)


def test_coverage_separates_hits_from_no_new_fits(config: Config) -> None:
    item = scored(config, assessment=assessment())
    health = [
        SourceHealth(source="greenhouse", company="Example Corp", ok=True, postings=1),
        SourceHealth(source="greenhouse", company="Quiet Co", ok=True, postings=0),
    ]
    digest = build(
        [item], run_date=RUN_DATE, new_ids={item.posting.id}, health=health, postings_checked=1
    )
    assert "Example Corp" in digest.checked
    assert digest.no_new_fits == ["Quiet Co"]


# ---- score blending in the digest ----------------------------------------


def test_blended_score_is_used_when_assessed(config: Config) -> None:
    item = scored(config, assessment=assessment(60))
    assert item.rule_score > 60
    assert item.score < item.rule_score      # the LLM pulled it down
    assert item.score == round(0.4 * item.rule_score + 0.6 * 60)


def test_rule_score_stands_when_unassessed(config: Config) -> None:
    item = scored(config)
    assert item.score == item.rule_score
    assert item.why_it_fits == []


# ---- markdown ------------------------------------------------------------


def test_markdown_structure(config: Config) -> None:
    item = scored(config, assessment=assessment())
    digest = build(
        [item],
        run_date=RUN_DATE,
        new_ids={item.posting.id},
        health=[SourceHealth(source="greenhouse", company="Example Corp", ok=True, postings=1)],
        postings_checked=4,
    )
    text = render_markdown(digest)

    assert text.startswith("# Job Digest — 2026-07-25")
    assert f"**1 new roles ≥{SURFACE_THRESHOLD}**" in text
    assert "4 postings checked" in text
    assert "## Top matches" in text
    assert "### 1. Principal Value Engineer, Energy — Example Corp" in text
    assert "Houston, TX" in text
    assert "*Why it fits:*" in text
    assert "*Watch-outs:*" in text
    assert "[Apply →](https://boards.greenhouse.io/examplecorp/jobs/1)" in text
    assert "## Watch list (60–69)" in text
    assert "## Coverage" in text


def test_markdown_marks_estimated_comp(config: Config) -> None:
    estimated = posting(comp=CompRange(low=200000, high=250000, source=CompSource.ESTIMATED))
    item = scored(config, estimated, assessment=assessment())
    digest = build(
        [item], run_date=RUN_DATE, new_ids={item.posting.id}, health=[], postings_checked=1
    )
    text = render_markdown(digest)
    assert "[est.]" in text


def test_markdown_never_marks_published_comp_as_estimated(config: Config) -> None:
    item = scored(config, assessment=assessment())
    text = render_markdown(
        build([item], run_date=RUN_DATE, new_ids={item.posting.id}, health=[], postings_checked=1)
    )
    assert "$220K–$280K" in text
    assert "[est.]" not in text


def test_markdown_surfaces_unverified_sources(config: Config) -> None:
    unverified_posting = posting(flags=["unverified_source"])
    item = scored(config, unverified_posting, assessment=assessment())
    digest = build(
        [item],
        run_date=RUN_DATE,
        new_ids={item.posting.id},
        health=[],
        postings_checked=1,
        unverified=["Example Corp"],
    )
    text = render_markdown(digest)
    assert "Unverified ATS tokens" in text
    assert "source not verified" in text


def test_markdown_flags_timezone_restriction(config: Config) -> None:
    remote = posting(location="Remote - PST only")
    item = scored(config, remote, assessment=assessment())
    text = render_markdown(
        build([item], run_date=RUN_DATE, new_ids={item.posting.id}, health=[], postings_checked=1)
    )
    assert "timezone" in text.lower()


def test_markdown_reports_closures(config: Config) -> None:
    digest = build(
        [],
        run_date=RUN_DATE,
        new_ids=set(),
        health=[],
        postings_checked=0,
        closed=[ClosedPosting(title="Gone Role", company="Example Corp", url="https://x/1")],
    )
    text = render_markdown(digest)
    assert "## Closed since last run" in text
    assert "Gone Role — Example Corp (no longer resolving)" in text


def test_markdown_reports_source_failures(config: Config) -> None:
    health = [
        SourceHealth(
            source="greenhouse", company="Broken Co", ok=False, degraded=True, error="404"
        )
    ]
    text = render_markdown(
        build([], run_date=RUN_DATE, new_ids=set(), health=health, postings_checked=0)
    )
    assert "## Source health" in text
    assert "Broken Co (degraded): 404" in text


def test_markdown_says_so_when_nothing_qualifies(config: Config) -> None:
    text = render_markdown(
        build([], run_date=RUN_DATE, new_ids=set(), health=[], postings_checked=12)
    )
    assert "Nothing cleared the threshold" in text
    assert "12 postings checked" in text


def test_markdown_notes_a_failed_llm_call(config: Config) -> None:
    degraded = posting(flags=["llm_failed"])
    item = scored(config, degraded)
    text = render_markdown(
        build(
            [item],
            run_date=RUN_DATE,
            new_ids={item.posting.id},
            health=[],
            postings_checked=1,
        )
    )
    assert "LLM assessment failed" in text


def test_markdown_reports_run_cost(config: Config) -> None:
    usage = Usage()
    usage.add(400_000, 40_000)
    digest = build(
        [], run_date=RUN_DATE, new_ids=set(), health=[], postings_checked=0, llm_usage=usage
    )
    text = render_markdown(digest)
    assert "## Run cost" in text
    assert "1 LLM calls" in text


def test_markdown_warns_above_the_cost_threshold(config: Config) -> None:
    usage = Usage()
    usage.add(3_000_000, 0)  # $9
    digest = build(
        [], run_date=RUN_DATE, new_ids=set(), health=[], postings_checked=0, llm_usage=usage
    )
    assert "exceeded the $3 cost warning" in render_markdown(digest)


def test_markdown_ends_with_a_single_newline(config: Config) -> None:
    text = render_markdown(build([], run_date=RUN_DATE, new_ids=set(), health=[], postings_checked=0))
    assert text.endswith("\n")
    assert not text.endswith("\n\n")


# ---- html ----------------------------------------------------------------


def test_html_is_self_contained(config: Config) -> None:
    """A strict CSP or an offline phone must still render this correctly."""
    item = scored(config, assessment=assessment())
    doc = render_html(
        build([item], run_date=RUN_DATE, new_ids={item.posting.id}, health=[], postings_checked=1)
    )

    assert doc.startswith("<!doctype html>")
    assert "<style>" in doc
    assert 'href="https://boards.greenhouse.io/examplecorp/jobs/1"' in doc
    # no external assets of any kind
    assert "<script" not in doc
    assert "<link" not in doc
    assert not re.search(r'src=["\']https?://', doc)


def test_html_is_responsive_and_theme_aware(config: Config) -> None:
    doc = render_html(build([], run_date=RUN_DATE, new_ids=set(), health=[], postings_checked=0))
    assert "width=device-width" in doc
    assert "prefers-color-scheme: dark" in doc


def test_html_escapes_posting_content(config: Config) -> None:
    """A posting title is third-party text; it must not become markup."""
    nasty = posting(title='Value Engineer <script>alert("x")</script>')
    item = scored(config, nasty, assessment=assessment())
    doc = render_html(
        build([item], run_date=RUN_DATE, new_ids={item.posting.id}, health=[], postings_checked=1)
    )
    assert "<script>alert" not in doc
    assert "&lt;script&gt;" in doc


def test_html_marks_estimated_comp(config: Config) -> None:
    estimated = posting(comp=CompRange(low=200000, high=250000, source=CompSource.ESTIMATED))
    item = scored(config, estimated, assessment=assessment())
    doc = render_html(
        build([item], run_date=RUN_DATE, new_ids={item.posting.id}, health=[], postings_checked=1)
    )
    assert "[est.]" in doc


# ---- persistence ---------------------------------------------------------


def test_write_creates_markdown(tmp_path: Path, config: Config) -> None:
    item = scored(config, assessment=assessment())
    digest = build(
        [item], run_date=RUN_DATE, new_ids={item.posting.id}, health=[], postings_checked=1
    )
    path = write(digest, tmp_path / "digests")

    assert path.name == "2026-07-25.md"
    assert path.read_text(encoding="utf-8").startswith("# Job Digest")


def test_write_html_also_writes_markdown(tmp_path: Path, config: Config) -> None:
    """Markdown is the source of truth — HTML never replaces it."""
    digest = build([], run_date=RUN_DATE, new_ids=set(), health=[], postings_checked=0)
    path = write(digest, tmp_path / "digests", fmt="html")

    assert path.name == "2026-07-25.html"
    assert (tmp_path / "digests" / "2026-07-25.md").exists()


def test_listing_is_newest_first(tmp_path: Path) -> None:
    digest_dir = tmp_path / "digests"
    digest_dir.mkdir()
    for day in ("2026-07-20", "2026-07-25", "2026-07-22"):
        (digest_dir / f"{day}.md").write_text("x", encoding="utf-8")

    assert [p.stem for p in list_digests(digest_dir)] == [
        "2026-07-25",
        "2026-07-22",
        "2026-07-20",
    ]
    assert latest_digest(digest_dir) is not None
    assert latest_digest(digest_dir).stem == "2026-07-25"  # type: ignore[union-attr]


def test_no_digests_yet(tmp_path: Path) -> None:
    assert list_digests(tmp_path / "nope") == []
    assert latest_digest(tmp_path / "nope") is None


def test_rerun_same_day_overwrites_rather_than_duplicating(
    tmp_path: Path, config: Config
) -> None:
    """Two runs in one morning produce one digest file, not two (spec §11 phase 6)."""
    digest_dir = tmp_path / "digests"
    write(Digest(run_date=RUN_DATE), digest_dir)
    write(Digest(run_date=RUN_DATE), digest_dir)
    assert len(list_digests(digest_dir)) == 1
