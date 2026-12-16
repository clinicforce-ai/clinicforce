"""Explain the evidence needed to finish an unsaved visit collection estimate."""

from __future__ import annotations


def steps(result: dict) -> list[dict[str, str]]:
    if (result.get('collection') or {}).get('amount_cents') is not None:
        return []

    coverage = (result.get('coverage') or {}).get('status')
    network = result.get('network_status')
    medicare = result.get('original_medicare') is True
    lines = result.get('lines') or []
    codes = ', '.join(dict.fromkeys(str(line.get('code')) for line in lines if line.get('code')))
    categories = ', '.join(dict.fromkeys(str(line.get('service_type')) for line in lines
                                     if line.get('service_type')))
    issues = result.get('issues') or []
    answer = []

    def add(why: str, action: str, value_to_check: str) -> None:
        answer.append({'why': why, 'action': action, 'value_to_check': value_to_check})

    if result.get('planning_provisional'):
        add('The EMG/NCS code or extent is a provisional cost-planning assumption.',
            'Enter the confirmed testing details or adjust the study-count slider, then rerun the Stedi service check.',
            'Planned NCS study count, needle examination extent and whether a separate office assessment is planned.')

    if 'patient_given_name' in result and (not result.get('patient_given_name') or not result.get('patient_family_name')):
        add('The payer did not return a patient name, so this visit is not identified.',
            'Enter the patient first and last name from the insurance card, then rerun the payer check.',
            'Patient first name, last name, member ID and date of birth for the selected insurer.')
        return answer

    if coverage != 'active_today':
        if result.get('stedi_eligibility_support') == 'NOT_SUPPORTED':
            add('Stedi has no live eligibility route for this benefit administrator, so insured benefits are unverified.',
                'Configure an electronic eligibility/benefit route with the administrator; reconcile the refundable deposit after the processed claim.',
                'Active member coverage, the selected office and procedure benefits, and the actual insured patient share.')
            return answer
        add('ClinicForce has no confirmed coverage for the proposed visit date.',
            'Open this Stedi check by its check ID. Correct the card payer, member ID, patient and subscriber details if the payer rejected them; otherwise configure an electronic eligibility route for this payer and visit date.',
            'Active medical coverage for the visit date and the selected service categories' +
            (f' ({categories})' if categories else '') + '.')
        return answer

    if any('Benefits did not match' in issue for issue in issues):
        add('The returned benefits are not bound to the person and member entered.',
            'Compare the Stedi subscriber and dependent with the insurance card before using any benefit balances.',
            'Exact member ID, patient name and birth date, subscriber relationship, and returned plan.')
    if not result.get('plan_name') and not medicare:
        add('The payer did not identify one medical plan product for this member.',
            'Check the Stedi plan detail or the payer portal and map the exact product to the clinic contract.',
            'Plan or network product name, group number, and effective dates.')
    if medicare:
        add('Original Medicare Part B office pricing needs the dated CMS benefit and a clinic-approved Medicare fee for the selected CPT.',
            'Confirm CMS HETS enrollment for the selected provider, review the Part B benefit and clinic fee schedule, and check for QMB or other coverage before collecting.',
            'Part B active status, remaining Part B deductible, 20% coinsurance, QMB status, other payer or supplement, and dated Medicare allowed fee for CPT ' + (codes or 'the selected office visit') + '.')
    elif result.get('deposit_protected'):
        add('The reported office benefit has not settled Medicare or other-payer billing protection for this member.',
            'Use explicit member-specific QMB and other-payer evidence from the connected eligibility response. If it is absent, hold collection and review the payer or state eligibility source.',
            'Member-specific billing protection, payer order, and the selected specialist office copay for the visit date.')
    elif network == 'unknown':
        add('A benefit row marked in network does not confirm this clinician participates in the member plan.',
            'Check provider participation for the selected NMCT clinician and office against this exact member product.',
            'Rendering NPI, billing TIN, office location/POS 11, plan product, and in-network or out-of-network tier.')
    elif network == 'out_of_network':
        add('This provider is out-of-network, but the selected CPTs have no member-bound payer allowance for this visit.',
            'Configure a sourced, service-date out-of-network payer allowance for every selected CPT before calculating the insured share; Stedi benefit percentages alone do not supply a dollar price.',
            'Payer allowed amount and out-of-network copay, coinsurance, deductible and out-of-pocket remaining for each selected CPT' +
            (f' ({codes})' if codes else '') + '; any balance-billing limit.')

    unpriced = [str(line.get('code')) for line in lines if line.get('code') and line.get('allowed_cents') is None]
    if unpriced and network == 'in_network' and not medicare:
        add('Eligibility confirms benefits but does not supply the clinic allowed price for every planned CPT.',
            'Match the active clinic contract fee or obtain a payer patient cost estimate for the exact plan, provider, office and visit date.',
            'Allowed amount for CPT ' + ', '.join(dict.fromkeys(unpriced)) +
            ', units, modifiers, plan product, rendering NPI, POS 11 and service date.')

    if (any('service category' in issue.lower() for issue in issues)
            or any(line.get('patient_cents') is None for line in lines)):
        add('The applicable service benefit or cost-sharing amount is incomplete.',
            'Review the service-specific eligibility rows in Stedi; use office STC 98 for E/M and diagnostic STC 73 for NCS/EMG.',
            'Coverage, specialist copay, coinsurance percent, individual and family deductible remaining, '
            'individual and family out-of-pocket remaining, and authorization/referral status for the selected CPTs' +
            (f' ({codes})' if codes else '') + '.')

    if not answer:
        add('The visit share or collection calculation did not reconcile.',
            'Inspect the Stedi benefit rows and selected CPT fee sources, then rerun the estimate after the conflicting input is corrected.',
            'Patient share, plan share, allowed total, any prior payments, and the exact collection blocker shown above.')
    return answer
