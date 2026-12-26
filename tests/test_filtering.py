"""Tests for the 6 filter functions and full pipeline."""
from __future__ import annotations
from datetime import datetime, timezone

import pytest

from src.models import Job
from src.filtering import (
    _check_single_location,
    filter_location,
    filter_exclude,
    filter_early_career,
    filter_tech_role,
    filter_per_company_override,
    label_job,
    apply_filter_pipeline,
)

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

_NOW = datetime(2026, 5, 6, 12, 0, 0, tzinfo=timezone.utc)


def test_posting_at_exact_24_hour_boundary_is_stale(monkeypatch):
    from dataclasses import replace
    from datetime import timedelta
    import src.filtering as filtering
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None): return _NOW
    monkeypatch.setattr(filtering, 'datetime', Clock)
    job=replace(make_job(), posted_at=_NOW-timedelta(hours=24))
    assert not filtering.filter_freshness(job, {'freshness_hours':24}).passes


def test_configured_freshness_window_is_24_hours():
    import yaml
    from pathlib import Path
    assert yaml.safe_load(Path('companies.yaml').read_text())['filters']['freshness_hours']==24


def make_job(
    title: str = "Intern",
    location: str = "San Francisco, CA",
    raw_text: str | None = None,
    role_type: str = "unknown",
    company: str = "Acme",
    department: str | None = None,
    category: str | None = None,
) -> Job:
    if raw_text is None:
        parts = [title, location]
        if department:
            parts.append(department)
        if category:
            parts.append(category)
        raw_text = " ".join(parts).lower()
    return Job(
        id="test-id",
        company=company,
        title=title,
        location=location,
        department=department,
        category=category,
        url="https://example.com/job/1",
        source_platform="workday",
        posted_at=None,
        detected_at=_NOW,
        raw_text=raw_text,
        role_type=role_type,
        priority="normal",
        matched_keywords=(),
    )


# Minimal filters dict (mirrors companies.yaml)
_FILTERS = {
    "early_career_keywords": [
        "intern", "internship", "co-op", "university", "student",
        "new grad", "new graduate", "early career", "entry level",
        "entry-level", "graduate", "campus", "recent graduate",
    ],
    "technical_role_keywords": [
        "software engineer", "software engineering", "swe", "developer",
        "backend", "frontend", "full stack",
        "machine learning", "ml", "artificial intelligence", "ai",
        "data science", "data scientist",
        "applied scientist", "research scientist",
        "cloud engineer", "platform engineer", "infrastructure engineer",
        "security engineer", "systems engineer", "hardware engineer",
    ],
    "title_tech_keywords": [
        "software", "data", "data engineer", "data engineering",
        "analytics", "business intelligence", "bi", "bi engineer",
        "program manager", "program management",
        "product manager", "product management",
        "technical program manager", "technical program management",
        "technical product manager", "tpm", "tpm intern", "pm intern",
        "solutions architect", "hardware", "hardware engineering",
        "cloud", "platform", "infrastructure", "systems", "security",
    ],
    "exclude_keywords": [
        "warehouse", "fulfillment", "retail", "sales associate", "account executive",
        "customer support", "call center", "legal", "finance", "accounting",
        "human resources", "hr", "facilities", "maintenance", "security guard",
        "manufacturing operator", "economics", "economist",
        "sales", "sales development", "business development",
        "support specialist", "recruiter", "recruiting", "talent acquisition",
        "phd", "ph.d", "master's", "masters",
    ],
    "exclude_unless_intern": [
        "marketing", "technician", "hardware", "manufacturing", "operations",
        "business analyst", "solutions consultant", "customer success", "support engineer",
    ],
    "preferred_locations": [
        "California", "CA", "Texas", "TX", "Chicago", "Illinois", "IL",
        "New York", "NY", "Remote",
    ],
}


# ---------------------------------------------------------------------------
# filter_location tests
# ---------------------------------------------------------------------------

class TestFilterLocation:
    def test_us_city_passes(self):
        job = make_job(location="San Francisco, CA")
        result = filter_location(job, _FILTERS)
        assert result.passes

    def test_state_code_passes(self):
        job = make_job(location="Folsom, CA")
        result = filter_location(job, _FILTERS)
        assert result.passes

    def test_london_uk_fails(self):
        job = make_job(location="London, UK", raw_text="software engineer london uk")
        result = filter_location(job, _FILTERS)
        assert not result.passes
        assert "non-US" in result.reason

    def test_bangalore_india_fails(self):
        job = make_job(location="Bangalore, India", raw_text="software engineer bangalore india")
        result = filter_location(job, _FILTERS)
        assert not result.passes

    def test_empty_location_passes_as_ambiguous(self):
        job = make_job(location="", raw_text="software engineer intern")
        result = filter_location(job, _FILTERS)
        assert result.passes
        assert "ambiguous" in result.reason

    def test_remote_passes(self):
        job = make_job(location="Remote", raw_text="software engineer remote")
        result = filter_location(job, _FILTERS)
        assert result.passes

    def test_united_states_in_raw_passes(self):
        job = make_job(location="", raw_text="software engineering intern united states")
        result = filter_location(job, _FILTERS)
        assert result.passes

    def test_new_york_city_passes(self):
        job = make_job(location="New York, NY")
        result = filter_location(job, _FILTERS)
        assert result.passes

    def test_canada_fails(self):
        job = make_job(location="Toronto, Canada", raw_text="software engineer toronto canada")
        result = filter_location(job, _FILTERS)
        assert not result.passes

    def test_state_code_only_passes(self):
        """State code in location with no city in US_TECH_CITIES must still pass."""
        job = make_job(location="Peoria, IL", raw_text="software engineering intern")
        result = filter_location(job, _FILTERS)
        assert result.passes
        assert "state code" in result.reason

    def test_state_code_tx_passes(self):
        """TX-only location (no known city) must match via state code."""
        job = make_job(location="Round Rock, TX", raw_text="software engineer intern")
        result = filter_location(job, _FILTERS)
        assert result.passes
        assert "state code" in result.reason

    def test_india_iso_code_IN_fails(self):
        """SmartRecruiters country code 'IN' (India) must not match Indiana state code."""
        job = make_job(location="Bengaluru, Karnataka, IN", raw_text="software engineer bengaluru karnataka in")
        result = filter_location(job, _FILTERS)
        assert not result.passes

    def test_india_iso_code_IN_fails_via_country_code(self):
        """Obscure Indian city + 'IN' country code must still be filtered via ISO check."""
        job = make_job(location="Noida, Uttar Pradesh, IN", raw_text="software engineer noida in")
        result = filter_location(job, _FILTERS)
        assert not result.passes
        assert "country code" in result.reason

    def test_us_iso_code_passes_via_country_code(self):
        """SmartRecruiters 'city, region, US' must pass via country code, not ambiguous."""
        job = make_job(location="Milpitas, California, US", raw_text="software engineer milpitas california us")
        result = filter_location(job, _FILTERS)
        assert result.passes
        assert "country code" in result.reason

    def test_workday_california_san_francisco_passes(self):
        job = make_job(location="California---San-Francisco", raw_text="software engineer")
        result = filter_location(job, _FILTERS)
        assert result.passes
        assert "state name" in result.reason or "city match" in result.reason

    def test_workday_us_texas_austin_passes(self):
        job = make_job(location="US-Texas-Austin", raw_text="software engineer")
        result = filter_location(job, _FILTERS)
        assert result.passes
        assert "state name" in result.reason or "city match" in result.reason

    def test_workday_usa_redmond_wa_passes(self):
        job = make_job(location="USA---Redmond-WA", raw_text="software engineer")
        result = filter_location(job, _FILTERS)
        assert result.passes

    def test_workday_canada_remote_ab_fails(self):
        job = make_job(location="Canada---Remote-AB", raw_text="software engineer")
        result = filter_location(job, _FILTERS)
        assert not result.passes
        assert "non-US" in result.reason or "province" in result.reason

    def test_crowdstrike_remote_can_fails(self):
        job = make_job(location="(Remote, CAN)", raw_text="software development engineer in test")
        result = filter_location(job, _FILTERS)
        assert not result.passes
        assert "non-US" in result.reason

    def test_amat_eindhoven_nld_fails(self):
        job = make_job(location="EindhovenNLD", raw_text="data scientist")
        result = filter_location(job, _FILTERS)
        assert not result.passes
        assert "non-US" in result.reason

    def test_data_scientist_emea_fails(self):
        job = make_job(location="EMEA", raw_text="data scientist emea")
        result = filter_location(job, _FILTERS)
        assert not result.passes
        assert "non-US" in result.reason

    def test_bare_remote_does_not_confirm_us(self):
        job = make_job(location="Remote", raw_text="software engineer remote")
        result = filter_location(job, _FILTERS)
        # Should be ambiguous, NOT 'US confirmed: remote'
        assert result.reason == "location ambiguous"

    def test_explicit_us_remote_passes(self):
        job = make_job(location="US Remote", raw_text="software engineer us remote")
        result = filter_location(job, _FILTERS)
        assert result.passes
        assert "US Remote confirmed" in result.reason

    def test_dublin_california_united_states_passes(self):
        job = make_job(location="Dublin, California, United States", raw_text="software engineer")
        result = filter_location(job, _FILTERS)
        assert result.passes
        assert "US confirmed" in result.reason

    def test_paris_texas_usa_passes(self):
        job = make_job(location="Paris, Texas, USA", raw_text="software engineer")
        result = filter_location(job, _FILTERS)
        assert result.passes
        assert "USA" in result.reason or "US confirmed" in result.reason


# ---------------------------------------------------------------------------
# filter_exclude tests
# ---------------------------------------------------------------------------

class TestFilterExclude:
    def test_warehouse_associate_fails(self):
        job = make_job(
            title="Warehouse Associate",
            raw_text="warehouse associate night shift",
        )
        result = filter_exclude(job, _FILTERS)
        assert not result.passes
        assert "warehouse" in result.reason

    def test_normal_job_passes(self):
        job = make_job(title="Software Engineering Intern")
        result = filter_exclude(job, _FILTERS)
        assert result.passes

    def test_marketing_intern_with_software_passes(self):
        """marketing is in exclude_unless_intern — passes when early-career + tech present."""
        job = make_job(
            title="Marketing Software Engineering Intern",
            raw_text="marketing software engineering intern intern",
        )
        result = filter_exclude(job, _FILTERS)
        assert result.passes

    def test_marketing_manager_fails(self):
        """marketing is in exclude_unless_intern — fails without intern + tech signal."""
        job = make_job(
            title="Marketing Manager",
            raw_text="marketing manager senior",
        )
        result = filter_exclude(job, _FILTERS)
        assert not result.passes
        assert "marketing" in result.reason

    def test_hr_fails(self):
        job = make_job(title="HR Coordinator", raw_text="human resources hr coordinator")
        result = filter_exclude(job, _FILTERS)
        assert not result.passes

    def test_customer_support_fails(self):
        job = make_job(raw_text="customer support representative")
        result = filter_exclude(job, _FILTERS)
        assert not result.passes

    def test_phd_intern_excluded(self):
        """PhD-targeted internships must be hard-excluded."""
        job = make_job(
            title="Computer Vision ML Intern - Master's/PhD",
            raw_text="computer vision ml intern master's/phd santa clara ca",
        )
        result = filter_exclude(job, _FILTERS)
        assert not result.passes
        assert "hard exclude" in result.reason

    def test_masters_intern_excluded(self):
        """Masters-only internships must be hard-excluded."""
        job = make_job(
            title="Software Engineering Intern (Masters)",
            raw_text="software engineering intern masters degree required",
        )
        result = filter_exclude(job, _FILTERS)
        assert not result.passes

    def test_undergrad_intern_not_excluded(self):
        """Regular undergrad intern roles must not be affected by grad-degree excludes."""
        job = make_job(
            title="Software Engineering Intern",
            raw_text="software engineering intern summer 2026 bs degree",
        )
        assert filter_exclude(job, _FILTERS).passes


# ---------------------------------------------------------------------------
# filter_early_career tests
# ---------------------------------------------------------------------------

class TestFilterEarlyCareer:
    def test_intern_keyword_passes(self):
        job = make_job(raw_text="software engineering intern summer 2026")
        result = filter_early_career(job, _FILTERS)
        assert result.passes

    def test_internship_keyword_passes(self):
        job = make_job(raw_text="software engineering internship")
        result = filter_early_career(job, _FILTERS)
        assert result.passes

    def test_new_grad_keyword_passes(self):
        job = make_job(raw_text="new grad software engineer 2026")
        result = filter_early_career(job, _FILTERS)
        assert result.passes

    def test_senior_engineer_fails(self):
        job = make_job(
            title="Senior Software Engineer",
            raw_text="senior software engineer 5+ years experience",
        )
        result = filter_early_career(job, _FILTERS)
        assert not result.passes

    def test_adapter_hint_internship_passes_without_keyword(self):
        """role_type='internship' from adapter should pass even without keyword."""
        job = make_job(
            title="Software Engineer",
            raw_text="software engineer platform",
            role_type="internship",
        )
        result = filter_early_career(job, _FILTERS)
        assert result.passes
        assert "adapter hint" in result.reason

    def test_entry_level_passes(self):
        job = make_job(raw_text="entry level software engineer")
        result = filter_early_career(job, _FILTERS)
        assert result.passes


# ---------------------------------------------------------------------------
# filter_tech_role tests
# ---------------------------------------------------------------------------

class TestFilterTechRole:
    def test_data_science_intern_passes(self):
        job = make_job(raw_text="data science intern summer 2026")
        result = filter_tech_role(job, _FILTERS)
        assert result.passes

    def test_hr_intern_fails(self):
        job = make_job(raw_text="hr intern human resources")
        result = filter_tech_role(job, _FILTERS)
        assert not result.passes

    def test_software_engineer_passes(self):
        job = make_job(raw_text="software engineer backend python")
        result = filter_tech_role(job, _FILTERS)
        assert result.passes

    def test_machine_learning_intern_passes(self):
        job = make_job(raw_text="machine learning intern applied science")
        result = filter_tech_role(job, _FILTERS)
        assert result.passes

    def test_facilities_coordinator_fails(self):
        job = make_job(raw_text="facilities coordinator operations")
        result = filter_tech_role(job, _FILTERS)
        assert not result.passes


# ---------------------------------------------------------------------------
# filter_per_company_override tests
# ---------------------------------------------------------------------------

class TestFilterPerCompanyOverride:
    def test_require_early_career_no_signal_fails(self):
        job = make_job(
            title="Software Engineer",
            raw_text="software engineer platform full stack",
            role_type="unknown",
        )
        source_config = {"require_early_career": True}
        result = filter_per_company_override(job, _FILTERS, source_config)
        assert not result.passes
        assert "early-career required" in result.reason

    def test_require_early_career_with_keyword_passes(self):
        job = make_job(
            title="Software Engineering Intern",
            raw_text="software engineering intern summer",
        )
        source_config = {"require_early_career": True}
        result = filter_per_company_override(job, _FILTERS, source_config)
        assert result.passes

    def test_require_early_career_with_adapter_hint_passes(self):
        job = make_job(
            title="Software Engineer",
            raw_text="software engineer",
            role_type="internship",
        )
        source_config = {"require_early_career": True}
        result = filter_per_company_override(job, _FILTERS, source_config)
        assert result.passes

    def test_no_override_always_passes(self):
        job = make_job(raw_text="senior software engineer")
        result = filter_per_company_override(job, _FILTERS, source_config={})
        assert result.passes


# ---------------------------------------------------------------------------
# label_job tests
# ---------------------------------------------------------------------------

class TestLabelJob:
    def test_intern_in_raw_text_sets_internship(self):
        job = make_job(raw_text="software engineering intern summer 2026")
        labelled = label_job(job, _FILTERS, location_ambiguous=False)
        assert labelled.role_type == "internship"

    def test_new_grad_sets_new_grad(self):
        job = make_job(raw_text="new grad software engineer 2026 campus")
        labelled = label_job(job, _FILTERS, location_ambiguous=False)
        assert labelled.role_type == "new-grad"

    def test_entry_level_sets_entry_level(self):
        job = make_job(raw_text="entry level software engineer associate ")
        labelled = label_job(job, _FILTERS, location_ambiguous=False)
        assert labelled.role_type == "entry-level"

    def test_preferred_location_sets_preferred_priority(self):
        job = make_job(location="San Francisco, CA", raw_text="software engineer intern")
        labelled = label_job(job, _FILTERS, location_ambiguous=False)
        assert labelled.priority == "preferred"

    def test_non_preferred_location_sets_normal_priority(self):
        job = make_job(location="Bozeman, MT", raw_text="software engineer intern")
        labelled = label_job(job, _FILTERS, location_ambiguous=False)
        assert labelled.priority == "normal"

    def test_location_ambiguous_sets_normal_priority(self):
        job = make_job(location="California", raw_text="software engineer intern")
        labelled = label_job(job, _FILTERS, location_ambiguous=True)
        assert labelled.priority == "normal"

    def test_matched_keywords_populated(self):
        job = make_job(raw_text="software engineer intern")
        labelled = label_job(job, _FILTERS, location_ambiguous=False)
        assert "intern" in labelled.matched_keywords
        assert "software engineer" in labelled.matched_keywords

    def test_adapter_role_type_preserved(self):
        job = make_job(raw_text="software engineer", role_type="internship")
        labelled = label_job(job, _FILTERS, location_ambiguous=False)
        assert labelled.role_type == "internship"

    def test_unknown_role_type_for_unclassified(self):
        job = make_job(raw_text="software engineer senior staff")
        labelled = label_job(job, _FILTERS, location_ambiguous=False)
        assert labelled.role_type == "unknown"


# ---------------------------------------------------------------------------
# apply_filter_pipeline tests
# ---------------------------------------------------------------------------

class TestApplyFilterPipeline:
    def test_good_intern_job_passes_all_steps(self):
        job = make_job(
            title="Software Engineering Intern",
            location="San Francisco, CA",
            raw_text="software engineering intern summer 2026 san francisco ca",
        )
        result_job, reasons = apply_filter_pipeline(job, _FILTERS, source_config={})
        assert result_job is not None
        # 7 reasons: freshness, location, exclude, early_career, tech_role, per_company, label
        assert len(reasons) == 7

    def test_warehouse_job_fails_at_exclude(self):
        job = make_job(
            title="Warehouse Supervisor",
            location="Folsom, CA",
            raw_text="warehouse supervisor night shift folsom ca",
        )
        result_job, reasons = apply_filter_pipeline(job, _FILTERS, source_config={})
        assert result_job is None
        assert any("exclude" in r for r in reasons)

    def test_non_us_job_fails_at_location(self):
        job = make_job(
            title="Software Engineering Intern",
            location="London, UK",
            raw_text="software engineering intern london uk",
        )
        result_job, reasons = apply_filter_pipeline(job, _FILTERS, source_config={})
        assert result_job is None
        assert any("non-US" in r for r in reasons)

    def test_senior_role_fails_at_early_career(self):
        job = make_job(
            title="Senior Software Engineer",
            location="Seattle, WA",
            raw_text="senior software engineer 5 years experience seattle wa",
        )
        result_job, reasons = apply_filter_pipeline(job, _FILTERS, source_config={})
        assert result_job is None
        assert any("early_career" in r for r in reasons)

    def test_hr_intern_fails_at_exclude(self):
        """'hr' is in exclude_keywords, so HR Intern is dropped at the exclude step."""
        job = make_job(
            title="HR Intern",
            location="Austin, TX",
            raw_text="hr intern human resources austin tx",
        )
        result_job, reasons = apply_filter_pipeline(job, _FILTERS, source_config={})
        assert result_job is None
        assert any("exclude" in r for r in reasons)

    def test_non_tech_intern_fails_at_tech_role(self):
        """An intern role with no tech keywords fails at tech_role step."""
        job = make_job(
            title="Culinary Intern",
            location="Austin, TX",
            raw_text="culinary intern food preparation austin tx",
        )
        result_job, reasons = apply_filter_pipeline(job, _FILTERS, source_config={})
        assert result_job is None
        assert any("tech_role" in r for r in reasons)

    def test_labelled_job_has_correct_role_type(self):
        job = make_job(
            title="Data Science Intern",
            location="Remote",
            raw_text="data science intern remote",
        )
        result_job, _ = apply_filter_pipeline(job, _FILTERS, source_config={})
        assert result_job is not None
        assert result_job.role_type == "internship"

    def test_per_company_override_drops_non_early_career(self):
        """Per-company require_early_career=True drops non-early-career roles and keeps interns."""
        non_intern = make_job(
            title="Software Engineer",
            location="Seattle, WA",
            raw_text="software engineer seattle wa",
        )
        dropped = filter_per_company_override(non_intern, _FILTERS, {"require_early_career": True})
        assert not dropped.passes

        intern = make_job(
            title="Software Engineering Intern",
            location="Seattle, WA",
            raw_text="software engineering intern seattle wa",
        )
        kept = filter_per_company_override(intern, _FILTERS, {"require_early_career": True})
        assert kept.passes


# ---------------------------------------------------------------------------
# Word-boundary tests — Task 1 (v3)
# ---------------------------------------------------------------------------

class TestWordBoundaryFiltering:
    """Short keywords must not match inside longer words."""

    @pytest.mark.parametrize("raw_text,kw", [
        ("developer with html and xml skills", "ml"),   # ml inside html/xml
        ("company-wide product initiative", "pm"),       # pm inside company
        ("I swear this works", "swe"),                   # swe inside swear
        ("template-driven architecture", "tpm"),         # tpm inside template
    ])
    def test_no_tech_false_positives(self, raw_text, kw):
        job = make_job(raw_text=raw_text)
        result = filter_tech_role(job, {"technical_role_keywords": [kw]})
        assert not result.passes, f"'{kw}' should not match inside '{raw_text}'"

    @pytest.mark.parametrize("raw_text,kw", [
        ("international business program", "intern"),    # intern inside international
    ])
    def test_no_early_career_false_positives(self, raw_text, kw):
        job = make_job(raw_text=raw_text)
        result = filter_early_career(job, {"early_career_keywords": [kw]})
        assert not result.passes, f"'{kw}' should not match inside '{raw_text}'"

    @pytest.mark.parametrize("raw_text,kw,fn", [
        ("ML engineer intern 2026", "ml", "tech"),
        ("PM intern product role", "pm", "tech"),
        ("SWE intern summer 2026", "swe", "tech"),
        ("software engineer intern", "software engineer", "tech"),
        ("software intern 2026", "intern", "early"),
        ("internship program", "internship", "early"),
    ])
    def test_true_positives_still_match(self, raw_text, kw, fn):
        job = make_job(raw_text=raw_text)
        if fn == "tech":
            result = filter_tech_role(job, {"technical_role_keywords": [kw]})
        else:
            result = filter_early_career(job, {"early_career_keywords": [kw]})
        assert result.passes, f"'{kw}' should match in '{raw_text}'"


# ---------------------------------------------------------------------------
# Word-boundary tests for filter_exclude — Task 1
# ---------------------------------------------------------------------------

class TestFilterExcludeWordBoundary:
    """_word_in_text must prevent mid-word matches on short exclude keywords."""

    _F = {
        "exclude_keywords": ["hr", "legal", "retail", "sales", "finance"],
        "exclude_unless_intern": ["operations", "marketing"],
        "early_career_keywords": ["intern", "internship", "new grad"],
        "technical_role_keywords": ["software engineer"],
        "title_tech_keywords": [],
    }

    def test_hr_does_not_match_chrome(self):
        job = make_job(title="Chrome Extensions Developer Intern",
                       raw_text="chrome extensions developer intern")
        assert filter_exclude(job, self._F).passes

    def test_hr_does_not_match_threshold(self):
        job = make_job(raw_text="threshold analytics engineer intern")
        assert filter_exclude(job, self._F).passes

    def test_hr_matches_hr_coordinator(self):
        job = make_job(title="HR Coordinator", raw_text="hr coordinator human resources")
        result = filter_exclude(job, self._F)
        assert not result.passes
        assert "hr" in result.reason

    def test_legal_does_not_match_paralegal(self):
        job = make_job(title="Paralegal Assistant Intern",
                       raw_text="paralegal assistant intern")
        assert filter_exclude(job, self._F).passes

    def test_legal_matches_legal_counsel(self):
        job = make_job(title="Legal Counsel", raw_text="legal counsel attorney")
        result = filter_exclude(job, self._F)
        assert not result.passes
        assert "legal" in result.reason

    def test_retail_does_not_match_retailer(self):
        """'retail' must not match 'retailer' — 'er' suffix breaks the word boundary."""
        job = make_job(title="Retailer Software Engineering Intern",
                       raw_text="retailer software engineer intern")
        assert filter_exclude(job, self._F).passes

    def test_sales_matches_sales_manager(self):
        job = make_job(title="Sales Manager", raw_text="sales manager revenue growth")
        result = filter_exclude(job, self._F)
        assert not result.passes
        assert "sales" in result.reason

    def test_hard_exclude_reason_format(self):
        """Reason string must start with 'hard exclude:'."""
        job = make_job(title="HR Analyst", raw_text="hr analyst")
        result = filter_exclude(job, self._F)
        assert result.reason.startswith("hard exclude:")

    def test_conditional_exclude_reason_format(self):
        """Reason string must start with 'conditional exclude'."""
        job = make_job(title="Marketing Manager", raw_text="marketing manager senior")
        result = filter_exclude(job, self._F)
        assert result.reason.startswith("conditional exclude")

    def test_sales_does_not_match_salesforce(self):
        """'sales' hard exclude must not match 'salesforce' — word boundary regression."""
        job = make_job(
            title="Salesforce Software Engineering Intern",
            raw_text="salesforce software engineering intern summer 2026",
        )
        assert filter_exclude(job, self._F).passes


    def test_conditional_exclude_passes_via_title_tech_keyword(self):
        """title_tech_keywords in title satisfies has_tech for exclude_unless_intern."""
        # 'operations' triggers exclude_unless_intern; 'data' in title satisfies title-tier tech
        job = make_job(
            title="Data Operations Intern",
            raw_text="data operations intern summer 2026",
        )
        # has_early: "intern" ✓; has_tech: "data" in title (title_tech_keywords) ✓
        assert filter_exclude(job, _FILTERS).passes

    def test_conditional_exclude_fails_when_title_tech_only_in_raw(self):
        """title_tech_keywords in raw_text body only does NOT satisfy has_tech for exclude_unless_intern."""
        # 'operations' triggers exclude_unless_intern; 'data' only in raw description, not title
        job = make_job(
            title="Operations Coordinator Intern",
            raw_text="operations coordinator intern working with data pipelines",
        )
        # has_early: "intern" ✓; has_tech: "data" NOT in title, "data" in raw but raw isn't title_corpus
        # strong_kws: no strong keyword in raw → has_tech = False → conditional exclude
        result = filter_exclude(job, _FILTERS)
        assert not result.passes


# ---------------------------------------------------------------------------
# Two-tier tech keyword tests — Task 2
# ---------------------------------------------------------------------------

class TestFilterTechRoleTwoTier:
    """Tier 1 (strong) matches raw_text; Tier 2 (title) matches title/category/dept only."""

    _F = _FILTERS

    # --- Tier 1: strong keywords pass from raw_text ---

    def test_software_engineer_in_raw_passes(self):
        job = make_job(title="Intern", raw_text="software engineer intern summer")
        assert filter_tech_role(job, self._F).passes

    def test_machine_learning_in_raw_passes(self):
        job = make_job(title="Research Intern", raw_text="machine learning intern ai")
        result = filter_tech_role(job, self._F)
        assert result.passes
        assert "raw_text" in result.reason

    def test_data_scientist_in_raw_passes(self):
        job = make_job(title="Intern", raw_text="data scientist new grad position")
        result = filter_tech_role(job, self._F)
        assert result.passes
        assert "raw_text" in result.reason

    # --- Tier 2: ambiguous keywords require title/category/dept match ---

    def test_program_manager_in_raw_only_fails(self):
        """'program manager' in description only must not pass."""
        job = make_job(
            title="Operations Coordinator",
            raw_text="operations coordinator supporting program manager teams",
        )
        result = filter_tech_role(job, self._F)
        assert not result.passes

    def test_program_manager_in_title_passes(self):
        job = make_job(
            title="Program Manager Intern",
            raw_text="program manager intern new grad",
        )
        result = filter_tech_role(job, self._F)
        assert result.passes
        assert "title/category/dept" in result.reason

    def test_data_in_raw_only_fails(self):
        """Standalone 'data' in raw_text only must not pass."""
        job = make_job(
            title="Operations Coordinator",
            raw_text="operations coordinator handles data entry",
        )
        assert not filter_tech_role(job, self._F).passes

    def test_data_in_category_passes(self):
        job = make_job(title="Intern", category="Data Engineering")
        result = filter_tech_role(job, self._F)
        assert result.passes
        assert "title/category/dept" in result.reason

    def test_software_in_raw_only_fails(self):
        """Standalone 'software' in raw_text must not pass (moved to title tier)."""
        job = make_job(
            title="Sales Coordinator",
            raw_text="sales coordinator using proprietary software tools",
        )
        assert not filter_tech_role(job, self._F).passes

    def test_software_in_title_passes(self):
        job = make_job(
            title="Software Intern",
            raw_text="intern summer 2026 product team",
        )
        result = filter_tech_role(job, self._F)
        assert result.passes
        assert "title/category/dept" in result.reason

    def test_tpm_in_title_passes(self):
        job = make_job(
            title="Technical Program Manager Intern",
            raw_text="technical program manager intern new grad",
        )
        result = filter_tech_role(job, self._F)
        assert result.passes
        assert "title/category/dept" in result.reason

    def test_no_signal_fails(self):
        job = make_job(title="Operations Coordinator",
                       raw_text="operations coordinator intern")
        assert not filter_tech_role(job, self._F).passes


# ---------------------------------------------------------------------------
# End-to-end pipeline precision tests
# ---------------------------------------------------------------------------

class TestFilterPrecisionPipeline:
    """Full apply_filter_pipeline tests for the key pass/fail cases."""

    _F = _FILTERS  # updated in Task 2 to include title_tech_keywords

    def _run(self, title, raw_text=None, role_type="unknown",
             department=None, category=None, location="San Francisco, CA"):
        job = make_job(
            title=title,
            location=location,
            raw_text=raw_text,
            role_type=role_type,
            department=department,
            category=category,
        )
        filtered, reasons = apply_filter_pipeline(job, self._F, {})
        return filtered, reasons

    def test_software_engineer_intern_passes(self):
        job, _ = self._run(
            title="Software Engineering Intern",
            raw_text="software engineering intern summer 2026",
        )
        assert job is not None

    def test_technical_program_manager_intern_passes(self):
        job, _ = self._run(
            title="Technical Program Manager Intern",
            raw_text="technical program manager intern new grad product",
        )
        assert job is not None

    def test_product_manager_intern_passes(self):
        job, _ = self._run(
            title="Product Manager Intern",
            raw_text="product manager intern summer new grad",
        )
        assert job is not None

    def test_data_scientist_new_grad_passes(self):
        job, _ = self._run(
            title="Data Scientist, New Grad",
            raw_text="data scientist new grad machine learning",
        )
        assert job is not None

    def test_sales_program_manager_rejected(self):
        """'sales' is a hard exclude — must reject regardless of other signals."""
        job, reasons = self._run(
            title="Sales Program Manager",
            raw_text="sales program manager enterprise accounts",
        )
        assert job is None
        assert any("hard exclude" in r for r in reasons)

    def test_customer_success_program_manager_rejected(self):
        """'customer success' is conditional — fails without intern+tech signal."""
        job, reasons = self._run(
            title="Customer Success Program Manager",
            raw_text="customer success program manager senior",
        )
        assert job is None
        assert any("conditional exclude" in r for r in reasons)

    def test_customer_success_engineer_intern_passes(self):
        """'customer success' with intern+tech (software engineer title) passes conditional."""
        job, _ = self._run(
            title="Customer Success Software Engineer Intern",
            raw_text="customer success software engineer intern",
        )
        assert job is not None

    def test_support_engineer_intern_with_tech_passes(self):
        """'support engineer' with intern+tech signal passes conditional."""
        job, _ = self._run(
            title="Support Engineer Intern",
            raw_text="support engineer intern software backend",
        )
        assert job is not None

    def test_recruiter_rejected(self):
        job, reasons = self._run(
            title="University Recruiter Intern",
            raw_text="university recruiter intern talent acquisition",
        )
        assert job is None
        assert any("hard exclude" in r for r in reasons)

    def test_program_manager_in_description_only_rejected(self):
        """'program manager' only in description (not title/cat/dept) must not pass tech."""
        job, reasons = self._run(
            title="Operations Coordinator Intern",
            raw_text="operations coordinator intern supporting program manager teams",
        )
        # 'operations' is conditional exclude; tech signal only from raw description → rejected
        assert job is None

    def test_data_in_category_new_grad_passes(self):
        """'data' in category qualifies as title-tier tech signal."""
        job, _ = self._run(
            title="New Grad Analyst",
            raw_text="new grad analyst new graduate",
            category="Data Engineering",
        )
        assert job is not None


# ---------------------------------------------------------------------------
# New location-filter regression tests (May 2026 bugs)
# ---------------------------------------------------------------------------

class TestLocationFilterNewBugs:
    """Regression tests for country/city gaps discovered May 2026."""

    def test_costa_rica_san_jose_fails(self):
        """'San Jose' in Costa Rica must not pass as US city match."""
        job = make_job(
            location="Costa Rica, San Jose",
            raw_text="software engineer intern costa rica san jose",
        )
        result = filter_location(job, _FILTERS)
        assert not result.passes
        assert "non-US" in result.reason

    def test_austria_villach_fails(self):
        job = make_job(
            location="Austria, Villach",
            raw_text="software engineer intern austria villach",
        )
        result = filter_location(job, _FILTERS)
        assert not result.passes
        assert "non-US" in result.reason

    def test_three_letter_code_twn_fails(self):
        """Workday 3-letter country code TWN (Taiwan) must be filtered."""
        job = make_job(
            location="Hsinchu,TWN",
            raw_text="software engineer intern hsinchu twn",
        )
        result = filter_location(job, _FILTERS)
        assert not result.passes

    def test_three_letter_code_twn_via_country_code(self):
        """City not in NON_US_SIGNALS + TWN code must be filtered via 3-letter ISO check."""
        job = make_job(
            location="Taoyuan Science Park,TWN",
            raw_text="software engineer intern taoyuan science park twn",
        )
        result = filter_location(job, _FILTERS)
        assert not result.passes
        assert "TWN" in result.reason

    def test_three_letter_code_usa_passes(self):
        """3-letter code USA must explicitly pass."""
        job = make_job(
            location="New York, USA",
            raw_text="software engineer intern new york usa",
        )
        result = filter_location(job, _FILTERS)
        assert result.passes

    def test_three_letter_code_can_fails(self):
        """3-letter code CAN (Canada) must be filtered."""
        job = make_job(
            location="Toronto, CAN",
            raw_text="software engineer intern toronto can",
        )
        result = filter_location(job, _FILTERS)
        assert not result.passes

    def test_petaling_jaya_malaysia_fails(self):
        """SmartRecruiters location 'Petaling Jaya, Selangor, my' must be filtered."""
        job = make_job(
            location="Petaling Jaya, Selangor, my",
            raw_text="software engineer intern petaling jaya selangor my",
        )
        result = filter_location(job, _FILTERS)
        assert not result.passes

    def test_thailand_th_fails(self):
        """SmartRecruiters location with 'th' country code must be filtered."""
        job = make_job(
            location="BangPa-in, Phra Nakhon Si Ayutthaya, th",
            raw_text="intern bangpa-in phra nakhon si ayutthaya th",
        )
        result = filter_location(job, _FILTERS)
        assert not result.passes

    def test_lowercase_us_state_code_ca_passes(self):
        """Case-insensitive state code 'ca' must confirm US location."""
        from src.filtering import _check_single_location
        job = make_job(
            location="Cupertino, ca",
            raw_text="software engineer entry-level cupertino ca",
        )
        result = filter_location(job, _FILTERS)
        assert result.passes
        is_us, reason = _check_single_location("Cupertino, ca")
        assert is_us is True
        assert "US state code: CA" in reason

    def test_lowercase_us_state_code_ny_passes(self):
        """Case-insensitive state code 'ny' must confirm US location."""
        job = make_job(
            location="Rochester, ny",
            raw_text="software engineer entry-level rochester ny",
        )
        result = filter_location(job, _FILTERS)
        assert result.passes
        is_us, reason = _check_single_location("Rochester, ny")
        assert is_us is True
        assert "US state code: NY" in reason

    def test_tbilisi_georgia_fails_non_us(self):
        """Tbilisi, Georgia must be rejected as non-US."""
        job = make_job(
            location="Tbilisi, Georgia",
            raw_text="software engineer tbilisi georgia",
        )
        result = filter_location(job, _FILTERS)
        assert not result.passes
        is_us, _ = _check_single_location("Tbilisi, Georgia")
        assert is_us is False

    @pytest.mark.parametrize("location,expected_us,expected_reason", [
        ("Tbilisi, Didube, GE", False, "non-US country code: GE"),
        ("Georgia", None, "ambiguous"),
        ("Atlanta, Georgia", True, "US state name: georgia"),
    ])
    def test_georgia_and_ge_classification(self, location, expected_us, expected_reason):
        is_us, reason = _check_single_location(location)
        assert is_us is expected_us
        assert expected_reason in reason

    @pytest.mark.parametrize("location,expected_reason", [
        ("Paris, TX", "US state code: TX"),
        ("London, OH", "US state code: OH"),
        ("Dublin, CA", "US state code: CA"),
    ])
    def test_us_cities_sharing_foreign_names_pass(self, location, expected_reason):
        job = make_job(location=location, raw_text="software engineer entry-level")
        assert filter_location(job, _FILTERS).passes
        is_us, reason = _check_single_location(location)
        assert is_us is True
        assert expected_reason in reason


# ---------------------------------------------------------------------------
# Preferred-location word-boundary regression tests
# ---------------------------------------------------------------------------

class TestPreferredLocationWordBoundary:
    """'ca' in preferred_locations must not match 'costa rica'."""

    def test_ca_does_not_match_costa_rica(self):
        """Preferred 'CA' must NOT match the substring in 'Costa Rica, San Jose'."""
        job = make_job(
            location="Costa Rica, San Jose",
            raw_text="software engineer intern costa rica san jose",
        )
        labelled = label_job(job, _FILTERS, location_ambiguous=False)
        assert labelled.priority == "normal"

    def test_ca_matches_san_francisco_ca(self):
        job = make_job(location="San Francisco, CA", raw_text="software engineer intern")
        labelled = label_job(job, _FILTERS, location_ambiguous=False)
        assert labelled.priority == "preferred"

    def test_ca_matches_california_full_word(self):
        job = make_job(location="Palo Alto, California", raw_text="software engineer intern")
        labelled = label_job(job, _FILTERS, location_ambiguous=False)
        assert labelled.priority == "preferred"

    def test_il_does_not_match_illinois_substring(self):
        """Preferred 'IL' must NOT match inside 'Illinois' (word boundary)."""
        job = make_job(location="Chicago, Illinois", raw_text="software engineer intern")
        labelled = label_job(job, {"preferred_locations": ["IL"]}, location_ambiguous=False)
        assert labelled.priority == "normal"

    def test_tx_does_not_match_text(self):
        """Preferred 'TX' must NOT match inside words containing 'tx'."""
        job = make_job(location="Context, ZZ", raw_text="software engineer intern context zz")
        labelled = label_job(job, _FILTERS, location_ambiguous=False)
        assert labelled.priority == "normal"


# ---------------------------------------------------------------------------
# Ambiguous two-letter codes: US state vs foreign country (found 2026-08-20)
# ---------------------------------------------------------------------------

class TestAmbiguousStateCountryCodes:
    """Seven 2-letter codes are BOTH a US state and a foreign country:
    CA California/Canada, CO Colorado/Colombia, DE Delaware/Germany,
    IL Illinois/Israel, IN Indiana/India, ID Idaho/Indonesia, AR Arkansas/Argentina.

    filter_location checked country codes BEFORE state codes, so any location
    string with 3+ comma-separated parts ending in one of them was read as
    foreign. Multi-location postings are exactly that shape, which meant
    California jobs — the largest US tech market — were rejected as Canadian.

    The cause is not the codes, it is that a ";"-joined multi-location string was
    comma-split as though it were one address. The fix splits on ";" first so each
    real address is judged alone — "Mountain View, CA" stays a 2-part US city,
    while "Noida, Uttar Pradesh, IN" stays a 3-part foreign one.

    Exempting the ambiguous codes from the country table instead was tried and is
    WRONG: it passes genuine Noida and Bogota postings as Indiana and Colorado.
    test_genuine_india_still_rejected_by_name below is what catches that.
    """

    def test_multi_location_ending_in_california_is_us(self):
        """The live case: a real Microsoft internship posted 21h before this was
        written, rejected as Canadian."""
        job = make_job(title="AI Software Engineer Intern",
                       location="Redmond, WA; Mountain View, CA")
        assert filter_location(job, _FILTERS).passes

    def test_multi_location_ending_in_colorado_is_us(self):
        job = make_job(title="Software Engineer Intern",
                       location="Austin, TX; Denver, CO")
        assert filter_location(job, _FILTERS).passes

    def test_genuine_canada_still_rejected_by_name(self):
        """The country name, not the code, is what must carry the rejection."""
        job = make_job(title="Software Engineer Intern",
                       location="Toronto, Ontario, CA")
        result = filter_location(job, _FILTERS)
        assert not result.passes

    def test_genuine_india_still_rejected_by_name(self):
        job = make_job(title="Software Engineer Intern",
                       location="Bangalore, Karnataka, IN")
        assert not filter_location(job, _FILTERS).passes

    def test_unambiguous_foreign_code_still_rejected(self):
        """Only the seven ambiguous codes are dropped from the check; a code
        that is not also a US state must still reject."""
        job = make_job(title="Software Engineer Intern",
                       location="Paris, Ile-de-France, FR")
        assert not filter_location(job, _FILTERS).passes


class TestLocationAndPipelineRegressions:
    @pytest.mark.parametrize("location", [
        "Busan, South Korea",
        "Jerusalem, Israel",
        "Lausanne, Switzerland",
    ])
    def test_foreign_cities_containing_usa_substring_rejected(self, location):
        from src.filtering import _check_single_location
        is_us, _ = _check_single_location(location)
        assert is_us is False
        assert not filter_location(make_job(location=location, raw_text=location.lower()), _FILTERS).passes

    @pytest.mark.parametrize("word", ["usage", "usable", "thousand", "thousands", "causal"])
    def test_remote_with_usa_substring_word_stays_ambiguous(self, word):
        job = make_job(location="Remote", raw_text=f"software engineer remote analyze {word} metrics")
        result = filter_location(job, _FILTERS)
        assert result.passes
        assert result.reason == "location ambiguous"

    @pytest.mark.parametrize("location,raw_text,expected_signal", [
        ("Remote (U.S.A.)", "software engineer", "u.s.a."),
        ("Remote", "software engineer u.s.a. only", "u.s.a."),
        ("Remote (U.S.A)", "software engineer", "u.s.a"),
    ])
    def test_dotted_usa_signal_confirms_us(self, location, raw_text, expected_signal):
        result = filter_location(make_job(location=location, raw_text=raw_text), _FILTERS)
        assert result.passes
        assert result.reason == f"US confirmed: {expected_signal}"

    @pytest.mark.parametrize("location,raw_text", [
        ("Opt-in", "software engineer"),
        ("Remote - me", "software engineer"),
        ("Remote", "software engineer working on BUILT-IN analytics"),
    ])
    def test_hyphenated_or_lowercase_dash_ambiguous_codes_stay_ambiguous(self, location, raw_text):
        result = filter_location(make_job(location=location, raw_text=raw_text), _FILTERS)
        assert result.passes
        assert result.reason == "location ambiguous"

    @pytest.mark.parametrize("location,raw_text,expected_code", [
        ("Indianapolis, in", "software engineer", "IN"),
        ("Remote", "Role in Portland - OR", "OR"),
    ])
    def test_comma_and_spaced_dash_state_codes_still_confirm_us(self, location, raw_text, expected_code):
        result = filter_location(make_job(location=location, raw_text=raw_text), _FILTERS)
        assert result.passes
        assert result.reason == f"US state code: {expected_code}"

    def test_remote_with_english_in_or_and_london_uk_rejected(self):
        job = make_job(location="Remote", raw_text="software engineer based in london uk, python, or go")
        result = filter_location(job, _FILTERS)
        assert not result.passes
        assert "non-US" in result.reason

    @pytest.mark.parametrize("location", [
        "London, UK; Portland OR",
        "London, UK; FremontCA",
    ])
    def test_multi_location_preserves_case_and_camelcase_split(self, location):
        job = make_job(location=location, raw_text="software engineer")
        assert filter_location(job, _FILTERS).passes

    def test_new_grad_pipeline_overrides_incidental_internship_role_type(self):
        job = make_job(
            title="Software Engineer",
            location="San Jose, CA",
            raw_text="Software Engineer. Full-time. Prior internship experience preferred. 0-2 years experience. San Jose, CA.",
            role_type="unknown",
        )
        result, _ = apply_filter_pipeline(job, {"mode": "new_grad_full_time"}, {})
        assert result is not None
        assert result.verdict is not None and result.verdict.career_level == "unknown"
        assert result.role_type == "new-grad"

    def test_freshness_handles_naive_timestamps_from_shared_parser(self):
        from dataclasses import replace
        from src.adapters.eightfold import _parse_iso as eightfold_parse_iso
        from src.adapters.microsoft_research import _parse_iso as msr_parse_iso
        from src.adapters.phenom_people import _parse_posted_at as phenom_parse_posted_at
        from src.filtering import filter_freshness

        for parsed in (
            eightfold_parse_iso("2025-01-15T00:00:00"),
            msr_parse_iso("2025-01-15T00:00:00"),
            phenom_parse_posted_at({"postedDate": "2025-01-15T00:00:00"}),
        ):
            assert parsed is not None
            assert parsed.tzinfo == timezone.utc
            filter_freshness(replace(make_job(), posted_at=parsed), {"freshness_hours": 24})
