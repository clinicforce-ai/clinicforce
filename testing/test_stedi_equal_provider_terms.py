"""Provider-related rows must not invalidate identical unconditional terms."""
import pytest

from app.insurance.stedi_benefits.terms import select_cost_share_rows


def _terms(entity, **override):
    base = {'code': 'A', 'serviceTypeCodes': [], 'service': {'system': 'CPT', 'value': '99213'},
            'coverageLevel': 'INDIVIDUAL', 'network': {'indicator': 'IN_NETWORK'},
            'benefitPercent': '0.23', 'evidence_path': 'a', 'plan_index': 0}
    other = {**base, 'relatedEntities': entity, 'evidence_path': 'b', **override}
    return select_cost_share_rows([other, base], {}, '98', '99213', {'IN_NETWORK'}, None)


PROVIDER = [{'type': 'PROVIDER', 'name': {'organizationName': 'Example provider'}, 'provider': {}}]


def test_identical_unqualified_and_provider_related_terms():
    selected = _terms(PROVIDER)
    assert selected.coinsurance is not None
    assert selected.coinsurance['evidence_path'] == 'a'
    assert set(selected.coinsurance['evidence_paths']) == {'a', 'b'}


@pytest.mark.parametrize('entity,override', [(PROVIDER, {'benefitPercent': '0.35'}),
    (PROVIDER, {'messages': ['ONLY AFTER REFERRAL']}),
    ([{'type': 'PAYER'}], {}), (PROVIDER, {'plan_index': 1})])
def test_other_qualifiers_or_different_amount_still_conflict(entity, override):
    selected = _terms(entity, **override)
    assert selected.coinsurance is None
    assert set(selected.conflicts['coinsurance']) == {'a', 'b'}
