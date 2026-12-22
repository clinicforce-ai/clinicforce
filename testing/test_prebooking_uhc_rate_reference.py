"""Rate samples preserve provider class and product restrictions."""
from copy import deepcopy
from hashlib import sha256

import pytest

from app.insurance import prebooking_library, prebooking_reference_pricing, prebooking_uhc_rate_reference as reference


@pytest.fixture
def case(monkeypatch):
    content = b'synthetic immutable payer document'
    digest = sha256(content).hexdigest()
    headers = ['CPT/HCPCS', 'Modifier', 'CPT/HCPCS Description', 'Type of Service Description', 'Place of Service', 'Fee Amount']
    sample = 'Representative Fee Schedule Sample : as of 4/1/2026\nFee Schedule ID: {}  - NonFacility\n'
    pages = [
        {'number': 30, 'text': 'Network Participation Appendix\nSection 2. Notwithstanding the above section 1 of this Network Participation Appendix, this Agreement will not apply to the Benefit Plan types described in the following line items:'},
        {'number': 31, 'text': 'Regional PPO Medicare Advantage Benefit Plans.\nLocal PPO Medicare Advantage Benefit Plans.\nSection 3. Definitions:'},
        {'number': 36, 'text': 'Payment Appendix – All Payer\nFee Information Document: all except as listed below: Effective Date 5/30/2026: NATL 4726B'},
        {'number': 37, 'text': 'Payment Appendix – Medicare Advantage\nFee Information Document: all except as listed below: Effective Date 5/30/2026: HOU 7529\nFee Information Document: Effective Date 5/30/2026: HOU 5585: Provider Type:Provider Non-\nPhysician Provider'},
        {'number': 60, 'text': sample.format('NATL 4726B')},
        {'number': 80, 'text': sample.format('HOU 7529')},
        {'number': 90, 'text': sample.format('HOU 5585')},
    ]
    tables = [{'locator': f'Page {page}', 'rows': [headers, ['99213', '00', 'Office', 'E&M', 'NonFacility', amount]]}
              for page, amount in [(60, '$ 81.78'), (80, '$ 96.33'), (90, '$ 81.88')]]
    doc = {'id': 'contract', 'kind': 'contract', 'payer': '', 'label': 'United Healthcare contract',
           'sha256': digest, 'object_key': 'private', 'extraction': {'sha256': digest, 'pages': pages, 'tables': tables}}
    monkeypatch.setattr(reference.staff_store, 'list_library', lambda *_: [doc])
    monkeypatch.setattr(reference.staff_store, 'get_library', lambda *_: doc)
    monkeypatch.setattr(reference.object_store, 'get_object_bytes', lambda *_: content)
    monkeypatch.setattr('app.insurance.prebooking_public_rates.cached_rates', lambda *_: {})
    product = {'names': ['LPPO-AARP MEDICARE ADVANTAGE GIVEBACK FROM UHC TX-']}
    provider = {'npi': '1234567893', 'specialty_evidence': {'npi': '1234567893', 'source': 'NPPES primary taxonomy', 'taxonomy_code': '2084N0400X'}}
    source = {'payer_plan_bound': True, 'payer_plan_names': product['names'], 'rendering_provider': provider}
    inputs = {'payer_id': 'KMQTZ', 'rendering_provider': {'npi': provider['npi']}}
    selected = [{'id': 'one', 'code': '99213', 'units': 1, 'modifiers': []}]
    return doc, product, source, inputs, selected


def lookup(case, day='2026-12-22', pos='11', payer='UnitedHealthcare'):
    _, product, source, inputs, selected = case
    return reference.references('primary', payer, day, pos, source, inputs, product, selected)


def test_uhc_ma_physician_reference_and_explicit_exclusion(case):
    rate = lookup(case)['99213']
    assert rate['allowed_cents'] == 9633
    assert 'HOU 7529' in rate['source_reference'] and 'sample page 80' in rate['source_reference']
    assert 'Local PPO is excluded' in rate['scope_issue']
    _, product, source, inputs, selected = case
    rates = []
    prebooking_reference_pricing.append_estimation_references(selected, rates, 'primary', '2026-12-22', '11',
        source=source, inputs=inputs, product=product, scoped_only=True, payer_name='UnitedHealthcare')
    assert rates[0]['basis'] == 'medicare_fee_benchmark' and rates[0]['allowed_cents'] == 9633
    assert rates[0]['scope_issue'] == rate['scope_issue']


def test_nonphysician_schedule_and_group_ppo_scope(case):
    _, product, source, _, _ = case
    source['rendering_provider']['specialty_evidence']['taxonomy_code'] = '363L00000X'
    assert lookup(case)['99213']['allowed_cents'] == 8188
    product['names'][0] = 'UnitedHealthcare Group Medicare Advantage PPO'
    assert 'excluded' not in lookup(case)['99213']['scope_issue']


def test_untagged_contract_is_discoverable_only_for_matching_payer(case):
    assert len(prebooking_library.document_catalog('primary', {'displayName': 'UnitedHealthcare Group Medicare Advantage (PPO)'}, {})) == 1
    assert not prebooking_library.document_catalog('primary', {'displayName': 'Cigna'}, {})


@pytest.mark.parametrize('change', ['unbound', 'wrong_npi', 'unknown_taxonomy', 'commercial', 'other_payer', 'future_year',
                                     'before_effective', 'facility', 'modifier', 'conflicting_row', 'changed_checksum'])
def test_rejects_ambiguous_or_unmatched_scope(case, change):
    doc, product, source, inputs, selected = case
    if change == 'unbound': source['payer_plan_bound'] = False
    if change == 'wrong_npi': inputs['rendering_provider']['npi'] = '1244567893'
    if change == 'unknown_taxonomy': source['rendering_provider']['specialty_evidence']['taxonomy_code'] = '999999999X'
    if change == 'commercial': product['names'][0] = 'UnitedHealthcare Choice Plus'
    if change == 'modifier': selected[0]['modifiers'] = ['25']
    if change == 'conflicting_row':
        row = deepcopy(doc['extraction']['tables'][1]['rows'][1]); row[-1] = '$ 97.34'; doc['extraction']['tables'][1]['rows'].append(row)
    if change == 'changed_checksum': doc['extraction']['sha256'] = 'wrong'
    assert not lookup(case, day='2027-01-01' if change == 'future_year' else '2026-04-15' if change == 'before_effective' else '2026-12-22',
                      pos='22' if change == 'facility' else '11', payer='Cigna' if change == 'other_payer' else 'UnitedHealthcare')
