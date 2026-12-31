"""Scoped BCBSTX PPO office requirement evidence for the published rules."""
from app.insurance import cpt_rules, stedi_cpt_authorization
from app.insurance.identity import generic_plan_label, patient_benefits_bound
from app.insurance.requirements.evidence import _key


PAYER_NAMES = {'bcbstx', 'bcbstexas', 'bluecrossblueshieldoftexas',
               'bluecrossandblueshieldoftexas', 'bluecrossblueshieldtx',
               'bluecrossblueshieldtexas'}
ROUTINE_OFFICE_CODES = {str(code) for code in (*range(99202, 99206), *range(99212, 99216))}

AUTH_SOURCE_99214 = {
    'label': 'Clinic-confirmed BCBSTX PPO CPT 99214 office authorization rule',
    'source_version': 'Clinic confirmation received 2026-11-17',
    'verified_at': '2026-11-17', 'effective_from': '2026-11-17',
    'effective_to': '2026-12-31',
}
ROUTINE_OFFICE_AUTH_SOURCE = {
    'label': 'Clinic-confirmed BCBSTX PPO routine office E/M authorization rule',
    'source_version': 'Clinic instruction for routine new and established office visits, received 2026-11-29',
    'verified_at': '2026-11-29', 'effective_from': '2026-11-29',
    'effective_to': '2026-12-31',
}


NCS_AUTH_SOURCE = {
    'label': 'BCBSTX 2026 commercial prior-authorization lists for NCS',
    'url': 'https://www.bcbstx.com/provider/claims/claims-eligibility/um/pri-aso',
    'source_version': 'Fully insured and other ASO 2026 code lists checked 2026-12-23; CPT 95907–95913 absent; lists are non-exhaustive',
    'verified_at': '2026-12-23', 'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
    'provider_contact': '800-451-0287',
    'provider_contact_source': 'https://www.bcbstx.com/docs/provider/tx/standards/manuals/ppo-provider-manual/ppo-seca-support-services.pdf#page=5',
}


def same_day_visit(kind: str, result: dict, benefits: dict, context: dict,
                   codes: set[str], payer_names: set[str]) -> bool:
    day = str(context.get('service_date') or '')
    return ((kind == 'referral' or kind == 'authorization' and len(codes) == 1
             and codes <= (ROUTINE_OFFICE_CODES | cpt_rules.EEG_DESCRIPTIONS.keys())
             and str(context.get('pos') or '') == '11')
            and benefits.get('service_date_matches') is None
            and benefits.get('network_status') == 'in_network'
            and stedi_cpt_authorization.coverage_period_allows(benefits, day)
            and bool(payer_names & PAYER_NAMES))


def bound_plus_surname_warning(identity: dict, benefits: dict, context: dict,
                               plans: list[str], codes: set[str], payer_names: set[str]) -> bool:
    day = str(context.get('service_date') or '')
    plan_keys = {_key(plan) for plan in plans if plan}
    return (bool(payer_names & PAYER_NAMES)
            and codes == {'99214'} and str(context.get('pos') or '') == '11'
            and '2026-11-17' <= day <= '2026-12-31'
            and 'preferredprovideroptionplusmedical' in plan_keys
            and plan_keys <= {'preferredprovideroptionplusmedical', 'bluechoiceppo', 'ci'}
            and benefits.get('network_status') == 'in_network'
            and patient_benefits_bound(identity) and identity.get('status') == 'warning'
            and identity.get('reconciliation_rule') is None and identity.get('can_confirm') is True
            and [row.get('field') for row in identity.get('differences') or []] == ['last_name']
            and not identity.get('policy_differences') and not identity.get('missing_fields'))


def office_follow_up(exact: set[str], in_network: bool, office: bool, day: str,
                     names: set[str], plans: list[str]) -> bool:
    plan_keys = {_key(plan) for plan in plans}
    # Stedi may return an explicit standard PPO insurance-type label rather
    # than the marketing product name. Neither HMO nor Medicare PPO clears
    # this local commercial physician-office rule.
    ppo_labels = {'bluechoiceppo', 'preferredproviderorgppo', 'preferredproviderorganizationppo'}
    return (exact <= ppo_labels and in_network and office and day >= '2026-10-26'
            and bool(names & PAYER_NAMES)
            and bool((ppo_labels | {'preferredprovideroptionmedical', 'preferredprovideroptionplusmedical'}) & plan_keys)
            and all(generic_plan_label(plan) or _key(plan) in ppo_labels for plan in plans))


def diagnostic_referral(exact: set[str], in_network: bool, day: str, names: set[str],
                        plans: list[str], codes: set[str], context: dict) -> bool:
    """PCP access rules for in-network diagnostic services at the specialist office."""
    tests = {code for code in codes if cpt_rules.service_definition(code)["family"] == "eeg"}
    return (bool(tests) and codes - tests <= ROUTINE_OFFICE_CODES and context.get("pos") == "11"
            and office_follow_up(exact, in_network, True, day, names, plans))


def authorization_reason(exact: set[str], in_network: bool, day: str, names: set[str],
                         plans: list[str], codes: set[str], context: dict) -> str:
    if codes <= cpt_rules.EEG_DESCRIPTIONS.keys() and diagnostic_referral(
            exact, in_network, day, names, plans, codes, context):
        return ("The BCBSTX commercial authorization lists are nonexhaustive. "
                "The member’s product and any delegated utilization review rules control this EEG.")
    return ("The BCBSTX published list does not establish authorization for this member and selected code; "
            "product and ASO exceptions require a member-specific check.")


def member_product_key(plans: list[str], exact: set[str]) -> str:
    return next((_key(plan) for plan in plans if _key(plan).startswith('preferredprovideroption')),
                next(iter(exact), 'bluechoiceppo'))


def diagnostic_authorization_reason(codes: set[str]) -> str:
    if codes & cpt_rules.EMG_ADD_ONS:
        return 'The payer response leaves member-specific authorization for the selected electrodiagnostic tests unresolved.'
    return 'The 2026 commercial lists omit the selected NCS code; the payer response does not identify the member-specific authorization requirement.'
