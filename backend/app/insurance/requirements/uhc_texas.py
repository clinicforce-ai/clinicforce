"""Published requirements for the exact 2026 UHC Texas QMB office product."""

from app.insurance.published_plan_benefits import UHC_TX_QMB_H4514_024_2026, UHC_TX_QMB_OFFICE_CODES


REFERRAL_SOURCE = {
    'label': '2026 UHC Dual Complete Texas quick reference, specialist referrals',
    'url': 'https://www.uhcprovider.com/content/dam/provider/docs/public/health-plans/medicare/2026/qrg/2026-UHC-Dual-Complete-TX-QRG-H2406-H4514.pdf',
    'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
}

AUTHORIZATION_SOURCE = {
    'label': 'WellMed July 2026 Prior Authorization List',
    'url': 'https://www.wellmedhealthcare.com/wp-content/uploads/2026/05/WellMed-PAL-July-2026.pdf',
    'effective_from': '2026-07-01', 'effective_to': '2026-12-31',
}

UHC_TX_MA_REFERRAL_SOURCE = {
    'label': 'UnitedHealthcare Texas Medicare Advantage PPO specialist referrals',
    'url': 'https://www.uhcprovider.com/en/health-plans-by-state/texas-health-plans/tx-medicare-plans/tx-med-adv.html',
    'source_version': 'Texas MA plan description, checked 2026-10-21',
    'verified_at': '2026-10-21', 'effective_from': '2026-01-01',
    'effective_to': '2026-12-31',
}


def decision(kind: str, benefits: dict, codes: set[str], context: dict) -> tuple | None:
    if (benefits.get('published_plan_rule') != UHC_TX_QMB_H4514_024_2026
            or len(codes) != 1 or not codes <= UHC_TX_QMB_OFFICE_CODES
            or str(context.get('pos') or '') != '11'):
        return None
    if kind == 'referral':
        return ('Required', 'The 2026 Texas UHC Dual Complete quick reference requires a PCP referral for specialist visits. Confirm a valid referral on file.', REFERRAL_SOURCE)
    return ('Verification required', f'CPT {next(iter(codes))} is absent from the July 2026 WellMed list. Confirm this member’s delegated group and current authorization rule in ePRG.', AUTHORIZATION_SOURCE)


def prospective_ppo_office(result: dict, benefits: dict, context: dict, requirements: dict) -> None:
    """Resolve routine Texas direct MA PPO office requirements from the current list."""
    import re
    from app.insurance import identity, stedi_cpt_authorization
    from app.insurance.library_network_exclusions import product_kind
    from app.insurance.requirements import public_source_lookup as lookup

    day, group = str(context.get("service_date") or ""), str(context.get("group_number") or "")
    plans = context.get("plans") or []
    codes = {row.get("code") for row in result.get("codes") or []}
    if (not "2026-12-01" <= day <= "2026-12-31" or not re.fullmatch(r"[A-Z0-9]{5,16}", group.upper())
            or (result.get("stedi_payer") or {}).get("id") not in {"KMQTZ", "87726"}
            or not identity.payer_identity_verified(result.get("identity") or benefits.get("identity") or {})
            or benefits.get("network_status") != "in_network" or benefits.get("service_date_matches") is False
            or not stedi_cpt_authorization.coverage_period_allows(benefits, day)
            or str(context.get("pos")) != "11" or not context.get("rendering_npi")
            or len(plans) != 1 or product_kind(plans[0]) not in {"local_medicare_advantage_ppo", "group_medicare_advantage_ppo"}
            or re.search(r"\b(?:dual|snp|wellmed|optum|healthtexas)\b", plans[0], re.I)
            or len(codes) != 1 or not codes <= {str(n) for n in (*range(99202, 99206), *range(99212, 99216))}):
        return
    url = lookup.UHC_MEDICARE_PA_DEC
    retrieved = lookup._read(url, day)
    if not retrieved:
        return
    page, digest = retrieved
    _, delegated_marker, tail = page.partition("Delegated plans")
    delegates, procedures_marker, procedures = tail.partition("Procedures and services")
    if (not re.search(r"effective\s+dec(?:ember|\.)?\s+1,?\s*2026", page[:1000], re.I)
            or not delegated_marker or not procedures_marker or "WellMed" not in delegates or "HealthTexas" not in delegates
            or "Plans included" not in page or re.search(rf"(?<![A-Z0-9]){re.escape(group.upper())}(?![A-Z0-9])", delegates.upper())):
        return
    code = next(iter(codes))
    if code in lookup._CODE.findall(procedures) or any(int(lo) <= int(code) <= int(hi)
            for lo, hi in re.findall(r"(?<!\d)(\d{5})\s*[-–]\s*(\d{5})(?!\d)", procedures)):
        return
    for kind in ("referral", "authorization"):
        current = requirements[kind]
        if current.get("status") != "Verification required" or "conflict" in str(current.get("reason") or "").casefold():
            continue
        source = ({**UHC_TX_MA_REFERRAL_SOURCE, "source_type": "official_published_rule"} if kind == "referral" else lookup._source(
            "UnitedHealthcare December 2026 MA prior authorization list", url, digest, "2026-12-01"))
        reason = ("Texas UnitedHealthcare Medicare Advantage PPO permits direct specialist office visits." if kind == "referral"
                  else f"CPT {code} is absent from the current direct UnitedHealthcare Medicare Advantage authorization list, and the returned group is not listed as delegated.")
        requirements[kind] = {**current, "status": "Not required", "reason": reason, "sources": [source],
                              "member_specific_check": False}
