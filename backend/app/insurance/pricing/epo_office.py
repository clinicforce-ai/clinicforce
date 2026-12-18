"""Scoped BCBSTX specialist office benefit compatibility."""
from app.insurance import commercial, prebooking_evidence
from app.insurance.provider_specialty import office_role
from app.insurance.stedi_benefits.fields import _benefit_notes, _network_indicator
from app.insurance.stedi_benefits.selection import select_benefit_rows

def _apply_bcbstx_epo_office_terms(terms: dict, payload: dict, stc: str, code: str,
                                  rules: dict, service_date: str) -> None:
    """Use the EPO specialist share when the verified BCBS office has no copay."""
    if (not rules.get('bcbstx_epo_office') or stc != '98'
            or code not in {str(n) for n in (*range(99202, 99206), *range(99212, 99216))}
            or office_role(rules.get('provider_specialties') or []) != 'specialist'
            or terms.get('copay_cents') is not None or terms.get('deductible_applies') is False
            or terms.get('network_status') != 'in_network'
            or not (terms.get('deductible_id') or terms.get('family_deductible_id'))
            or not (terms.get('oop_id') or terms.get('family_oop_id'))):
        return
    selected = select_benefit_rows(payload, stc, True, procedure_code=code,
        service_date=service_date, selected_ids=None,
        office_service_types=rules.get('office_service_types'),
        place_of_service=rules.get('place_of_service'),
        visit_context=rules.get('visit_context'), provider_npi=rules.get('provider_npi'),
        provider_specialties=rules.get('provider_specialties'))
    if any(row.get('code') == 'B' for row in selected.entries):
        return
    office_shares = [row for row in selected.entries if row.get('code') == 'A'
                     and stc in (row.get('serviceTypeCodes') or [])]
    allowed_notes = ({'SPECIALIST', 'EPO NETWORK'}, {'SPECIALIST', 'PAR NETWORK'},
                     {'EPO NETWORK', 'PAR NETWORK'})
    if any(set(note.strip().upper() for note in _benefit_notes(
            [row.get('messages'), row.get('additionalInformation')])) not in allowed_notes
            for row in office_shares):
        return
    epo = [row for row in office_shares
        if _network_indicator(row) in {'Y', 'YES', 'IN_NETWORK'}
        and set(note.strip().upper() for note in _benefit_notes(
            [row.get('messages'), row.get('additionalInformation')])) == {'SPECIALIST', 'EPO NETWORK'}]
    if len(epo) != 1:
        return
    options = {row['id']: row for row in commercial.reported_stedi_options(payload, stc)}
    percent = options.get(epo[0]['evidence_path'], {}).get('percent')
    if percent is None:
        return
    terms['coinsurance_percent'] = percent
    terms['coinsurance_id'] = epo[0]['evidence_path']
    terms['selected_benefit_ids'] = [row['evidence_path'] for row in epo]
    terms['deductible_applies'] = True
    terms['deductible_applicability'] = ('ALREADY_MET' if terms.get('deductible_remaining_cents') == 0 else 'APPLIES')
    terms['deductible_default_source'] = 'bcbstx_epo_no_copay_rule'
    terms['benefit_assumptions'] = [note for note in terms.get('benefit_assumptions', [])
        if not note.startswith('Clinic policy assumes the remaining in-network deductible')]
    terms['review_reasons'] = [reason for reason in terms.get('review_reasons', [])
        if reason not in prebooking_evidence._EPO_COST_SHARE_ISSUES]
    terms['requires_review'] = bool(terms['review_reasons'])

