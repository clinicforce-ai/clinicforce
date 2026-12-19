"""Prospective guidance is surfaced only for the matching recovery context."""

import pytest

from app.insurance import prebooking_knowledge


@pytest.mark.parametrize("payer, pos, modality, gaps, expected", [
    ({"stediId": "62308"}, "10", "audio_video", {"cost_sharing"}, True),
    ({"stediId": "EXAMPLE", "primaryPayerId": "62308"}, "10", "audio_video", {"plan_product"}, True),
    ({"stediId": "62308"}, "11", "audio_video", {"cost_sharing"}, False),
    ({"stediId": "62308"}, "10", "audio_only", {"cost_sharing"}, False),
    ({"stediId": "62308"}, "10", "audio_video", {"secondary_coverage"}, False),
    ({"stediId": "60054"}, "10", "audio_video", {"cost_sharing"}, False),
])
def test_cigna_home_video_reimbursement_guidance(payer, pos, modality, gaps, expected):
    rules = prebooking_knowledge.for_scope(payer, {}, gaps, pos=pos, telehealth_modality=modality)
    advice = [row["rule"] for row in rules if row["source"] == "cigna_virtual_care_r31"]
    assert bool(advice) is expected
    if expected:
        assert "POS 02" in advice[0]
        assert "member's plan" in advice[0]
        assert "do not change inquiry POS" in advice[0]
