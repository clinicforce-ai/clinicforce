"""Humana Medicare PPO referral evidence, independent of plan-specific financial terms."""
from app.insurance import stedi_cpt_authorization
from app.insurance.requirements.evidence import _key


HUMANA_VALUE_CHOICE_057_SOURCE = {
    'label': '2026 Humana Value Choice (PPO) H7617-057 Summary of Benefits',
    'url': 'https://assets.humana.com/is/content/humana/H7617057000SB26pdf',
    'source_version': '2026 H7617-057 summary', 'verified_at': '2026-10-29',
    'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
}
HUMANA_2026_MA_PAL = {
    'label': 'Humana Medicare Advantage and D-SNP Prior Authorization and Notification List',
    'url': 'https://assets.humana.com/is/content/humana/FINAL_Medicare%20and%20DSNP%20Prior%20Authorization%20and%20Notification%20List%20-%207-1-2026pdf',
    'source_version': 'July 1, 2026 list, revised October 1, 2026', 'verified_at': '2026-10-29',
    'effective_from': '2026-10-01', 'effective_to': '2026-12-31',
}
REFERRAL_SOURCE = {
    'label': 'Humana 2026 provider manual, PPO specialist referrals',
    'url': 'https://assets.humana.com/is/content/humana/FINAL_773902ALL0725-A_2026_ProviderManual-Delegated_formattedpdf#page=15',
    'source_version': '2026 provider manual, referrals section',
    'verified_at': '2026-12-24', 'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
}


def applies(benefits: dict, context: dict, plans: list[str], codes: set[str]) -> bool:
    """Require active medical STC 30 Medicare PPO evidence, not a fee schedule label."""
    plan = benefits.get('plan_details') or {}
    names = plan.get('names') or []
    return (bool(codes) and codes <= {'99202', '99203', '99204', '99205', '99212', '99213', '99214', '99215'}
            and str(context.get('pos')) == '11' and benefits.get('network_status') == 'in_network'
            and 'humana' in context.get('payer_names', set()) and _key(plan.get('response_payer_name')) == 'humana'
            and bool(plan.get('medicare_ppo_evidence')) and not plan.get('medicare_hmo_evidence')
            and len(names) == 1 and {_key(name) for name in plans} == {_key(names[0])}
            and not any(word in _key(names[0]) for word in ('hmo', 'pos', 'pffs', 'd-snp', 'dsnp'))
            and not any(benefits.get(key) for key in ('source_errors', 'historical_only', 'network_conflict'))
            and stedi_cpt_authorization.coverage_period_allows(benefits, context['service_date']))
