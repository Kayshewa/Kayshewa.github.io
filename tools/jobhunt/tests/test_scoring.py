from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from jobhunt.config import Config
from jobhunt.filters import apply_filters
from jobhunt.models import CompRange, CompSource, Posting
from jobhunt.scoring import (
    AMBIGUOUS_LLM_STAGE_THRESHOLD,
    CLEARANCE_PENALTY,
    Component,
    DEV_HEAVY_PENALTY,
    LLM_STAGE_THRESHOLD,
    ScoreBreakdown,
    TRAVEL_PENALTY,
    llm_stage_threshold,
    rule_score,
)

NOW = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)

STRONG_DESCRIPTION = (
    "As Principal Value Engineer you will partner with upstream oil & gas operators "
    "and refining customers to quantify the value of predictive maintenance and "
    "asset performance management deployments. You will work with reliability "
    "engineering teams and translate model output for plant operations."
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
        "description_text": STRONG_DESCRIPTION,
    }
    defaults.update(overrides)
    return Posting.model_validate(defaults)


def score(post: Posting, config: Config, relevance: float = 1.0) -> int:
    report = apply_filters(post, config, now=NOW)
    return rule_score(post, report, config, company_relevance=relevance).total


def breakdown(post: Posting, config: Config, relevance: float = 1.0) -> ScoreBreakdown:
    report = apply_filters(post, config, now=NOW)
    return rule_score(post, report, config, company_relevance=relevance)


def component(post: Posting, config: Config, name: str, relevance: float = 1.0) -> int:
    result = breakdown(post, config, relevance)
    return next(c.points for c in result.components if c.name == name)


# ---- the ideal role ------------------------------------------------------


def test_ideal_role_scores_near_the_top(config: Config) -> None:
    ideal = posting(comp=CompRange(low=220000, high=280000, source=CompSource.PUBLISHED))
    assert score(ideal, config) >= 90


def test_ideal_role_proceeds_to_the_llm_stage(config: Config) -> None:
    assert breakdown(posting(), config).proceeds_to_llm


# ---- role component ------------------------------------------------------


def test_role_points_scale_with_family_weight(config: Config) -> None:
    solutions = component(posting(title="Principal Value Engineer"), config, "role")
    program = component(posting(title="Senior Technical Program Manager"), config, "role")
    sales_eng = component(posting(title="Senior Sales Engineer"), config, "role")

    assert solutions == 30          # weight 1.0
    assert program == 27            # weight 0.9
    assert sales_eng == 15          # weight 0.5


def test_deprioritized_role_struggles_to_clear_the_threshold(config: Config) -> None:
    """Sales Engineering should only survive when everything else is excellent."""
    weak = posting(
        title="Senior Sales Engineer",
        location="Remote - PST only",
        description_text="Build demos for prospects.",
    )
    assert score(weak, config, relevance=0.5) < LLM_STAGE_THRESHOLD


# ---- domain component ----------------------------------------------------


def test_vertical_in_the_title_scores_full_marks(config: Config) -> None:
    titled = posting(title="Industry Solutions Leader, Mining & Metals")
    assert component(titled, config, "domain") == 25


def test_two_verticals_in_the_body_beat_one(config: Config) -> None:
    one = posting(
        title="Value Engineer",
        description_text="Support refinery customers with turnaround planning.",
    )
    two = posting(
        title="Value Engineer",
        description_text=(
            "Support refinery customers and substation operators across transmission "
            "and distribution networks."
        ),
    )
    assert component(two, config, "domain") > component(one, config, "domain")


def test_weak_terms_alone_score_low(config: Config) -> None:
    """'energy' and 'sustainability' describe half of enterprise software."""
    vague = posting(
        title="Customer Success Manager",
        description_text="Join our energy team driving sustainability outcomes for utilities.",
    )
    assert component(vague, config, "domain") <= 9


def test_no_vertical_keywords_scores_zero(config: Config) -> None:
    unrelated = posting(
        title="Customer Success Manager",
        description_text="Support our retail and e-commerce customers with onboarding.",
    )
    assert component(unrelated, config, "domain") == 0


def test_missing_description_falls_back_to_employer_relevance(config: Config) -> None:
    """An energy employer's role shouldn't score zero because its ATS omitted the body."""
    bare = posting(title="Customer Success Manager", description_text=None)
    high = component(bare, config, "domain", relevance=1.0)
    low = component(bare, config, "domain", relevance=0.2)
    assert high > low
    assert high == 12


def test_word_boundaries_prevent_false_domain_hits(config: Config) -> None:
    """'apm' must not fire inside 'apmex'; 'mining' must not fire in 'determining'."""
    tricky = posting(
        title="Customer Success Manager",
        description_text="Determining next steps with our apmex integration partners.",
    )
    assert component(tricky, config, "domain") == 0


# ---- comp component ------------------------------------------------------


@pytest.mark.parametrize(
    ("comp", "expected"),
    [
        (CompRange(low=220000, high=280000, source=CompSource.PUBLISHED), 20),
        (CompRange(low=150000, high=200000, source=CompSource.PUBLISHED), 8),
        (CompRange(low=220000, high=280000, source=CompSource.ESTIMATED), 12),
        (CompRange(low=150000, high=200000, source=CompSource.ESTIMATED), 6),
        (CompRange(), 6),
    ],
)
def test_comp_points(comp: CompRange, expected: int, config: Config) -> None:
    post = posting(comp=comp, description_text="No pay text here.")
    assert component(post, config, "comp") == expected


def test_published_comp_outscores_the_same_estimate(config: Config) -> None:
    published = posting(comp=CompRange(low=230000, high=280000, source=CompSource.PUBLISHED))
    estimated = posting(comp=CompRange(low=230000, high=280000, source=CompSource.ESTIMATED))
    assert component(published, config, "comp") > component(estimated, config, "comp")


# ---- location component --------------------------------------------------


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("Houston, TX", 15),
        ("Remote (US)", 12),
        ("Remote - PST only", 7),
        (None, 6),
    ],
)
def test_location_points(location: str | None, expected: int, config: Config) -> None:
    assert component(posting(location=location), config, "location") == expected


def test_houston_outranks_remote(config: Config) -> None:
    houston = score(posting(location="Houston, TX"), config)
    remote = score(posting(location="Remote (US)"), config)
    restricted = score(posting(location="Remote - PST only"), config)
    assert houston > remote > restricted


# ---- seniority component -------------------------------------------------


def test_seniority_points(config: Config) -> None:
    assert component(posting(title="Principal Value Engineer"), config, "seniority") == 10
    assert component(posting(title="Value Engineer"), config, "seniority") == 5


# ---- penalties -----------------------------------------------------------


def test_dev_heavy_description_is_penalized(config: Config) -> None:
    dev = posting(
        description_text=STRONG_DESCRIPTION + " You will ship production code and own the codebase."
    )
    result = breakdown(dev, config)
    assert result.penalty_total == DEV_HEAVY_PENALTY
    assert score(dev, config) == score(posting(), config) + DEV_HEAVY_PENALTY


def test_scattered_engineering_requirements_also_penalize(config: Config) -> None:
    """Three weak signals add up to a development role even with no single tell."""
    dev = posting(
        description_text=(
            STRONG_DESCRIPTION
            + " Requires proficiency in Python, strong coding skills, and unit testing."
        )
    )
    assert breakdown(dev, config).penalty_total == DEV_HEAVY_PENALTY


def test_one_weak_signal_does_not_penalize(config: Config) -> None:
    """Python fluency is on the resume — mentioning it is not a red flag."""
    fine = posting(description_text=STRONG_DESCRIPTION + " Proficiency in Python is a plus.")
    assert breakdown(fine, config).penalty_total == 0


def test_heavy_travel_is_penalized(config: Config) -> None:
    travel = posting(description_text=STRONG_DESCRIPTION + " Travel up to 75% is expected.")
    assert breakdown(travel, config).penalty_total == TRAVEL_PENALTY


def test_moderate_travel_is_not_penalized(config: Config) -> None:
    fine = posting(description_text=STRONG_DESCRIPTION + " Travel up to 25% is expected.")
    assert breakdown(fine, config).penalty_total == 0


def test_clearance_requirement_is_penalized(config: Config) -> None:
    cleared = posting(description_text=STRONG_DESCRIPTION + " An active security clearance is required.")
    assert breakdown(cleared, config).penalty_total == CLEARANCE_PENALTY


def test_penalties_stack(config: Config) -> None:
    awful = posting(
        description_text=(
            STRONG_DESCRIPTION
            + " Ship production code, travel up to 80%, and hold a TS/SCI clearance."
        )
    )
    assert breakdown(awful, config).penalty_total == (
        DEV_HEAVY_PENALTY + TRAVEL_PENALTY + CLEARANCE_PENALTY
    )


# ---- totals --------------------------------------------------------------


def test_score_is_clamped_to_the_0_100_range(config: Config) -> None:
    awful = posting(
        title="Solutions Architect",
        location="Remote - PST only",
        description_text="Ship production code. Travel up to 100%. TS/SCI clearance required.",
    )
    result = breakdown(awful, config, relevance=0.1)
    assert 0 <= result.total <= 100


def test_explain_shows_every_component(config: Config) -> None:
    text = breakdown(posting(), config).explain()
    for name in ("role", "domain", "comp", "location", "seniority", "TOTAL"):
        assert name in text


def test_threshold_gates_the_llm_stage(config: Config) -> None:
    weak = posting(
        title="Solutions Architect",
        location="Remote - PST only",
        description_text="Build demos and proofs of concept for prospects.",
    )
    assert not breakdown(weak, config, relevance=0.3).proceeds_to_llm


# ---- the Stage 2 gate ------------------------------------------------------


def test_a_clear_match_uses_the_normal_gate() -> None:
    assert llm_stage_threshold([]) == LLM_STAGE_THRESHOLD
    assert llm_stage_threshold(["undated", "unverified_source"]) == LLM_STAGE_THRESHOLD


def test_an_unclassifiable_title_gets_a_lower_gate() -> None:
    """The rules gave it 0/30 on role, so 60 would be an impossible bar."""
    assert llm_stage_threshold(["needs_classification"]) == AMBIGUOUS_LLM_STAGE_THRESHOLD
    assert AMBIGUOUS_LLM_STAGE_THRESHOLD < LLM_STAGE_THRESHOLD


def test_the_gate_reads_the_breakdown_flags() -> None:
    scored = ScoreBreakdown(
        components=[Component("domain", 45, 100, "")],
        flags=["needs_classification"],
    )
    assert scored.total == 45
    assert scored.proceeds_to_llm is True

    classified = ScoreBreakdown(components=[Component("domain", 45, 100, "")])
    assert classified.total == 45
    assert classified.proceeds_to_llm is False
