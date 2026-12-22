
import pytest

from app.insurance import arrival_zero_default, encounter_summary
from app.insurance.collection import medicare_identity_hold


def rejected_booked():
    return {
        'payer': 'Medicare of Texas', 'plan': 'MB', 'payment_mode': 'insurance',
        'appointment_id': 'synthetic-appointment', 'ecw_coverage_active': True,
        'coverage_records': [{'status': 'active'}],
        'insurance_details': {'member_id': '1A11AA1AA111'},
        'eligibility_request_state': 'rejected',
        'eligibility_failure': {'kind': 'eligibility_rejected', 'codes': ['72']},
        'benefits': {'active': None},
        'recovery': {'state': 'complete', 'exhausted': True, 'outcome': 'no_match',
                     'active_policy_count': 0, 'raw_candidate_count': 0,
                     'steps': {'mbi': 'enrollment_unavailable'}},
    }


def test_rejected_medicare_identifier_collects_zero_after_automatic_recovery():
    result = rejected_booked()
    guidance = arrival_zero_default.apply(result, {'amount_cents': None})
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert guidance['collection_rule']['reference'] == medicare_identity_hold.REFERENCE
    assert result['benefits']['active'] is None
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 0


@pytest.mark.parametrize('change', [
    {'appointment_id': None},
    {'payment_mode': 'cash'},
    {'payer': 'Medicare Advantage'},
    {'insurance_details': {'member_id': '1EG4TE5MK73'}},
    {'eligibility_failure': {'kind': 'eligibility_rejected', 'codes': ['71']}},
    {'benefits': {'active': False}},
    {'coverage_records': [{'status': 'active'}, {'status': 'active'}]},
    {'card_check': {'status': 'conflict'}},
])
def test_only_recorded_part_b_with_rejected_malformed_id_is_eligible(change):
    result = {**rejected_booked(), **change}
    assert not medicare_identity_hold.applies(result)


def test_pending_recovery_does_not_publish_collection():
    result = rejected_booked()
    result['recovery']['state'] = 'pending'
    assert not medicare_identity_hold.applies(result)
