"""Grounding check: grounded fields pass, fabricated fields are flagged with reasons."""
from loomcrew.grounding import GroundingCheck

JOB_PAGE = """
Senior Python Backend Engineer at Acme Corp
Location: Berlin, Germany (hybrid)
Salary: €60-80K per year
Employment type: Full-time
Requirements: 5+ years Python, FastAPI, PostgreSQL, Docker
"""

RECIPE_PAGE = """
Chana Masala recipe. Ingredients: chickpeas, tomatoes, onion, ginger, garlic,
cumin, coriander. Time: 40 minutes. Serves 4. In stock at the market.
"""


def test_grounded_job_fields_pass():
    obj = {
        "title": "Senior Python Backend Engineer",
        "company": "Acme Corp",
        "location": "Berlin, Germany",
        "salary_min": 60000,
        "salary_max": 80000,
        "salary_currency": "EUR",
        "salary_period": "annual",
        "employment_type": "full_time",
        "requirements": ["5+ years Python", "FastAPI", "PostgreSQL", "Docker"],
    }
    gc = GroundingCheck(JOB_PAGE)
    assert gc.unsupported(obj) == []
    assert gc.fabrication_rate(obj) == 0.0


def test_fabricated_numbers_and_strings_flagged():
    obj = {
        "title": "Head of Robot Plumbing",          # not on page
        "company": "Acme Corp",
        "location": "Berlin, Germany",
        "salary_min": 60000,
        "salary_max": 95000,                          # page says 80K
        "salary_currency": "USD",                     # page says €
        "salary_period": "annual",
        "employment_type": "full_time",
        "requirements": ["5+ years Python"],
    }
    gc = GroundingCheck(JOB_PAGE)
    bad = {u["path"]: u["reason"] for u in gc.unsupported(obj)}
    assert "$.title" in bad
    assert "$.salary_max" in bad
    assert "$.salary_currency" in bad
    assert "$.company" not in bad
    assert 0 < gc.fabrication_rate(obj) < 1


def test_nulls_are_trivially_supported():
    obj = {"title": None, "company": None, "location": None, "salary_min": None,
           "salary_max": None, "salary_currency": None, "salary_period": None,
           "employment_type": None, "requirements": []}
    gc = GroundingCheck("totally unrelated page text about gardening")
    assert gc.unsupported(obj) == []


def test_k_notation_and_currency_symbols():
    gc = GroundingCheck("Salary $60-120K per year, USD")
    assert gc.check_value(60000, "$.salary_min")[0]
    assert gc.check_value(120000, "$.salary_max")[0]
    assert gc.check_value("USD", "$.salary_currency")[0]
    assert not gc.check_value("EUR", "$.salary_currency")[0]


def test_recipe_list_items():
    gc = GroundingCheck(RECIPE_PAGE)
    ok = gc.check_value({"ginger", "cumin"}, "$.ingredients")[0]
    assert ok
    bad = gc.check_value({"dragonfruit"}, "$.ingredients")[0]
    assert not bad