"""A clinic fee reference must not turn an unmapped product into a missing-fee prompt."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.api.routers import commercial_estimator  # noqa: F401 - initialize the route imports
from app.api.routers.commercial_flow.commercial_previsit_rate_reference import clarify_blue_cross_reference


def test_existing_scoped_blue_cross_fee_replaces_enter_rate_prompt():
    prompt = "Please enter rate for CPT 99203 from the Blue Cross and Blue Shield of Texas fee schedule."
    result = {"payer": "Blue Cross Blue Shield Tx", "issues": [prompt],
        "temporary_rate_reference": {"lines": [{"id": "99203:1", "code": "99203", "units": 1,
            "modifiers": [], "unit_reference_cents": 10117, "source_reference": "library:synthetic"}]},
        "price_range": {"lines": [{"id": "99203:1", "code": "99203", "units": 1,
            "modifiers": [], "allowed_cents": None,
            "rate_resolution": {"status": "RATE_UNAVAILABLE"}, "issues": [prompt]}]}}
    clarify_blue_cross_reference(result)
    line = result["price_range"]["lines"][0]
    assert not any("Please enter rate" in issue for issue in line["issues"] + result["issues"])
    assert "provisional reference" in line["issues"][0]
    assert line["allowed_cents"] is None


def test_unmatched_reference_keeps_missing_rate_prompt():
    prompt = "Please enter rate for CPT 99203 from the Blue Cross fee schedule."
    result = {"payer": "Blue Cross", "issues": [prompt],
        "temporary_rate_reference": {"lines": [{"id": "99214:1", "code": "99214", "units": 1,
            "unit_reference_cents": 8500, "source_reference": "library:synthetic"}]},
        "price_range": {"lines": [{"id": "99203:1", "code": "99203", "units": 1,
            "rate_resolution": {"status": "RATE_UNAVAILABLE"}, "issues": [prompt]}]}}
    clarify_blue_cross_reference(result)
    assert result["price_range"]["lines"][0]["issues"] == [prompt]
