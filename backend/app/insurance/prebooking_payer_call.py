"""Verified payer contact and next steps after prospective evidence recovery."""

from __future__ import annotations

import re

from app.insurance import network_participation, prebooking_knowledge, stedi_payers
from app.insurance.stedi_benefits.fields import _benefit_notes, _dates_apply, _procedure, _stedi_entries

_AETNA_PROVIDER = prebooking_knowledge.SOURCES["aetna_provider"]
_BCBSTX_PROVIDER = prebooking_knowledge.SOURCES["bcbstx_provider"]

_PORTAL_GAPS = {
    "plan_product", "provider_network", "service_coverage", "cost_sharing", "deductible",
    "out_of_pocket", "diagnosis_applicability", "payer_requirements", "payer_cost_estimator",
}

_PROVIDER_PORTALS = {
    "62308": ("cigna", "Cigna for Health Care Professionals",
              "https://www.cigna.com/health-care-providers/cigna-for-hcp-online-portal-features"),
}


def _provider_portal_handoff(payer: dict, result: dict, missing: list[str], practice_id: str, services: str,
                            service_date: str, setting: str) -> dict | None:
    """Offer staff a documented provider portal inquiry for a bound, unresolved scope."""
    payer_id = str(payer.get("primaryPayerId") or payer.get("stediId") or "").upper()
    entry = _PROVIDER_PORTALS.get(payer_id)
    registration = result.get("patient_registration")
    if (not entry or not network_participation.is_nmct_practice(practice_id)
            or not isinstance(registration, dict) or not registration.get("member_id")
            or not _PORTAL_GAPS.intersection(missing) or result.get("recovery_pending")
            or result.get("cost_share_protected") or result.get("qmb_protected") or result.get("deposit_protected")
            or result.get("original_medicare") or result.get("_medicare_advantage")
            or set(missing) & {"billing_protection", "secondary_coverage", "payer_identity_conflict"}):
        return None
    brand, portal_name, url = entry
    name = str(payer.get("displayName") or "").casefold()
    plan = f"{name} {result.get('plan_name') or ''}".casefold()
    if (brand not in name and not (brand == "blue" and "bcbstx" in name)
            or any(word in plan for word in ("meritain", "administrator", "bluecard", "medicare", "medicaid", "chip"))):
        return None
    estimate_evidence = ("If needed for deductible or coinsurance collection, retrieve Cigna's Explanation of Estimate and provide it to the patient. "
                         "Keep it in the secure clinic record." if brand == "cigna" else
                         "If the payer offers a matching Patient Cost Estimator result, retain its member share and scope separately from eligibility. "
                         "Confirm billing restrictions before collecting.")
    return {
        "name": portal_name,
        "url": url,
        "instructions": (f"With your existing staff access, check Eligibility and Benefits for {services} on {service_date}{setting}. "
                         "Use the same member, plan group, rendering NPI and location. Use the questions below to check the missing terms."),
        "evidence_to_record": "Keep the dated eligibility response and reference in the secure clinic record. " + estimate_evidence,
    }


def _bluecard_verifier(payload: dict) -> bool:
    from app.insurance.stedi_benefits.fields import plan_details
    return bool(plan_details(payload).get("verification_payer"))


def _phone(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    digits = re.sub(r"\D", "", value)
    if not (10 <= len(digits) <= 15) or not re.fullmatch(r"[+()0-9.\-\s]+", value):
        return None
    return value[:40]


def _contacts(source: dict) -> list:
    contact_info = source.get("contactInformation") or {}
    contacts = contact_info.get("contacts") if isinstance(contact_info, dict) else None
    return [item for group in (source.get("contacts"), contacts) if isinstance(group, list)
            for item in group if isinstance(item, dict)]


def _telephone(source: dict) -> str | None:
    for contact in _contacts(source):
        if str(contact.get("communicationMode") or "").upper() in {"TE", "TELEPHONE"}:
            if phone := _phone(contact.get("communicationNumber")):
                return phone
        for key in ("phoneNumber", "phone", "telephoneNumber"):
            if phone := _phone(contact.get(key)):
                return phone
        for number in contact.get("phoneNumbers") or []:
            if phone := _phone(number):
                return phone
        for number in contact.get("communicationNumbers") or []:
            if (isinstance(number, dict) and str(number.get("type") or number.get("communicationMode") or "").upper()
                    in {"", "TE", "PHONE", "TELEPHONE", "PHONE_NUMBER"} and (phone := _phone(number.get("number")))):
                return phone
    return None


def payer_phone(payer: dict, payload: dict | None = None) -> str | None:
    """Only use a number explicitly attached to the payer, never a patient contact."""
    sources = [(payload or {}).get("payer"), payer]
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("phoneNumber", "phone", "telephoneNumber"):
            if phone := _phone(source.get(key)):
                return phone
        if phone := _telephone(source):
            return phone
    return None


def _benefits_contact(payload: dict, service_date: str) -> tuple[str, str] | None:
    contacts = set()
    for row in _stedi_entries(payload):
        if "30" not in (row.get("serviceTypeCodes") or []):
            continue
        try:
            if not _dates_apply(row.get("dates") or {}, service_date):
                continue
        except (ValueError, TypeError):
            continue
        for entity in row.get("relatedEntities") or row.get("benefitsRelatedEntities") or []:
            if not isinstance(entity, dict) or str(entity.get("type") or
                    entity.get("entityIdentifier") or "").upper().replace(" ", "_") not in {
                        "PARTY_PERFORMING_VERIFICATION", "THIRD-PARTY_ADMINISTRATOR", "THIRD_PARTY_ADMINISTRATOR"}:
                continue
            name = entity.get("name")
            name = name.get("organization") if isinstance(name, dict) else name
            if isinstance(name, str) and name.strip() and (phone := _telephone(entity)):
                contacts.add((name.strip()[:160], phone))
    return next(iter(contacts)) if len(contacts) == 1 else None


def _provider_directory(payer: dict, result: dict) -> tuple[str | None, str | None]:
    payer_id = str(payer.get("primaryPayerId") or payer.get("stediId") or "").upper()
    name = str(payer.get("displayName") or "").casefold()
    product = f"{name} {result.get('plan_name') or ''}".casefold()
    if payer_id == "FKZCT" and ("sbma" in name or "staff benefits" in name):
        return "1-888-505-7724", "https://sbmabenefits.com/providers/"
    if any(word in product for word in ("meritain", "administrator", "bluecard", "medicaid", "chip")):
        return None, None
    if "humana" in name and ("medicare" in product or result.get("original_medicare") or result.get("_medicare_advantage")):
        return "800-457-4708", "https://provider.humana.com/help-and-support"
    if payer_id == "60054" and "aetna" in name and result.get("plan_type"):
        phone = "1-800-624-0756" if result.get("plan_type") == "HMO" or "medicare" in product else "1-888-632-3862"
        return phone, _AETNA_PROVIDER
    if payer_id == "84980" and ("texas" in name or "bcbstx" in name):
        return "1-800-451-0287", _BCBSTX_PROVIDER
    if payer_id == "87726" and "unitedhealthcare" in name:
        return "1-877-842-3210", "https://www.uhcprovider.com/en/contact-us.html"
    if payer_id == "62308" and "cigna" in name and "medicare" not in product:
        return "1-800-882-4462", "https://www.cigna.com/health-care-providers"
    return None, None


_QUESTIONS = {
    "patient_identity": ("Which subscriber and dependent identifiers does the payer require for this member?",),
    "dependent_identity": ("Which subscriber does this dependent belong to, and which member identifier should be used?",),
    "visit_date": ("What coverage and benefit period apply on this date?",),
    "coverage_inactive": ("What date did this verified policy terminate, and is there an active replacement policy or administrator for the patient on the planned visit date?",),
    "payer_route": ("Which plan or benefit administrator handles these services for this policy?",),
    "payer_identity_conflict": ("Which current member ID belongs to this patient? The electronic responses disagree with the chart member ID or demographics.",
                                "What active medical product and benefit period apply to the verified patient and provider on this date?"),
    "payer_rejected": ("What is the specific rejection for this member, provider and date, and what corrected identifiers or routing will resolve it?",),
    "incomplete_payer_evidence": ("What active medical coverage and benefit period apply, and why did electronic verification not return them?",),
    "payer_restricted": ("Which provider verification channel can verify this coverage and the planned benefits?",),
    "payer_unsupported": ("Is the member covered on this date, and what cost sharing applies to these services?",),
    "plan_product": ("What is the exact medical product, group, and network name?",),
    "provider_network": ("Is this rendering provider participating at this location, and in which benefit tier?",),
    "service_coverage": ("Are the planned codes covered at this place of service, with these modifiers and units?",),
    "cost_sharing": ("Which benefit tier applies to this provider and location, and what copay and coinsurance apply to each service? Do they apply together, in which order, and once per visit or per service?",),
    "deductible": ("Does the deductible apply to each service? What balances remain, and which individual or family accumulator controls?",),
    "out_of_pocket": ("Which out-of-pocket cap applies to each charge, what remains, and are the individual and family thresholds embedded?",),
    "clinic_rate": ("What is the applicable contracted allowance for these CPTs, provider, POS, modifiers and date, or the payer’s member-specific cost estimate?",),
    "payer_allowance": ("What is the applicable out-of-network allowance per CPT, modifier, POS and unit, and may the provider balance bill?",),
    "medicare_advantage_eligibility": ("Which active Medicare Advantage product, member ID, effective dates and provider network apply to this visit?",
                                      "What cost sharing or remaining deductible and out-of-pocket balance applies, and is a referral or authorization required?"),
    "secondary_coverage": ("Which policy pays first? What responsibility may remain after the secondary policy, and are there billing protections?",),
    "billing_protection": ("Is the member enrolled in QMB or MQMB on the exact service date? What are the effective and termination dates and the current Medicaid/QMB status code? Does QMB cost-sharing protection apply to these Medicare-covered services?",),
    "diagnosis_applicability": ("Which diagnosis qualifies the quoted copay, deductible, coinsurance and authorization terms for the planned procedure? What terms apply to the actual diagnosis?",),
    "payer_requirements": ("Is there a referral or authorization requirement, and is an active approval on file for these services and units?",),
    "payer_cost_estimator": ("Can you provide a visit-specific Explanation of Estimate for this member, rendering provider and service setting?",),
}


_QUESTION_IMPACTS = {
    "patient_identity": "Match benefits to the patient before using them for collection.",
    "dependent_identity": "Bind the correct member and subscriber relationship before applying any benefits.",
    "visit_date": "Use the active coverage period and balances for the planned date; balances from a different period may change collection.",
    "payer_route": "Identify the payer or administrator that can confirm the applicable benefits and cost sharing.",
    "coverage_inactive": "Establish any active replacement coverage so its benefits and collection policy can be calculated.",
    "payer_identity_conflict": "Resolve the conflicting member or product before using a cost share or allowance for this patient.",
    "payer_rejected": "Correct the rejected request to obtain member-specific benefits before collecting.",
    "incomplete_payer_evidence": "Establish usable coverage and current financial terms before estimating the member's share.",
    "payer_restricted": "Use the permitted verification channel to establish coverage and cost sharing.",
    "payer_unsupported": "Determine whether insured benefits apply and what the member can be asked to pay.",
    "plan_product": "Match the applicable clinic contract, benefit tier and collection policy for this product.",
    "provider_network": "Determine the applicable network tier, rate, cost sharing and scheduling safeguards.",
    "service_coverage": "Establish which planned services are covered; excluded or limited services require separate pricing and review.",
    "cost_sharing": "Calculate the applicable fixed copay and percentage coinsurance in the correct order, without counting a shared charge twice.",
    "deductible": "Determine which portion of the allowed fee applies to the remaining deductible before other cost sharing.",
    "out_of_pocket": "Limit the estimate to the remaining applicable member cost-sharing cap.",
    "clinic_rate": "Resolve the remaining contracted allowance dependency and confirm the modeled member share before collecting.",
    "payer_allowance": "Apply the payer's allowed amount and any permitted separate charge when estimating responsibility.",
    "medicare_advantage_eligibility": "Establish the exact plan, network, protections and visit-specific member share before scheduling or collecting.",
    "secondary_coverage": "Account for the correct payer order, benefits and protections before charging any remaining member share.",
    "billing_protection": "Follow applicable billing protections, which may prohibit collecting otherwise reported cost sharing.",
    "diagnosis_applicability": "Apply only the benefits and requirements qualified by the patient's actual diagnosis.",
    "payer_requirements": "Determine whether referral or authorization must be verified before the service can proceed.",
    "payer_cost_estimator": "Obtain the member-specific estimate required for the clinic's collection decision.",
}


def _unresolved_services(result: dict, selected: list[dict]) -> list[dict]:
    """Keep a supported office component out of questions about a different service."""
    collection = result.get("collection") or {}
    if collection.get("basis") != "independent_component" or not collection.get("amount_cents"):
        return selected
    from app.insurance import cpt_rules, prebooking_booking
    scope = result.get("_pricing_scope") or {}
    unresolved = [row for row in selected if cpt_rules.service_definition(row["code"])["group"] != "visit"
                  or ("payer_requirements" in (result.get("financial_gaps") or [])
                      and prebooking_booking._service_checks([row], scope, result.get("network_status")))]
    return unresolved or selected


def _scoped_financial_questions(result: dict, key: str) -> list[str]:
    rows = [row for row in result.get("lines") or [] if row.get("code") and row.get("benefits")]
    if key not in {"cost_sharing", "deductible", "out_of_pocket"} or not rows:
        return []
    questions = {}
    for row in rows:
        terms = row["benefits"]
        text = None
        if key == "cost_sharing":
            if terms.get("copay_cents") is not None and terms.get("coinsurance_percent") is None:
                text = "What coinsurance applies, and is it charged in addition to the reported copay?"
            elif terms.get("coinsurance_percent") is not None and terms.get("copay_cents") is None:
                text = "Does a copay apply in addition to the reported coinsurance, and is it per visit or per procedure?"
        elif key == "deductible":
            family = ((terms.get("accumulator_evidence") or {}).get("deductible") or {}).get(
                terms.get("network_status") or result.get("network_status"), {}).get("family", {})
            if (terms.get("deductible_balance_scope") == "family_rule_unverified"
                    and not family.get("conflict") and type(family.get("remaining_cents")) is int):
                remaining = family["remaining_cents"] / 100
                text = f"The payer reported ${remaining:,.2f} remaining on the family deductible. Is the deductible aggregate or embedded, and if embedded, what individual remaining balance governs?"
            elif terms.get("deductible_applicability") == "APPLIES" and terms.get("deductible_remaining_cents") is None:
                text = "What applicable deductible balance remains, and does the individual or family balance control?"
            elif type(terms.get("deductible_remaining_cents")) is int and terms.get("deductible_applicability") == "UNKNOWN":
                text = "Does the reported remaining deductible apply to the selected service?"
            elif terms.get("deductible_applicability") in {None, "UNKNOWN"} and terms.get("deductible_remaining_cents") is None:
                text = "Does the deductible apply to this service? If so, what balance remains and which accumulator controls?"
        elif (terms.get("accumulator_evidence") or {}).get("category_oop"):
            text = "Do the reported category out-of-pocket balances apply to this procedure? Which limit controls?"
        elif terms.get("oop_remaining_cents") is None and terms.get("oop_annual_cents") is not None:
            text = "What amount remains under the applicable out-of-pocket limit for these charges?"
        if not text and (result.get("collection") or {}).get("basis") == "independent_component":
            if key == "cost_sharing" and terms.get("copay_cents") is None and terms.get("coinsurance_percent") is None:
                text = "Which copay or coinsurance applies at this office, and is it separate from the visit copay?"
            elif key == "out_of_pocket" and terms.get("oop_remaining_cents") is None:
                text = "Which out-of-pocket limit applies and what balance remains?"
        if text:
            questions.setdefault(text, []).append(row["code"])
    return [f"For {', '.join(dict.fromkeys(codes))}: {question}" for question, codes in questions.items()]


def guidance(result: dict, payer: dict, selected: list[dict], service_date: str,
             payload: dict | None = None, *, practice_id: str = "",
             secondary: dict | None = None, pos: str | None = None, medicare: dict | None = None) -> dict | None:
    collection = result.get("collection") or {}
    from app.insurance import prebooking_home_plan
    if prebooking_home_plan.research_pending(result):
        return None
    if _stedi_support_dependency(result):
        return None  # The unresolved rejection needs the clearinghouse, not a benefit estimate call.
    if (collection.get("amount_cents") is not None and collection.get("decision") not in {"deferred", "deposit", "partial"}
            or result.get("planning_provisional") and not collection.get("office_copay_rule")
            or ((result.get("patient_question") or result.get("offer_patient_card"))
                and result.get("recovery_reason") != "coverage_inactive")):
        return None
    missing = [key for key in dict.fromkeys([result.get("recovery_reason"),
                                           *(result.get("financial_gaps") or [])]) if key in _QUESTIONS]
    if "clinic_rate" in missing and not (result.get("estimate_status") == "conditional"
            and prebooking_knowledge.nmct_blue_cross_member_share(payer, practice_id, result.get("network_status"))
            and result.get("patient_max_cents") is not None):
        missing.remove("clinic_rate")
    if not missing:
        return None
    if set(missing) <= {"cost_sharing", "deductible", "out_of_pocket", "service_coverage", "payer_requirements"}:
        selected = _unresolved_services(result, selected)
        codes = {row["code"] for row in selected}
        result = {**result, "lines": [row for row in result.get("lines") or [] if row.get("code") in codes]}
    question_set = _QUESTIONS
    if result.get("original_medicare") or stedi_payers.original_medicare_route(payer):
        question_set = {**_QUESTIONS,
            "deductible": (f"What is the member's Part B deductible remaining on {service_date}, and does it apply to these covered services?",),
            "cost_sharing": (f"What Part B coinsurance or other applicable cost sharing applies on {service_date}? Have the financial terms for that benefit year been published?",)}
    question_impacts = {}
    def add_question(question: str, key: str) -> None:
        question_impacts[question] = _QUESTION_IMPACTS[key]
    for key in missing:
        for question in (_scoped_financial_questions(result, key) if question_set is _QUESTIONS else []) or question_set[key]:
            add_question(question, key)
    prebooking_home_plan.add_questions(result, question_impacts, _QUESTION_IMPACTS)
    rule = collection.get("office_copay_rule")
    if rule in {"shared_deductible_unknown", "unresolved"} and set(missing) <= {"deductible", "cost_sharing", "service_coverage"}:
        from app.insurance import cpt_rules
        office = next(row["code"] for row in selected if cpt_rules.service_definition(row["code"])["group"] == "visit")
        question_impacts.clear()
        if rule == "shared_deductible_unknown":
            add_question(f"Does the deductible apply to the specialist office visit (CPT {office}) when billed with same-day EMG/NCS? If so, what balance applies and is it charged before the daily copay?", "deductible")
        elif "service_coverage" in missing:
            add_question(f"Is CPT {office} covered in network at this office on the visit date? If covered, is there a separate specialist copay or deductible when billed with same-day EMG/NCS?", "service_coverage")
        else:
            add_question(f"For CPT {office}, does the specialist office copay apply separately from the same-day EMG/NCS copay? If so, what is the amount and does the deductible apply?", "cost_sharing")
    answer_scope = result.get("_payer_answer_scope") or {}
    if answer_scope and len(selected) == 1:
        fields = set(answer_scope.get("fields") or [])
        code = selected[0]["code"]
        new_questions = {
            "copay_cents": f"For CPT {code}: What fixed copay applies to this exact visit, including zero if none?",
            "coinsurance_basis_points": f"For CPT {code}: What coinsurance percentage applies, including zero if none?",
            "deductible_applies": f"For CPT {code}: Does the deductible apply to this service?",
        }
        for field, question in new_questions.items():
            if field in fields:
                add_question(question, "deductible" if field == "deductible_applies" else "cost_sharing")
        if answer_scope.get("sequence_allowed"):
            add_question("If both copay and coinsurance apply, does the payer apply the copay before or after deductible and coinsurance?", "cost_sharing")
    if payload and "cost_sharing" in missing:
        from app.insurance import visit_estimate
        codes = {row["code"] for row in selected}
        categories = {visit_estimate.service_type(code, {}) for code in codes}
        if any(visit_estimate.clinical_group(code) == "visit" for code in codes):
            categories.update({"98", "9", "96", "BY", "BZ"})
        replies = [payload, *(payload.get("_service_payloads") or {}).values(), *(payload.get("_procedure_payloads") or {}).values()]
        notes = {note.strip().upper() for reply in replies if isinstance(reply, dict) for row in _stedi_entries(reply)
                 if row.get("code") == "B" and (_procedure(row) in codes or not _procedure(row)
                     and set(row.get("serviceTypeCodes") or []) & categories)
                 for note in _benefit_notes([row.get("messages"), row.get("additionalInformation")])}
        if "AMOUNT VARIES BY PRACTITIONER" in notes:
            add_question("What exact copay within the reported minimum and maximum applies to the rendering practitioner's NPI on this service date?", "cost_sharing")
        if "AMOUNT VARIES BY LOCATION" in notes:
            add_question("What exact copay within the reported minimum and maximum applies to the clinic's billing TIN and service location?", "cost_sharing")
    if "service_coverage" in missing and "benefit limit" in str(result.get("collection_blocker") or "").casefold():
        add_question("For each planned CPT, does the reported benefit dollar or visit limit restrict the base covered service, "
                     "or only an additional allowance? If the limit is zero, does that mean no base coverage or no extra allowance? "
                     "Confirm the remaining applicable limit and resulting patient cost sharing.", "service_coverage")
    use_secondary = secondary and missing == ["secondary_coverage"] and result.get("coordination_status") in {
        "secondary_verified", "secondary_terms_verified", "secondary_eligibility_unconfirmed", "secondary_member_unconfirmed"}
    if use_secondary:
        payer, payload = secondary["payer"], secondary["payload"]
        result = {**result, "payer": payer.get("displayName"), "plan_name": None, "plan_type": None}
    entity = _benefits_contact(payload, service_date) if payload and (use_secondary or result.get("patient_registration")) else None
    ma, msp = (medicare or {}).get("medicare_advantage") or {}, (medicare or {}).get("medicare_secondary") or {}
    if "medicare_advantage_eligibility" in missing and ma.get("insurer"):
        name, phone = ma["insurer"], _phone(ma.get("phone"))
        source = (ma.get("phone_source") or "CMS HETS member-matched Medicare Advantage plan contact") if phone else None
    elif "secondary_coverage" in missing and (medicare or {}).get("hets_msp") and msp.get("primary_payer"):
        name, phone = msp["primary_payer"], _phone(msp.get("phone"))
        source = (msp.get("phone_source") or "CMS HETS member-matched primary-payer contact") if phone else None
        question_impacts.clear()
        if not msp.get("primary_order_corroborated"):
            add_question("Does your policy pay first for the planned services on this date?", "secondary_coverage")
        if msp.get("primary_network_status") in {None, "unknown"}:
            add_question("Is the rendering provider covered at this location for the applicable product?", "provider_network")
        add_question("What payments and member cost sharing should we expect after Medicare coordination?", "secondary_coverage")
        if msp["reason"] in {"liability", "workers_compensation"}:
            add_question("Does the claim's ongoing responsibility for medicals apply to these services?", "secondary_coverage")
    elif network_participation.is_nmct_practice(practice_id) and stedi_payers.original_medicare_route(payer):
        name, phone, source = ("Novitas Medicare Part B provider services", "1-855-252-8782",
            prebooking_knowledge.SOURCES["novitas_provider"])
    else:
        name, phone = entity or (result.get("payer") or payer.get("displayName"),
                                  payer_phone(payer, payload if use_secondary or result.get("patient_registration") else None))
        source = "Stedi 271 benefits contact" if entity else "Stedi payer directory or bound 271" if phone else None
        if not phone and not use_secondary and (phone := _phone((payload or {}).get("_prebooking_card_contact"))):
            source = "Bound current insurance card provider-services contact"
        if (not phone and network_participation.is_nmct_practice(practice_id)
                and str(payer.get("primaryPayerId") or payer.get("stediId") or "").upper() in {"14163", "EGASA"}
                and "wellcare" in str(payer.get("displayName") or "").casefold()):
            phone, source = "1-855-538-0454", prebooking_knowledge.SOURCES["wellcare_tx_medicare_provider"]
        if not phone:
            phone, source = _provider_directory(payer, result)
        if not phone and not use_secondary:
            contact = (payload or {}).get("_prebooking_provider_contact") or {}
            if contact.get("source") and (candidate := _phone(contact.get("phone"))):
                phone, source = candidate, contact["source"]
        if not phone and not use_secondary:
            research = (payload or {}).get("_prebooking_plan_research") or {}
            if research.get("status") == "rules_recovered" and (phone := _phone(research.get("member_services_phone"))):
                name = f"{name} member services"
                source = next((item["url"] for item in research.get("sources", [])
                               if item.get("url", "").startswith("https://www.cms.gov/")), None)
    if (missing == ["billing_protection"] and str((result.get("patient_address") or {}).get("state") or "").upper() == "TX"):
        name, phone, source = "Texas Medicaid Provider Services (TMHP)", "800-925-9126", "https://www.tmhp.com/contact"
        add_question("What is the member’s Texas Medicaid PCN, and was QMB or MQMB effective for this service date? Please provide the enrollment start and end dates.", "billing_protection")
    if (set(missing) & {"clinic_rate", "deductible", "out_of_pocket", "cost_sharing"} and payload and not entity
            and prebooking_knowledge.nmct_blue_cross_member_share(payer, practice_id, result.get("network_status"))
            and _bluecard_verifier(payload)):
        name, phone, source = ("BlueCard provider services", "1-800-676-2583",
            "https://www.bcbstx.com/provider/claims/claims-eligibility/bluecard")
    services = ", ".join(dict.fromkeys(
        f"{row['code']}" + (f" × {row['units']}" if row.get("units", 1) != 1 else "")
        + (" modifiers " + ", ".join(row["modifiers"]) if row.get("modifiers") else "")
        for row in selected if row.get("code"))) or "the planned services"
    setting = f" at POS {pos}" if pos else ""
    portal = (_provider_portal_handoff(payer, result, missing, practice_id, services, service_date, setting)
              if selected and not use_secondary and not entity else None)
    if portal and pos == "10" and portal["name"].startswith("Cigna"):
        add_question("For this visit with the patient at home, confirm the billing POS and modifier separately from the actual care setting. "
                     "Which product, provider network, virtual copay and remaining deductible apply?", "cost_sharing")
    return {"phone": phone, "name": name, "source": source if source and source.startswith("https://") else None,
            "contact_evidence": source, "missing_information": missing, "questions": list(question_impacts),
            "question_impacts": [{"question": question, "impact": impact} for question, impact in question_impacts.items()],
            **({"provider_portal": portal} if portal else {}),
            "script": (f"I’m calling from the clinic about {services} on {service_date}{setting}. "
                       "I can provide member and provider identifiers through your secure process. "
                       + " ".join(question_impacts) + " May I have a call reference number?")}


_LOCAL_ACTIONS = {
    "calculation_evidence": ("Open an estimation support case with the check ID.", "Calculator input or reconciliation failure"),
    "clinic_collection_policy": ("Route the approved estimate through the clinic’s claim-first billing workflow.", "Upfront collection policy for this payer and visit"),
    "payer_cost_estimator": ("Retrieve the payer’s required Explanation of Estimate from its provider cost estimator.", "Member-specific payer estimate and reference"),
    "clinic_rate": ("The clinic’s fee records need a matching rate for the unpriced service.", "Approved price, effective date, modifiers and units"),
    "clinic_cash_price": ("Ask the clinic pricing owner to confirm the approved cash price for the displayed services.", "Approved visit-date cash schedule entry"),
    "identity_conflict": ("Send the secure insurance-card request to the patient.", "Current card and the matching clinic chart"),
    "identity_not_found": ("Send a secure current insurance-card request to the patient.", "Exact member ID and date of birth in an authorized identity source"),
    "identity_source_unavailable": ("Restore access to the clinic identity sources or send the patient a secure card request.", "Exact member ID and date of birth in an authorized source"),
    "eligibility_disabled": ("Ask the clinic Stedi administrator to restore eligibility access.", "Clinic Stedi eligibility configuration"),
    "provider_access": ("Check the clinic’s Stedi enrollment for the rendering or billing provider.", "Eligible provider NPI and payer enrollment"),
    "provider_configuration": ("Verify the clinic provider and visit location in ClinicForce.", "Rendering NPI, billing NPI and place of service"),
    "payer_unavailable": ("Confirm that the payer’s Stedi endpoint is accepting transactions before retrying.", "Payer transaction connectivity"),
    "throttled": ("Wait for the payer gateway to accept another check.", "Stedi rate limit"),
    "request_rejected": ("Check the Stedi transaction diagnostics and correct gateway request details before retrying.", "Transaction request validation"),
    "uncertain_submission": ("Confirm the transaction status in Stedi before submitting another eligibility check.", "Whether Stedi accepted the original transaction"),
}


def _stedi_support_dependency(result: dict) -> bool:
    recovery = result.get("eligibility_recovery") or {}
    return (result.get("recovery_reason") in {"payer_route", "provider_access", "request_rejected"}
            and recovery.get("route") == "verified"
            and recovery.get("provider") in {"enrolled", "configured_no_enrollment_required", "enrollment_required"})


def _support_step(result: dict) -> dict:
    recovery = result.get("eligibility_recovery") or {}
    if recovery.get("provider") == "enrollment_required":
        question = "What action is required to complete the applicable provider enrollment for this eligibility route?"
    else:
        question = "Which request participant or route was rejected, and what verified field must change before resubmission?"
    check_ids = [value for value in result.get("check_ids") or [] if re.fullmatch(r"ec_[A-Za-z0-9-]{1,80}", str(value))]
    if check_ids:
        question += f" Review Stedi transaction {check_ids[-1]} through the secure portal."
    return {"why": "clearinghouse_dependency", "action": "Stedi Support (support@stedi.com) needs to resolve the rejection after the electronic payer and provider checks.",
            "value_to_check": question + " Do not include patient identifiers or protected health information in email."}


def next_steps(result: dict, payer_call: dict | None, *, uncertain: bool = False) -> list[dict]:
    keys = list(dict.fromkeys([*(result.get("financial_gaps") or []), result.get("recovery_reason")]))
    if uncertain:
        keys.insert(0, "uncertain_submission")
    support_needed = _stedi_support_dependency(result)
    steps = [{"why": key, "action": _LOCAL_ACTIONS[key][0], "value_to_check": _LOCAL_ACTIONS[key][1]}
             for key in dict.fromkeys(keys) if key in _LOCAL_ACTIONS
             and not (support_needed and key in {"payer_route", "provider_access", "request_rejected"})
             and not (key == "clinic_rate" and payer_call and key in (payer_call.get("missing_information") or []))]
    for step in steps:
        if step["why"] == "clinic_rate":
            codes = list(dict.fromkeys(row["code"] for row in result.get("lines") or []
                                       if row.get("code") and row.get("allowed_cents") is None))
            if codes:
                step["action"] = f"Clinic pricing needs a matching rate for CPT {', '.join(codes)}."
    if support_needed:
        steps.append(_support_step(result))
    if result.get("patient_question"):
        if result.get("recovery_reason") == "coverage_inactive":
            steps.append({"why": "coverage_inactive", "action": result["patient_question"], "value_to_check": "Current insurer and member ID for the planned visit date"})
        elif result.get("recovery_reason") in {"patient_identity", "dependent_identity", "identity_not_found",
                                               "identity_source_unavailable", "identity_conflict", "payer_identity_conflict", "payer_route"}:
            reason = result["recovery_reason"]
            steps = [step for step in steps if step["why"] != reason]
            steps.append({"why": reason, "action": result["patient_question"],
                          "value_to_check": "Missing patient or insurance information for the existing check"})
        else:
            steps.append({"why": "visit_scope", "action": result["patient_question"], "value_to_check": "Planned services"})
    elif result.get("offer_patient_card") and not any("identity" in item["why"] for item in steps):
        steps.append({"why": "patient_identity", "action": "Send the patient a secure current insurance-card request.",
                      "value_to_check": "Current patient name, subscriber details and member ID"})
    if payer_call and not payer_call["phone"]:
        steps.append({"why": "payer_contact", "action": "Use the provider-services contact printed on the current insurance card.",
                      "value_to_check": "Payer provider-services phone number"})
    if not steps and not payer_call:
        steps.append({"why": "collection_policy", "action": "Route the estimate to the clinic billing queue with the check ID.",
                      "value_to_check": result.get("collection_blocker") or (result.get("collection") or {}).get("reason") or "Applicable collection policy"})
    return steps
