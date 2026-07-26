from __future__ import annotations

import pytest

from jobhunt.classify import (
    ClassificationPath,
    SeniorityLevel,
    classify_role,
    classify_seniority,
)
from jobhunt.config import Config


@pytest.mark.parametrize(
    ("title", "family"),
    [
        # A. Enterprise / Strategic Customer Success
        ("Strategic Customer Success Manager", "customer_success"),
        ("Enterprise Customer Success Manager", "customer_success"),
        ("Principal CSM", "customer_success"),
        ("Customer Success Director", "customer_success"),
        ("Director, Customer Success", "customer_success"),
        ("Technical Account Manager", "customer_success"),
        ("Customer Success Architect", "customer_success"),
        ("Value Realization Lead", "customer_success"),
        # B. Industry Solutions / Value Engineering
        ("Industry Solutions Leader, Energy", "industry_solutions"),
        ("Industry Principal - Mining", "industry_solutions"),
        ("Principal Value Engineer", "industry_solutions"),
        ("Value Engineer", "industry_solutions"),
        ("Value Consultant", "industry_solutions"),
        ("Business Value Services Manager", "industry_solutions"),
        ("Deployment Strategist", "industry_solutions"),
        ("Solutions Consultant", "industry_solutions"),
        ("Domain SME, Oil & Gas", "industry_solutions"),
        # C. Technical Program / Product Management
        ("Senior Technical Program Manager", "program_product"),
        ("Principal Program Manager, Industrial AI", "program_product"),
        ("Staff Product Manager, Emissions", "program_product"),
        ("Group Product Manager", "program_product"),
        ("Product Manager - Grid Analytics", "program_product"),
        # De-prioritized
        ("Senior Sales Engineer", "deprioritized_technical"),
        ("Solutions Architect", "deprioritized_technical"),
        ("Forward Deployed Engineer", "deprioritized_technical"),
    ],
)
def test_title_regex_classification(title: str, family: str, config: Config) -> None:
    verdict = classify_role(title, config.roles)
    assert verdict.family_key == family
    assert verdict.path is ClassificationPath.TITLE_REGEX


def test_priority_order_decides_overlapping_titles(config: Config) -> None:
    """Customer Success outranks Industry Solutions when a title could be either."""
    verdict = classify_role("Customer Success Solutions Lead", config.roles)
    assert verdict.family_key == "customer_success"


def test_deprioritized_family_carries_a_lower_weight(config: Config) -> None:
    solutions = classify_role("Industry Solutions Leader", config.roles)
    sales_eng = classify_role("Sales Engineer", config.roles)
    assert sales_eng.weight < solutions.weight
    assert sales_eng.weight == 0.5


@pytest.mark.parametrize(
    "title",
    [
        "Software Engineer II",
        "Data Scientist",
        "Staff Backend Engineer",
        "Controller",
        "Warehouse Operator",
    ],
)
def test_unrelated_titles_do_not_match(title: str, config: Config) -> None:
    verdict = classify_role(title, config.roles)
    assert not verdict.matched
    assert verdict.path is ClassificationPath.NO_MATCH


@pytest.mark.parametrize(
    "title",
    ["Customer Success Coordinator", "Customer Success Intern", "Solutions Analyst I"],
)
def test_support_and_junior_functions_are_disqualified(title: str, config: Config) -> None:
    verdict = classify_role(title, config.roles)
    assert not verdict.matched
    assert verdict.path is ClassificationPath.NO_MATCH


@pytest.mark.parametrize("title", ["Senior Consultant", "Principal Specialist", "Lead Advisor"])
def test_vague_titles_are_marked_for_the_llm_not_dropped(title: str, config: Config) -> None:
    """These could be exactly right or completely wrong; the description decides."""
    verdict = classify_role(title, config.roles)
    assert not verdict.matched
    assert verdict.path is ClassificationPath.AMBIGUOUS
    assert "Phase 4" in verdict.detail


# ---- seniority -----------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "level"),
    [
        # the spec's named case
        ("Senior Manager, Customer Success", SeniorityLevel.ACCEPTED),
        ("Senior Customer Success Manager", SeniorityLevel.ACCEPTED),
        ("Staff Technical Program Manager", SeniorityLevel.ACCEPTED),
        ("Principal Value Engineer", SeniorityLevel.ACCEPTED),
        ("Lead Solutions Consultant", SeniorityLevel.ACCEPTED),
        ("Director of Customer Success", SeniorityLevel.ACCEPTED),
        ("Customer Success Manager", SeniorityLevel.ACCEPTED),
        # under level
        ("Junior Value Engineer", SeniorityLevel.UNDER_LEVEL),
        ("Associate Solutions Consultant", SeniorityLevel.UNDER_LEVEL),
        ("Entry Level Program Coordinator", SeniorityLevel.UNDER_LEVEL),
        ("Customer Success Intern", SeniorityLevel.UNDER_LEVEL),
        # over level
        ("VP of Customer Success", SeniorityLevel.OVER_LEVEL),
        ("Vice President, Industry Solutions", SeniorityLevel.OVER_LEVEL),
        ("SVP Product", SeniorityLevel.OVER_LEVEL),
        ("Chief Customer Officer", SeniorityLevel.OVER_LEVEL),
        # unstated
        ("Value Engineer", SeniorityLevel.UNSTATED),
        ("Deployment Strategist", SeniorityLevel.UNSTATED),
    ],
)
def test_seniority_classification(title: str, level: SeniorityLevel, config: Config) -> None:
    assert classify_seniority(title, config.filters.seniority).level is level


@pytest.mark.parametrize(
    "title",
    ["Associate Director, Customer Success", "Associate Partner - Energy", "Associate Principal"],
)
def test_associate_compounds_are_senior_not_junior(title: str, config: Config) -> None:
    """'Associate Director' is a senior consulting grade, not an associate."""
    verdict = classify_seniority(title, config.filters.seniority)
    assert verdict.level is SeniorityLevel.ACCEPTED
    assert verdict.matched_term is not None


def test_substring_does_not_trigger_a_level(config: Config) -> None:
    """'Leadership' must not read as 'lead', 'Interns' must not read as 'intern'."""
    assert classify_seniority("Leadership Development Program", config.filters.seniority).level is (
        SeniorityLevel.UNSTATED
    )


def test_seniority_detail_names_the_matched_term(config: Config) -> None:
    verdict = classify_seniority("Principal Value Engineer", config.filters.seniority)
    assert verdict.matched_term == "principal"
    assert "principal" in verdict.detail
