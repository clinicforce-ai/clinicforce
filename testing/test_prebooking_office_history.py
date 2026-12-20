"""Verified completed office history may adjust only an automatic office baseline."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from app.api.routers.staff_flow import prebooking_office_history
from app.insurance import cpt_policy_seed


@pytest.mark.parametrize('code,source,seen,expected', [
    ('99204', 'office_baseline', True, '99213'),
    ('99203', 'office_baseline', True, '99203'),
    ('99204', 'front_desk_correction', True, '99204'),
    ('99204', 'office_baseline', False, '99204'),
])
def test_verified_history_changes_only_untouched_default(monkeypatch, code, source, seen, expected):
    details = {'visit_type': 'new', 'reason': 'Office visit', 'planning_source': source,
               'selected_services': [{'code': code, 'units': 1}]}
    lines = [{'code': code, 'units': 1, 'modifiers': []}]
    monkeypatch.setattr(prebooking_office_history.cpt_policy, 'load', lambda _: cpt_policy_seed.active_config())
    check = AsyncMock(return_value=seen)
    monkeypatch.setattr(prebooking_office_history.prebooking_ecw, 'established_office', check)

    async def required(_name, action):
        return await action()

    monkeypatch.setattr(prebooking_office_history.prebooking_runtime, 'required', required)
    result, classification = asyncio.run(prebooking_office_history.resolve('new', details, 'clinic', '2026-12-20',
        {'rendering_npi': '1234567890'}, {'source': {'_patient_id': 'synthetic'}}, lines))
    assert result[0]['code'] == expected
    assert details['visit_type'] == ('established' if expected == '99213' else 'new')
    assert classification == {'requested': 'new', 'effective': details['visit_type'],
                              'correction': 'verified_ecw_prior_office_visit' if expected == '99213' else None,
                              'selected_services': [{'code': expected, 'units': 1, 'modifiers': []}]}
    if code != '99204' or source == 'front_desk_correction':
        check.assert_not_awaited()
