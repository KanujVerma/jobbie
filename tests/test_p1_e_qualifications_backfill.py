"""Phase 1E: bachelor's-path eligibility and experience requirements."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.eligibility import classify_eligibility
from src.experience import assess_experience_requirements
from src.models import Job


NOW = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)


def make_job(i: int, *, title: str = "Software Engineer, New Grad",
             description: str = "", url: str | None = None) -> Job:
    return Job(
        id=f"Intel::workday::P1E-{i}", company="Intel", title=title,
        location="Austin, TX", department="Engineering", category="Software",
        url=url if url is not None else f"https://example.com/jobs/p1e-{i}",
        source_platform="workday", posted_at=NOW - timedelta(days=3),
        detected_at=NOW, raw_text=description.lower(), role_type="unknown",
        priority="normal", matched_keywords=(),
    )


@pytest.mark.parametrize(
    "description, expected_years, ambiguous",
    [
        (
            "Minimum Qualifications Bachelor's degree with 4+ years of industry experience OR "
            "Master's degree with 2+ years of industry experience. "
            "2+ years of experience using Python.",
            4, False,
        ),
        (
            "Minimum Qualifications Bachelor’s degree with 3+ years relevant industry experience "
            "- OR - Master’s degree with 2+ years relevant industry experience. "
            "2+ years of experience troubleshooting robotics.",
            3, False,
        ),
        ("Bachelors & 4+ years or Masters & 3+ years in an engineering field", 4, False),
        ("BS degree with 4+ yrs of professional experience OR MS degree with 3+ yrs of experience", 4, False),
        (
            "Minimum Qualifications: Bachelor's degree in CS required. "
            "4+ years of experience in software engineering. "
            "Preferred Qualifications: 7+ years industry experience.",
            4, False,
        ),
        ("0-2 years of software engineering experience", 0, False),
        ("Minimum 1 year of programming experience in Python or Go", 1, False),
        ("Bachelor's degree in Computer Science or closely related field", None, False),
        ("Bachelor's degree OR Master's degree with 2+ years of relevant industry experience", None, True),
        ("Master's degree with 2+ years of relevant industry experience", None, True),
        ("2+ years of experience with Kubernetes", None, True),
        ("2+ years of experience in Python", None, True),
        ("4+ years of professional experience and 2+ years of experience in Python", 4, False),
        ("2+ years of professional experience and 4+ years of experience with Kubernetes", 2, True),
        ("Bachelor's degree with 6+ months of industry experience OR Master's degree with 0 years experience", 0.5, False),
        ("Bachelor's degree with 2+ years experience OR Master's degree with 5+ years experience", 2, False),
        ("PhD required. 3+ years relevant industry experience", None, True),
        ("Preferred Qualifications: 8+ years of industry experience", None, False),
        ("Minimum Qualifications: 3+ years of relevant industry experience", 3, False),
        ("Minimum Qualifications: 4+ years of relevant industry experience", 4, False),
        ("Bachelor's degree with 5 years experience. Preferred Qualifications: 2 years Python experience", 5, False),
    ],
)
def test_required_experience_uses_correct_path(description, expected_years, ambiguous):
    assessment = assess_experience_requirements(description)
    assert assessment.minimum_years == expected_years
    assert assessment.ambiguous is ambiguous


@pytest.mark.parametrize(
    "title, requirement, expected",
    [
        (
            "EDA Tool Software Engineer",
            "Minimum Qualifications: Bachelor's in Computer Science with 4+ years of industry experience "
            "OR Master's with 3+ years OR PhD with 6+ months. "
            "2+ years of experience in Python.",
            "excluded",
        ),
        (
            "EDA Tool Software Engineer",
            "Minimum Qualifications Bachelors & 4+ years or Masters & 3+ years in EDA. "
            "2+ years of experience using Python.",
            "excluded",
        ),
        (
            "AMHS Intelligent Systems Engineer",
            "Minimum Qualifications: Bachelor’s degree with 3+ years relevant industry experience "
            "OR Master’s degree with 2+ years. "
            "2+ years hands-on experience troubleshooting industrial equipment.",
            "needs_review",
        ),
        (
            "Software Engineer, New Grad",
            "Bachelor's degree in Computer Science and 0-2 years of software development experience.",
            "eligible",
        ),
        (
            "Junior Backend Engineer",
            "Bachelor's degree with 2+ years overall engineering experience "
            "OR Master's with 0 years experience.",
            "eligible",
        ),
        (
            "Software Engineer, New Grad",
            "Bachelor's degree OR Master's degree with 2+ years relevant industry experience.",
            "needs_review",
        ),
        (
            "Software Engineer I",
            "Minimum qualifications: Bachelor's degree with 2+ years of industry experience; "
            "Preferred qualifications: 6 years of industry experience.",
            "eligible",
        ),
        (
            "Software Engineer",
            "Minimum 1 year programming experience in Python or Go.",
            "eligible",
        ),
        (
            "Software Engineer, New Grad",
            "Minimum qualifications: Bachelor's degree in Computer Science. "
            "4+ years of professional engineering experience; "
            "2+ years of experience with Kubernetes.",
            "excluded",
        ),
        (
            "Software Engineer, New Grad",
            "Minimum qualifications: 2+ years of professional experience "
            "and 4+ years of experience in specialized chip design.",
            "needs_review",
        ),
    ],
)
def test_job_eligibility_does_not_take_shortest_experience_clause(title, requirement, expected):
    job = make_job(0, title=title, description=f"{title}. Full-time. {requirement}")
    verdict = classify_eligibility(job)
    assert verdict.status == expected, f"{verdict.reasons}: {verdict.evidence_spans}"


@pytest.mark.parametrize(
    "description, years, ambiguous",
    [
        ("Minimum Qualifications: 4+ years of professional experience with a Bachelor's degree "
         "OR 2+ years of professional experience with a Master's degree.", 4, False),
        ("4+ years experience with bachelor's degree OR 2+ years with master's degree", 4, False),
        ("6 months experience with a bachelor's degree or master's degree with 0 years", 0.5, False),
        ("Bachelor's degree in CS or a related field with 4+ years experience OR Master's with 2+ years", 4, False),
        ("Master's with 2 years OR Bachelor's with 4 years experience", 4, False),
        ("Bachelor's degree OR 2+ years experience with a Master's degree", None, True),
    ],
)
def test_years_preceding_degree_not_stolen_from_next_degree_path(description, years, ambiguous):
    assessment = assess_experience_requirements(description)
    assert assessment.minimum_years == years
    assert assessment.ambiguous is ambiguous


def test_bachelors_pathway_with_prefix_four_years_blocks_false_newgrad_alert():
    title = "EDA Tool Software Engineer"
    description = (
        "Minimum Qualifications: 4+ years of relevant industry experience "
        "with a Bachelor's degree OR 2+ years of industry experience "
        "with a Master's degree. 1+ year of experience with EDA software."
    )
    verdict = classify_eligibility(make_job(45, title=title, description=description))
    assert verdict.status == "excluded"
    assert "EXPERIENCE_EXCEEDS_RANGE" in verdict.reasons


def test_unrelated_or_equivalent_does_not_cancel_masters_degree_requirement():
    requirement = (
        "Bachelor's degree in Computer Science or equivalent experience "
        "and 1 year of professional experience. Master's degree required."
    )
    assessment = assess_experience_requirements(requirement)
    assert not assessment.has_bachelors_alternative
    verdict = classify_eligibility(
        make_job(81, title="Software Engineer, New Grad", description=requirement)
    )
    assert verdict.status == "excluded"
    assert "MASTERS_REQUIRED" in verdict.reasons


def test_inline_preferred_tenure_does_not_become_required():
    requirement = (
        "Minimum qualifications: Bachelor's degree in CS and 0-2 years of "
        "professional experience required. 4 years of professional experience preferred."
    )
    assessment = assess_experience_requirements(requirement)
    assert assessment.minimum_years == 0
    assert not assessment.ambiguous
    verdict = classify_eligibility(
        make_job(82, title="Software Engineer, New Grad", description=requirement)
    )
    assert verdict.status == "eligible"


def test_four_year_degree_duration_is_not_four_years_of_work():
    requirement = "Bachelor's degree in Computer Science (4 years). No prior work experience required."
    assessment = assess_experience_requirements(requirement)
    assert assessment.minimum_years is None
    assert not assessment.ambiguous
    verdict = classify_eligibility(
        make_job(83, title="Software Engineer, New Grad", description=requirement)
    )
    assert verdict.status == "eligible"


def test_fractional_three_point_five_years_is_review_not_eligible():
    requirement = "Minimum qualifications: 3.5 years of professional experience required."
    assessment = assess_experience_requirements(requirement)
    assert assessment.minimum_years == 3.5
    verdict = classify_eligibility(
        make_job(84, title="Software Engineer, New Grad", description=requirement)
    )
    assert verdict.status == "needs_review"
    assert "EXPERIENCE_EXCEEDS_RANGE" in verdict.reasons


def test_two_point_five_year_required_minimum_is_review_not_eligible():
    requirement = "Minimum qualifications: 2.5 years of professional experience required."
    verdict = classify_eligibility(
        make_job(87, title="Software Engineer, New Grad", description=requirement)
    )
    assert verdict.status == "needs_review"
    assert "EXPERIENCE_EXCEEDS_RANGE" in verdict.reasons


def test_required_tenure_preserved_when_unrelated_python_is_preferred():
    raw = (
        "Minimum qualifications: Bachelor's degree and 5 years of "
        "professional experience required, Python preferred."
    )
    assessment = assess_experience_requirements(raw)
    assert assessment.minimum_years == 5
    verdict = classify_eligibility(
        make_job(88, title="Software Engineer, New Grad", description=raw)
    )
    assert verdict.status == "excluded"


def test_same_sentence_optional_years_dont_override_required_lower_bound():
    raw = (
        "Minimum qualifications: Bachelor's degree and 0-2 years of "
        "professional experience required, 4 years of experience preferred."
    )
    assessment = assess_experience_requirements(raw)
    assert assessment.minimum_years == 0
    verdict = classify_eligibility(
        make_job(89, title="Software Engineer, New Grad", description=raw)
    )
    assert verdict.status == "eligible"


def test_newline_separated_preference_does_not_erase_required_experience():
    raw = (
        "Minimum qualifications: Bachelor's degree with 5 years of experience required\n"
        "Python preferred\n4 years experience preferred."
    )
    assessment = assess_experience_requirements(raw)
    assert assessment.minimum_years == 5
    verdict = classify_eligibility(
        make_job(90, title="Software Engineer, New Grad", description=raw)
    )
    assert verdict.status == "excluded"


def test_required_minimum_without_explicit_required_word_survives_unrelated_preference():
    raw = "Minimum qualifications: Bachelor's degree with 5 years of experience, Python preferred."
    assessment = assess_experience_requirements(raw)
    assert assessment.minimum_years == 5
    assert classify_eligibility(
        make_job(91, title="Software Engineer, New Grad", description=raw)
    ).status == "excluded"


def test_required_qualifications_after_preferred_section_are_not_silently_lost():
    requirement = (
        "Minimum Qualifications: Bachelor's degree. "
        "Preferred Qualifications: Python and React experience. "
        "Required Qualifications: 5 years of professional experience."
    )
    assessment = assess_experience_requirements(requirement)
    assert assessment.minimum_years == 5
    verdict = classify_eligibility(
        make_job(92, title="Software Engineer, New Grad", description=requirement)
    )
    assert verdict.status == "excluded"


def test_required_sections_after_preferred_retain_small_qualifying_minimum():
    requirement = (
        "Minimum qualifications: Bachelor's degree in CS.\n"
        "Preferred qualifications: 6+ years of experience with Kubernetes.\n"
        "Required requirements: 0-2 years of professional experience."
    )
    assessment = assess_experience_requirements(requirement)
    assert assessment.minimum_years == 0
    verdict = classify_eligibility(
        make_job(93, title="Software Engineer, New Grad", description=requirement)
    )
    assert verdict.status == "eligible"


def test_multiple_disjoint_required_sections_are_conjunctive():
    requirement = (
        "Minimum Qualifications: Bachelor's degree with 2+ years professional experience. "
        "Preferred Qualifications: Python. "
        "Required Qualifications: 5+ years of relevant industry experience."
    )
    assessment = assess_experience_requirements(requirement)
    assert assessment.minimum_years == 5
    assert classify_eligibility(
        make_job(94, title="Software Engineer, New Grad", description=requirement)
    ).status == "excluded"


def test_only_preferred_section_does_not_create_required_experience():
    requirement = "Preferred Qualifications: 8+ years of professional experience."
    assessment = assess_experience_requirements(requirement)
    assert assessment.minimum_years is None
    assert not assessment.ambiguous


def test_mandatory_experience_before_first_preferred_header_is_retained():
    raw = (
        "Bachelor's degree in Computer Science and 5 years of professional "
        "experience required. Preferred Qualifications: Python."
    )
    assessment = assess_experience_requirements(raw)
    assert assessment.minimum_years == 5
    assert classify_eligibility(
        make_job(95, title="Software Engineer, New Grad", description=raw)
    ).status == "excluded"


def test_unheaded_mandatory_and_multiple_later_sections_are_all_retained():
    raw = (
        "Bachelor's degree and 4+ years of relevant professional experience required. "
        "Preferred Qualifications: 8 years of specialized Python experience. "
        "Required Qualifications: familiarity with code review practices."
    )
    assessment = assess_experience_requirements(raw)
    assert assessment.minimum_years == 4
    assert classify_eligibility(
        make_job(96, title="Software Engineer, New Grad", description=raw)
    ).status == "excluded"


def test_only_preferred_header_does_not_pick_up_company_history_preamble():
    raw = (
        "Our company has served customers for 20 years. "
        "Preferred Qualifications: 8+ years professional experience."
    )
    assessment = assess_experience_requirements(raw)
    assert assessment.minimum_years is None
    assert not assessment.ambiguous


@pytest.mark.parametrize("months, expected_years", [(48, 4.0), (60, 5.0)])
def test_months_over_40_converted_before_sanity_cap(months, expected_years):
    raw = f"Minimum Qualifications: {months} months of software engineering experience."
    assessment = assess_experience_requirements(raw)
    assert assessment.minimum_years == expected_years
    assert not assessment.ambiguous
    assert classify_eligibility(
        make_job(97, title="Software Engineer, New Grad", description=raw)
    ).status == "excluded"
