"""Patient-bound plan discovery for prospective financial recovery."""
from __future__ import annotations

import csv
import hashlib
import io
import re
from zipfile import BadZipFile, ZipFile

import httpx

from fastapi.concurrency import run_in_threadpool

from app.insurance import commercial, identity, prebooking_ecw, network_participation


def cms_plan_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"([HRS]\d{4})[- ]?(\d{3})(?:[- ](\d{3}))?", value.strip(), re.I)
    return f"{match[1].upper()}-{match[2]}" + (f"-{match[3]}" if match[3] else "") if match else None



def reconcile_identifiers(values: set[str]) -> dict:
    explicit = {value for value in values if len(value.split("-")) == 3}
    candidates = explicit | {value for value in values if len(value.split("-")) == 2
                              and not any(item.startswith(value + "-") for item in explicit)}
    return {"cms_plan_id": next(iter(candidates)) if len(candidates) == 1 else None,
            "conflict": len(candidates) > 1}

def single_active_medical_scope(payload: dict, day: str) -> bool:
    """Separate a single dated structured medical plan from its display labels."""
    from app.insurance.stedi_benefits.fields import _stedi_entries, coverage_kind
    from app.insurance.stedi_benefits.status import dated_rows

    if len(payload.get("plans") or []) != 1 or not day:
        return False
    rows = [row for row in _stedi_entries(payload) if row.get("plan_index") == 0
            and row.get("code") == "status" and "30" in (row.get("serviceTypeCodes") or [])
            and coverage_kind(row, payload) != "supplementary"]
    dated, invalid = dated_rows(payload, rows, day)
    statuses = {str(row.get("status") or "").upper() for row in dated}
    return not invalid and bool(statuses) and statuses <= {"ACTIVE", "ACTIVE_COVERAGE"}


def from_payer(payload: dict) -> dict:
    product = commercial.plan_details(payload)
    candidates = {identifier for value in [product.get("plan_number"), *(product.get("names") or [])]
                  for match in re.finditer(r"\b[HRS]\d{4}[- ]?\d{3}(?:[- ]\d{3})?\b", str(value or ""), re.I)
                  if (identifier := cms_plan_id(match.group()))}
    return {**reconcile_identifiers(candidates), "source": "stedi"}


def discovery_relevant(payload: dict, estimate: dict, gaps: set[str]) -> bool:
    """Card/CMS plan research must address a material unresolved plan fact."""
    from app.insurance.prebooking_cash import public_program_reported
    terms = [row.get("benefits") or {} for row in estimate.get("lines") or []]
    no_cost_share = bool(terms) and all(row.get("copay_cents") is None and row.get("coinsurance_percent") is None for row in terms)
    return (not estimate.get("plan_name") or estimate.get("network_status") not in {"in_network", "out_of_network"}
            or no_cost_share
            or bool(gaps & {"plan_product", "provider_network", "network_tier", "billing_protection", "secondary_coverage"})
            or public_program_reported(payload, commercial.plan_details(payload)))


def from_coverage(policy: dict) -> dict:
    identifiers = {identifier for row in policy.get("plan_classes") or []
                   if row.get("type") == "plan" or isinstance(row.get("type"), list) and "plan" in row["type"]
                   for value in (row.get("name"), row.get("value"))
                   if (identifier := cms_plan_id(value))}
    return {**reconcile_identifiers(identifiers), "source": "ecw_coverage"}


def _profile_caps(estimate: dict) -> tuple[int, int] | None:
    """Use medical individual calendar caps; never mix separate OON accumulators."""
    signatures = set()
    # The public line projection omits active/date/source flags. Use the
    # exact calculator rows from this request's private pricing scope.
    priced = (estimate.get("_pricing_scope") or {}).get("priced_rows") or {}
    lines = list(priced.values()) if priced else estimate.get("lines") or []
    if len(lines) != len(estimate.get("lines") or []):
        return None
    for line in lines:
        terms = line.get("benefits") or {}
        if (terms.get("active") is not True or terms.get("service_date_matches") is False
                or terms.get("coverage_status_conflict") or terms.get("source_errors")):
            return None
        oop = (terms.get("accumulator_evidence") or {}).get("oop") or {}
        individual = (oop.get("in_network") or {}).get("individual") or {}
        shared = (oop.get("out_of_network") or {}).get("individual") or {}
        if (individual.get("conflict") or shared.get("conflict")
                or individual.get("network_scope") != "tier" or shared.get("network_scope") != "shared_tiers"
                or individual.get("annual_period") != "calendar_year" or not individual.get("annual_source_id")):
            return None
        amounts = [individual.get(key) for key in ("annual_cents", "accumulated_cents", "remaining_cents")]
        used, remaining = shared.get("accumulated_cents"), shared.get("remaining_cents")
        if (any(type(value) is not int or value < 0 for value in [*amounts, used, remaining])
                or amounts[0] <= 0 or amounts[0] != amounts[1] + amounts[2]
                or len(set(shared.get("evidence_ids") or [])) < 2
                or used < amounts[1] or used + remaining < amounts[0]):
            return None
        combined = used + remaining
        if shared.get("annual_cents") not in {None, combined} or shared.get("annual_period") not in {None, "calendar_year"}:
            return None
        signatures.add((amounts[0], combined))
    return next(iter(signatures)) if len(signatures) == 1 else None


def _profile_name(name: str) -> str:
    # Strip only the official CMS identifier and ordinary PPO designation.
    # Preserve marketing names, SNP and employer-product qualifiers.
    name = re.sub(r"\b[HRS]\d{4}[- ]?\d{3}(?:[- ]\d{3})?\b", "", name, flags=re.I)
    name = re.sub(r"\s*\((?:Regional\s+)?PPO\)\s*$", "", name, flags=re.I)
    return commercial._key(name)


def _medical_caps(payload: dict, day: str) -> tuple[int, int] | None:
    """Independently bind the fingerprint to general medical rows in the 271."""
    from app.insurance.stedi_benefits.accumulator_evidence import IN_NETWORK, SHARED, balance
    from app.insurance.stedi_benefits.fields import _network_indicator, _procedure, _stedi_entries, oop_plan_association
    from app.insurance.stedi_benefits.status import dated_rows

    rows = [row for row in _stedi_entries(payload) if row.get("code") == "G"
            and set(row.get("serviceTypeCodes") or []) == {"30"} and not _procedure(row)
            and str(row.get("coverageLevelCode") or row.get("coverageLevel") or "").upper() in {"IND", "INDIVIDUAL"}
            and oop_plan_association(row, payload) == "medical"]
    rows, invalid_dates = dated_rows(payload, rows, day)
    if invalid_dates:
        return None
    individual, shared = (balance([row for row in rows if _network_indicator(row) in network])
                          for network in (IN_NETWORK, SHARED))
    if (individual.get("conflict") or shared.get("conflict") or individual.get("annual_period") != "calendar_year"
            or shared.get("annual_period") not in {None, "calendar_year"}):
        return None
    annual, used, remaining = individual.get("annual_cents"), shared.get("accumulated_cents"), shared.get("remaining_cents")
    if any(type(value) is not int or value < 0 for value in (annual, used, remaining)):
        return None
    return annual, used + remaining


def profile_rules(payload: dict, estimate: dict, payer: dict, day: str) -> dict:
    """Recover only the financial rules shared by every matching published MA PPO segment.

    This is a product-profile match, not proof of the member's exact enrollment.
    The current payer's named medical product and independently scoped caps must
    match the complete official catalog for the service calendar year.
    """
    from app.insurance import prebooking_public_plans as public
    from app.logs.collection_audit import collection_event

    def unresolved(reason):
        collection_event("prebooking_plan_profile", stage="financial_evidence", source="public_cms_profile",
                         outcome="rejected", reason_code=reason)
        return {"status": "plan_profile_unresolved"}

    product = commercial.plan_details(payload)
    names = product.get("names") or []
    caps = _profile_caps(estimate)
    publisher = public._publisher(payer.get("displayName") or "")
    if (not publisher or len(names) != 1 or not product.get("medicare_ppo_evidence")
            or product.get("medicare_hmo_evidence") or not re.fullmatch(r"20[2-4]\d-\d{2}-\d{2}", day)):
        return unresolved("named_medical_ppo_unconfirmed")
    if not caps or _medical_caps(payload, day) != caps:
        return unresolved("current_general_individual_caps_unconfirmed")
    family = _profile_name(names[0])
    if not family or family in {"ppo", "medicare", "medicareppo", commercial._key(payer["displayName"])}:
        return unresolved("public_marketing_product_unconfirmed")
    url = public.CMS_ROOT.format(year=day[:4])
    try:
        content = public._download(url, ("cms.gov",))
        with ZipFile(io.BytesIO(content)) as archive:
            def rows(filename):
                if archive.getinfo(filename).file_size > 40_000_000:
                    raise ValueError("CMS section exceeds retrieval limit")
                with archive.open(filename) as stream:
                    return list(csv.DictReader(io.TextIOWrapper(stream, encoding="latin1"), delimiter="\t"))

            def identifier(row):
                return cms_plan_id(f"{row['pbp_a_hnumber']}-{row['pbp_a_plan_identifier']}-{row['segment_id'].zfill(3)}")

            products = [row for row in rows("pbp_Section_A.txt")
                        if row.get("pbp_a_plan_type") in {"04", "31"}
                        and public._publisher(row.get("pbp_a_org_marketing_name") or "") == publisher
                        and _profile_name(row.get("pbp_a_plan_name") or "") == family]
            annual = {}
            for row in rows("pbp_Section_D.txt"):
                annual.setdefault(identifier(row), []).append(row)
            candidates = []
            for row in products:
                candidate = identifier(row)
                matches = annual.get(candidate) or []
                if not candidate or len(matches) != 1:
                    return unresolved("cms_candidate_period_incomplete")
                cap_row = matches[0]
                values = tuple(public._money(cap_row.get(key)) for key in ("pbp_d_out_pocket_amt", "pbp_d_comb_max_enr_amt"))
                # A missing annual cap cannot exclude a plausible enrollment.
                if None in values:
                    return unresolved("cms_candidate_caps_incomplete")
                if values == caps:
                    candidates.append(candidate)
    except (ValueError, KeyError, OSError, BadZipFile, httpx.HTTPError):
        return unresolved("cms_catalog_unavailable")
    candidates = sorted(set(candidates))
    if not 1 <= len(candidates) <= 4:
        return unresolved("cms_candidate_scope_unresolved")
    from app.insurance import cpt_rules
    lines = estimate.get("lines") or []
    topic = "specialist_office" if lines and all(
        cpt_rules.service_definition(line["code"])["group"] == "visit" for line in lines) else "all"
    results = [public.research(candidate, day[:4], payer["displayName"], topic, payer) for candidate in candidates]
    if any(result.get("status") != "rules_recovered" or result.get("plan_id") != candidate
           or result.get("year") != day[:4] for candidate, result in zip(candidates, results)):
        return unresolved("cms_candidate_rule_unavailable")
    common = {field: {category: rule for category, rule in (results[0].get(field) or {}).items()
                      if all((result.get(field) or {}).get(category) == rule for result in results[1:])}
              for field in ("rules", "oon_rules")}
    if not any(common.values()):
        return unresolved("cms_candidate_rule_disagreement")
    deductibles = {result.get("annual_deductible_cents") for result in results}
    collection_event("prebooking_plan_profile", stage="financial_evidence", source="public_cms_profile",
                     outcome="matched", count=len(candidates), reason_code="candidate_rule_consensus")
    return {"status": "rules_recovered", "year": day[:4], **common,
            "candidate_plan_ids": candidates, "identification_basis": "published_product_profile_consensus",
            "annual_deductible_cents": next(iter(deductibles)) if len(deductibles) == 1 else None,
            "sources": [{"url": url, "sha256": hashlib.sha256(content).hexdigest(),
                         "year": day[:4], "section": "PBP Section A/D matching medical product and both individual caps"},
                        *(source for result in results for source in result.get("sources") or [])]}


def profile_conflicts(payload: dict, found: dict) -> bool:
    candidates = (payload.get("_prebooking_plan_research") or {}).get("candidate_plan_ids") or []
    identifier = found.get("cms_plan_id")
    return bool(candidates and (found.get("conflict") or identifier and not any(
        candidate == identifier or candidate.startswith(identifier + "-") for candidate in candidates)))


def reconcile_profile_and_card(payload: dict, found: dict, diagnostics: dict) -> tuple[dict, bool]:
    """Discard inferred rules when later exact plan evidence conflicts."""
    conflict = profile_conflicts(payload, found)
    if not conflict and not found.get("card_financial_conflict"):
        return payload, False
    candidate = dict(payload)
    if conflict:
        candidate.pop("_prebooking_plan_research", None)
        diagnostics.pop("plan_research", None)
    if found.get("card_financial_conflict"):
        candidate["_prebooking_card_financial_conflict"] = True
        previous = candidate.pop("_prebooking_card_specialist_copay_cents", None)
        copay = found.get("bound_specialist_copay_cents")
        if (not conflict and type(copay) is int and
                (not payload.get("_prebooking_card_financial_conflict") or previous == copay)):
            candidate["_prebooking_card_specialist_copay_cents"] = copay
    return candidate, conflict


def corroborated_specialist_card(payload: dict | None, copay: int) -> dict | None:
    """Clear the printed-terms hold only for this corroborated specialist copay."""
    if payload and payload.get("_prebooking_card_specialist_copay_cents") == copay:
        return {**payload, "_prebooking_card_financial_conflict": False}
    return payload


def _bound_card(card: dict, details: dict, payer: dict) -> dict:
    fields = card.get("fields") or {}
    name = str(fields.get("member_name") or "")
    if "," in name:
        last, first = name.split(",", 1)
        name = f"{first.strip()} {last.strip()}"
    expected = f"{details.get('given_name', '')} {details.get('family_name', '')}"
    member_match = identity.normalized(fields.get("member_id")) == identity.normalized(details["member_id"])
    name_match = identity.normalized(name) == identity.normalized(expected)
    payer_match = prebooking_ecw.matches_payer(fields.get("payer") or "", payer)
    dob_match = not fields.get("birth_date") or identity.birth_date(fields["birth_date"]) == details["birth_date"]
    financial_conflict = _card_financial_conflict(fields, member_match, name_match, payer_match, dob_match)
    if (card.get("reference_only") or identity.normalized(name) != identity.normalized(expected)
            or not member_match or not payer_match or not dob_match):
        return {"status": "card_binding_failed", "card_financial_conflict": financial_conflict}
    identifier = cms_plan_id(fields.get("cms_plan_id"))
    specialist = re.fullmatch(r"\$?\s*(\d{1,4})(?:\.(\d{2}))?", str(fields.get("specialist_copay") or "").strip())
    result = {"status": "matched" if identifier else "card_plan_identifier_missing",
              "cms_plan_id": identifier, "source": card.get("source") or "card",
              "card_financial_conflict": financial_conflict}
    if fields.get("medical_network") == "BlueCard PPO":
        result["bound_bluecard_ppo"] = True
    if specialist and not any(fields.get(key) for key in ("coinsurance", "deductible")):
        result["bound_specialist_copay_cents"] = int(specialist[1]) * 100 + int(specialist[2] or 0)
    return result


def _card_financial_conflict(fields: dict, member: bool, name: bool, payer: bool, dob: bool) -> bool:
    """A known card cost-share or explicit identity conflict precludes unknown-terms advance.

    Missing OCR fields are not a contradiction. This flag is deliberately
    separate from eligibility, product identity and authorized collection.
    """
    printed_financial = any(fields.get(key) is not None and re.search(r"\d", str(fields[key]))
                            for key in ("specialist_copay", "office_visit_copay_pair", "copay", "coinsurance", "deductible"))
    return bool((member and payer and (printed_financial or not dob or fields.get("member_name") and not name))
                or name and payer and fields.get("member_id") and not member
                or name and member and fields.get("payer") and not payer)


def _name_visible(text: str, details: dict) -> bool:
    given = re.escape(str(details.get("given_name") or "").strip())
    family = re.escape(str(details.get("family_name") or "").strip())
    if not given or not family:
        return False
    pattern = rf"(?<![A-Za-z])(?:{given}(?:\s+[A-Za-z.'-]+){{0,2}}\s+{family}|{family}\s*,?\s+{given})(?![A-Za-z])"
    return bool(re.search(pattern, text, re.I))


def _visible_plan(contents: list[bytes], details: dict, payer: dict) -> dict:
    """Use independent visible-page OCR layouts and exact card-token binding."""
    from app.insurance import golden, v1_sources
    from app.logs.collection_audit import collection_event

    member = identity.normalized(details["member_id"])
    if not member or not member.isascii():
        return {"status": "card_member_unbound"}
    member_pattern = r"(?<![A-Za-z0-9])" + r"[\s-]*".join(map(re.escape, member)) + r"(?![A-Za-z0-9])"
    payer_labels = {identity.normalized(value) for value in
                    [payer.get("displayName") or "", *(payer.get("names") or [])]
                    if isinstance(value, str) and len(identity.normalized(value)) >= 4}
    verified = []
    phones = []
    financial_conflict = False
    for mode in ("6", "11", "3"):
        if len(verified) == 2:
            break
        try:
            pages = [page for content in contents for page in v1_sources.read_pages(
                content, 2, local_ocr_mode=mode, high_resolution_card=True)]
        except (golden.GoldenCaseError, golden.OCRServiceError):
            continue
        text = "\n".join(value for _, value in pages)
        fields, _ = v1_sources.card_fields(pages)
        member_match = bool(re.search(member_pattern, text, re.I))
        name_match = _name_visible(text, details) or identity.normalized(fields.get("member_name")) == identity.normalized(
            f"{details.get('given_name')} {details.get('family_name')}")
        payer_match = any(label in identity.normalized(text) for label in payer_labels)
        dob_match = not fields.get("birth_date") or identity.birth_date(fields["birth_date"]) == details["birth_date"]
        financial_conflict |= _card_financial_conflict(fields, member_match, name_match, payer_match, dob_match)
        possible = {identifier for match in re.finditer(r"\b[HRS]\d{4}[- ]?\d{3}(?:[- ]\d{3})?\b", text, re.I)
                    if (identifier := cms_plan_id(match.group())) and identity.normalized(match.group()) != member
                    and identity.normalized(match.group()) != identity.normalized(fields.get("group_number"))}
        outcome = ("member_not_matched" if not member_match else "name_not_matched" if not name_match else
                   "payer_not_matched" if not payer_match else "birth_date_mismatch" if not dob_match else
                   "plan_identifier_ambiguous" if len(possible) != 1 else "matched")
        collection_event("prebooking_card_plan_ocr", stage="financial_evidence", outcome=outcome,
                         count=len(possible))
        if member_match and name_match and payer_match and dob_match and possible:
            verified.append(possible)
            phones.append(fields.get("provider_service_phone"))
    # Both independently patient-bound OCR layouts must contain the same
    # unique identifier. A spurious additional OCR candidate does not erase
    # the corroborated printed plan identifier.
    agreed = verified[0] & verified[1] if len(verified) == 2 else set()
    if len(agreed) == 1:
        return {"status": "matched", "cms_plan_id": next(iter(agreed)), "source": "ecw_card_visible",
                "provider_phone": phones[0] if len(phones) == 2 and phones[0] and phones[0] == phones[1] else None,
                "card_financial_conflict": financial_conflict}
    return {"status": "card_visible_plan_unverified", "card_financial_conflict": financial_conflict}


async def from_card(practice_id: str, details: dict, payer: dict, service_date: str, registered: dict | None = None) -> dict:
    """Read alternate exact-chart card sources when the first lacks the plan."""
    from app.api.routers.commercial_flow import commercial_previsit_card_hints
    from app.insurance import ecw_backend
    from app.insurance.ecw.ecw_card_packets import inspect_card_in_worker

    found = {"status": "card_not_found"}
    if network_participation.is_nmct_practice(practice_id):
        policy = registered if (registered and registered.get("source") and identity.normalized(registered.get("member_id")) == identity.normalized(details["member_id"])) else await prebooking_ecw._demographic_policy(details, None, service_date)
        chart = ((policy or {}).get("source") or {}).get("_patient_id")
        if chart and identity.normalized((policy or {}).get("member_id")) == identity.normalized(details["member_id"]):
            cards = commercial_previsit_card_hints._latest_ecw_card_set(
                await ecw_backend.insurance_cards(chart, include_bytes=True))
            contents = [item.get("_content") for item in cards]
            if 1 <= len(contents) <= 2 and all(isinstance(content, bytes) and len(content) <= 10_000_000 for content in contents):
                found = await inspect_card_in_worker(_visible_plan, contents, details, payer)
                if found.get("cms_plan_id") or found.get("card_financial_conflict"):
                    return {**found, "policy": policy}
                found = {**found, "policy": policy}
            else:
                found = {"status": "card_unreadable_or_not_unique", "policy": policy}
    patient = await run_in_threadpool(prebooking_ecw._linked_patient, practice_id, details, None, True)
    if patient and patient.get("id"):
        card = await commercial_previsit_card_hints._read_card_hints(
            {"practice_id": practice_id, "patient_id": patient["id"]}, patient.get("ecw_patient_id"), find_plan_id=True)
        if card.get("status") == "read":
            alternate = _bound_card(card, details, payer)
            if alternate.get("cms_plan_id") or alternate.get("card_financial_conflict"):
                return alternate
    return found


def _bluecard_network_on_bound_page(text: str, details: dict, payer: dict, home: dict) -> bool:
    """Read the exact printed network label and identity from one current card page."""
    from app.insurance import stedi_payers, v1_sources

    member = identity.normalized(details.get("member_id"))
    if not member or not member.isascii() or not _name_visible(text, details):
        return False
    member_pattern = r"(?<![A-Za-z0-9])" + r"[\s-]*".join(map(re.escape, member)) + r"(?![A-Za-z0-9])"
    if not re.search(member_pattern, text, re.I):
        return False
    if not re.search(r"\bMedical\s+Network\s*[:\-]?\s*Blue\s*Card\s+PPO\b", text, re.I):
        return False
    fields, _ = v1_sources.card_fields([(1, text)])
    printed_payer = fields.get("payer")
    return (not fields.get("birth_date") or identity.birth_date(fields["birth_date"]) == details.get("birth_date")) and (
        not printed_payer or prebooking_ecw.matches_payer(printed_payer, payer)
        or stedi_payers._same_name(printed_payer, home.get("name") or "", []))


async def corroborate_bluecard_network(practice_id: str, details: dict, payer: dict, payload: dict,
                                        day: str, registered: dict | None, lines: list[dict], *, portal: bool,
                                        context: dict | None = None, provider: dict | None = None) -> dict:
    """Resolve a missing BlueCard product type from a verified current card, after active eligibility."""
    import asyncio
    from app.api.routers.commercial_flow import commercial_previsit_card_hints
    from app.insurance.ecw.ecw_card_packets import inspect_card_in_worker
    from app.insurance import ecw_backend, prebooking, prebooking_bootstrap, prebooking_card_evidence, prebooking_evidence, prebooking_requirements, prebooking_runtime, v1_sources
    from app.logs.collection_audit import collection_event
    from psycopg import Error as DatabaseError

    home = commercial.plan_details(payload).get("verification_payer") or {}
    if (portal or day < prebooking_bootstrap.today() or not network_participation.is_nmct_practice(practice_id) or not home.get("evidence_path")
            or prebooking.plan_type(payload) or not prebooking_requirements.route_contains(payer, "84980")
            or not lines or any(not row.get("code", "").startswith("992") for row in lines)
            or not prebooking.matches_identity(payload, details)
            or prebooking.evaluate(payload, details, day)["status"] != "active_today"):
        return payload

    execution = prebooking_runtime.current.get()
    saved = execution.checkpoint if execution and execution.job_id else {}
    prior = (saved.get("evidence") or {}).get("_prebooking_card_bluecard_ppo")
    if provider and context and prior in {"ecw_card_visible", "ecw_card_cache", "uploaded_card"}:
        binding = prebooking_evidence.checkpoint_binding(practice_id, details, context, payer, provider, day, lines, payload)
        if all(saved.get(key) == value for key, value in binding.items()):
            collection_event("prebooking_card_network", stage="financial_evidence", source=prior,
                             outcome="bluecard_ppo_checkpoint_reused")
            return {**payload, "_prebooking_card_bluecard_ppo": prior}

    def inspect(contents):
        return any(_bluecard_network_on_bound_page(text, details, payer, home)
                   for content in contents for _, text in v1_sources.read_pages(content, 2, high_resolution_card=True))

    async def cached_card(chart):
        contents = await run_in_threadpool(prebooking_card_evidence.cached_ecw_card_bytes, practice_id, chart)
        return bool(contents and await inspect_card_in_worker(inspect, contents))

    async def current_card():
        try:
            patient = await run_in_threadpool(prebooking_ecw._linked_patient, practice_id, details, None, True)
        except (DatabaseError, RuntimeError, ValueError, TypeError):
            patient = None
        linked_chart = (patient or {}).get("ecw_patient_id")
        if linked_chart and await cached_card(linked_chart):
            return "ecw_card_cache"
        try:
            policy = registered if registered and registered.get("service_date") == day else None
            if not policy and not linked_chart and ecw_backend.configured():
                policy = await asyncio.wait_for(prebooking_ecw._demographic_policy(details, None, day), timeout=6)
            chart = ((policy or {}).get("source") or {}).get("_patient_id")
            if not policy:
                chart = linked_chart
            if chart and (not policy or identity.normalized(policy.get("member_id")) == identity.normalized(details.get("member_id"))):
                if chart != linked_chart and await cached_card(chart):
                    return "ecw_card_cache"
                cards = commercial_previsit_card_hints._latest_ecw_card_set(await ecw_backend.insurance_cards(chart, include_bytes=True))
                contents = [item.get("_content") for item in cards]
                if 1 <= len(contents) <= 2 and all(isinstance(content, bytes) and len(content) <= 10_000_000 for content in contents):
                    if await inspect_card_in_worker(inspect, contents):
                        return "ecw_card_visible"
        except (DatabaseError, httpx.HTTPError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, TimeoutError):
            pass
        # Existing uploaded OCR evidence remains useful without an eCW chart.
        if patient and patient.get("id"):
            card = await commercial_previsit_card_hints._read_card_hints(
                {"practice_id": practice_id, "patient_id": patient["id"]}, patient.get("ecw_patient_id"))
            if card.get("status") == "read" and _bound_card(card, details, payer).get("bound_bluecard_ppo"):
                return "uploaded_card"
        return None

    try:
        proof = await prebooking_runtime.required("discover_plan_identity", lambda: asyncio.wait_for(current_card(), timeout=45))
    except (DatabaseError, httpx.HTTPError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, TimeoutError):
        proof = None
    collection_event("prebooking_card_network", stage="financial_evidence", source=proof or "current_card",
                     outcome="bluecard_ppo_verified" if proof else "unavailable")
    return {**payload, "_prebooking_card_bluecard_ppo": proof} if proof else payload
