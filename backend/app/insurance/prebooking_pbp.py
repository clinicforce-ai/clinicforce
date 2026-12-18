"""CMS 2026 PBP categories used by the prospective estimator.

Plan-level fixed terms never establish member accumulators or participation.
Category ranges, tiered benefits and overlapping service rules stay unresolved.
"""
from __future__ import annotations

from app.insurance import cpt_rules
from app.insurance.provider_specialty import office_role

CATEGORIES = {"primary_office": "7a", "specialist_office": "7d", "diagnostic_office": "8a1",
              "diagnostic_radiology": "8b1", "outpatient_xray": "8b3", "laboratory": "8a2"}


def category(code: str, roles: list, pos: str | None) -> str | None:
    if pos not in {"11", "02", "10"}:
        return None
    definition = cpt_rules.service_definition(code)
    if definition["group"] == "visit":
        role = office_role(roles)
        if pos in {"02", "10"}:
            return "telehealth_specialist" if role == "specialist" else "telehealth_primary" if role == "primary_care" else None
        return "specialist_office" if role == "specialist" else "primary_office" if role == "primary_care" else None
    if pos != "11":
        return None
    if code in cpt_rules.NCS_CODES | cpt_rules.EMG_CODES:
        return "diagnostic_office" if office_role(roles) == "specialist" else None
    if code.isdigit():
        numeric = int(code)
        # Specific CT and MR diagnostic imaging ranges, separate from plain X-rays.
        if 70450 <= numeric <= 70498 or 70540 <= numeric <= 70559 or 72125 <= numeric <= 72158 or 72191 <= numeric <= 72198:
            return "diagnostic_radiology"
        # The selected catalog identifies this MRI explicitly.
        if definition.get("family") == "pelvis_mri":
            return "diagnostic_radiology"
    return None


def telehealth_rules(row: dict, deductible_applies, fixed, fixed_percent) -> dict:
    """CMS B7j specifically identifies additional covered telehealth services."""
    prefix = "pbp_b7j_"
    if (row.get(prefix + "bendesc_yn") != "1" or row.get(prefix + "ded_yn") != "2"
            or row.get(prefix + "maxenr_yn") != "2"):
        return {}
    services = set(row.get(prefix + "mc_bendesc_cats", "").split(";"))
    copay = 0 if row.get(prefix + "copay_yn") == "2" else fixed(row, prefix + "copay_mc_amt_min", prefix + "copay_mc_amt_max")
    coins = fixed_percent(row, prefix + "coins_yn", prefix + "coins_pct_mc_min", prefix + "coins_pct_mc_max")
    if copay is None or coins is None:
        return {}
    benefit = {"copay_cents": copay, "coinsurance_percent": coins,
               "deductible_applies": deductible_applies("7j"), "period": "VISIT",
               "cost_share_sequence": "deductible_first"}
    for kind, field in (("authorization", "auth_yn"), ("referral", "refer_yn")):
        if row.get(prefix + field) in {"1", "2"}:
            benefit[kind + "_required"] = row[prefix + field] == "1"
    return {name: benefit.copy() for name, category_code in
            (("telehealth_primary", "7a"), ("telehealth_specialist", "7d")) if category_code in services}


def diagnostic_rules(row: dict, deductible_applies, fixed, fixed_percent) -> dict:
    """Section B8 distinguishes diagnostic testing, lab, diagnostic radiology and X-ray."""
    fields = (("laboratory", "8a", "lab", "1 in 1", "lab_copay_amt", "lab_copay_amt_max", "coins_pct_lab", "coins_pct_lab_max"),
              ("diagnostic_radiology", "8b", "drs", "1 in 2", "copay_amt_drs", "copay_amt_drs_max", "coins_pct_drs", "coins_pct_drs_max"),
              ("outpatient_xray", "8b", "cmc", "1 in 1", "copay_mc_amt", "copay_mc_amt_max", "coins_pct_cmc", "coins_pct_cmc_max"))
    rules = {}
    for name, group, _, service, copay_low, copay_high, coins_low, coins_high in fields:
        prefix = f"pbp_b{group}_"
        if row.get(prefix + "ded_yn") != "2" or row.get(prefix + "maxenr_yn") != "2":
            continue
        copay = (0 if row.get(prefix + "copay_yn") == "2" else
                 fixed(row, prefix + copay_low, prefix + copay_high))
        coins = fixed_percent(row, prefix + "coins_yn", prefix + coins_low, prefix + coins_high)
        # A positive copay across multiple facilities or visit-level ranges
        # requires exact EOC setting evidence; fixed zero or coins is unambiguous.
        if copay != 0 or coins is None:
            continue
        if row.get(prefix + "coins_yn") != "2" and row.get(prefix + coins_low) is None:
            continue
        rules[name] = {"copay_cents": 0, "coinsurance_percent": coins,
                       "deductible_applies": deductible_applies(CATEGORIES[name]), "period": "SERVICE",
                       "cost_share_sequence": "deductible_first",
                       "authorization_required": row.get(prefix + "auth_yn") == "1",
                       "referral_required": row.get(prefix + "refer_yn") == "1"}
    return rules


def _deductible_scope(annual: dict, category_code: str) -> bool | None:
    scopes = []
    for prefix, applies, categories in (("pbp_d_oon_deduct_", "m_yn", "m_cats"),
            ("pbp_d_comb_deduct_", "oon_m_yn", "oon_m_cats")):
        if annual.get(prefix + "yn") == "2":
            scopes.append(False)
        elif annual.get(prefix + "yn") == "1":
            if annual.get(prefix + applies) == "1":
                scopes.append(True)
            elif annual.get(prefix + applies) == "2" and annual.get(prefix + categories):
                scopes.append(category_code in annual[prefix + categories].split(";"))
            else:
                return None
        else:
            return None
    return any(scopes)


def out_of_network_rules(groups: list[dict], annual: dict, fixed, fixed_percent) -> dict:
    rules = {}
    prefix = "pbp_c_oon_outpt_"
    for category_name, code in CATEGORIES.items():
        matches = [row for row in groups if code in row.get("pbp_c_oon_out_mc_bendesc_cats", "").split(";")]
        if len(matches) != 1:
            continue
        row = matches[0]
        if row.get(prefix + "ded_yn") != "2" or row.get(prefix + "maxplan_yn") != "2":
            continue
        applies = _deductible_scope(annual, code)
        coins = fixed_percent(row, prefix + "coins_yn", prefix + "coins_min_pct", prefix + "coins_max_pct")
        copay = 0 if row.get(prefix + "copay_yn") == "2" else fixed(row, prefix + "copay_min_amt", prefix + "copay_max_amt")
        if applies is None or coins is None or copay != 0:
            continue
        rules[category_name] = {"copay_cents": copay, "coinsurance_percent": coins,
                                "deductible_applies": applies, "period": "SERVICE",
                                "cost_share_sequence": "deductible_first"}
    return rules
