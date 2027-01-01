"""Validate explicit document cost-sharing statements before using them in pricing.

A general brochure or a sentence missing the network, service or deductible
condition remains evidence for investigation, never a financial input.
"""
from __future__ import annotations

import re
from decimal import Decimal
from datetime import date, datetime

from app.insurance import commercial, cpt_rules
from app.insurance.provider_specialty import office_role
from app.insurance.stedi_benefits.diagnostic_scope import label_matches


def coverage_period_matches(cover: str, day: str) -> bool:
    periods = re.findall(r"(\d{1,2}/\d{1,2}/\d{4})\s*(?:-|–|through|to)\s*(\d{1,2}/\d{1,2}/\d{4})", cover)
    try:
        applicable = any(datetime.strptime(first, "%m/%d/%Y").date() <= date.fromisoformat(day)
                         <= datetime.strptime(last, "%m/%d/%Y").date() for first, last in periods)
    except ValueError:
        return False
    return applicable


def _bound(document: dict, product: dict, plan_identifier: str | None, day: str, payload: dict | None = None) -> bool:
    cover = str(document.get("cover") or "")
    key = commercial._key(cover)
    if day[:4] not in cover or not document.get("sha256"):
        return False
    if plan_identifier:
        return len(plan_identifier.split("-")) == 3 and commercial._key(plan_identifier) in key
    # Commercial benefit documents must establish a coverage period; a
    # publication year alone does not identify the member's benefit period.
    if not coverage_period_matches(cover, day):
        return False
    from app.insurance.prebooking_public_programs import binding
    if document.get("official_program") or document.get("official_catalog"):
        return bool(binding(document, product, day, payload))
    names = [name for name in product.get("names") or [] if len(commercial._key(name)) >= 5]
    identifiers = [str(product.get(field) or "") for field in ("group_number", "plan_number")]
    # Commercial products can use many employer-specific benefit designs.
    # Require an exact identifier on the document, as well as the product.
    return (len(names) == 1 and commercial._key(names[0]) in key
            and any(identifier and len(identifier) >= 4 and re.search(
                rf"(?<![A-Za-z0-9]){re.escape(identifier)}(?![A-Za-z0-9])", cover, re.I)
                for identifier in identifiers))


def _noncoverage_rule(statement: str, document: dict) -> dict | None:
    """Recognize explicit standard SBC office rows, without implied dollar values."""
    if "summary of benefits and coverage" not in str(document.get("cover") or "").casefold():
        return None
    if re.fullmatch(r"out-of-network specialist visit Not Covered", statement, re.I):
        category = "specialist_office"
    elif re.fullmatch(r"out-of-network primary care visit to treat an injury or illness Not Covered", statement, re.I):
        category = "primary_office"
    else:
        return None
    return {"kind": "service_noncoverage", "network": "out_of_network", "category": category}


def _explicit_rule(statement: str) -> dict | None:
    text = " ".join(statement.split())
    if re.search(r"\b(?:up to|maximum|minimum|except|unless|may|depending|varies|tier|prior to|before deductible|per year|per admission)\b", text, re.I):
        return None
    network = re.findall(r"\b(in[- ]network|out[- ]of[- ]network)\b", text, re.I)
    if len(network) != 1:
        return None
    waiver = bool(re.search(r"\b(?:deductible does not apply|deductible waived|not subject to (?:the )?deductible)\b", text, re.I))
    subject = bool(re.search(r"\b(?:after (?:the )?deductible|subject to (?:the )?deductible)\b", text, re.I)) and not waiver
    if waiver == subject:
        return None
    copays = re.findall(r"\$([\d,.]+)\s+(?:copay|copayment)\b", text, re.I) or re.findall(r"\b(?:copay|copayment)\s*:?\s*\$([\d,.]+)", text, re.I)
    coins = re.findall(r"\b(\d+(?:\.\d+)?)\s*%\s+coinsurance\b", text, re.I) or re.findall(r"\bcoinsurance\s*:?\s*(\d+(?:\.\d+)?)\s*%", text, re.I)
    count = len(copays) + len(coins)
    if (not 1 <= count <= 2 or len(copays) > 1 or len(coins) > 1
            or len(re.findall(r"\$\s*[\d,.]+|\b\d+(?:\.\d+)?\s*%", text)) != count):
        return None
    if count == 2 and (not re.search(r"\b(?:plus|in addition to)\b", text, re.I)
                       or re.search(r"\b(?:or|either|whichever)\b", text, re.I)):
        return None
    amount = commercial._stedi_cents(copays[0].replace(",", "")) if copays else 0
    percent = Decimal(coins[0]) if coins else Decimal(0)
    if amount is None or not 0 <= percent <= 100:
        return None
    period = "VISIT" if re.search(r"\bper visit\b", text, re.I) else "SERVICE" if re.search(r"\bper (?:service|procedure)\b", text, re.I) else ""
    if amount > 0 and not period:
        return None
    return {"network": "in_network" if network[0].lower().startswith("in") else "out_of_network",
            "copay_cents": amount, "coinsurance_percent": format(percent.normalize(), "f"),
            "deductible_applies": subject, "cost_share_sequence": "deductible_first", "period": period}


def _procedure_deductible(statement: str) -> dict | None:
    """A standalone applicability statement does not supply a copay, percentage or balance."""
    text = " ".join(statement.split()).rstrip(".")
    match = re.fullmatch(
        r"in[- ]network (?:office |POS 11 )?CPT (\d{5}) (?:is )?(subject to (?:the )?deductible|"
        r"not subject to (?:the )?deductible|deductible (?:applies|waived|does not apply))", text, re.I)
    if not match:
        return None
    phrase = match[2].lower()
    return {"kind": "deductible_applicability", "network": "in_network",
            "deductible_applies": "not" not in phrase and "waived" not in phrase}


def _diagnostic_rule(statement: str, code: str, pos: str | None) -> dict | None:
    """Require the actual diagnostic service and office setting, not a generic test example."""
    if pos != "11":
        return None
    match = re.fullmatch(r"in[- ]network (?:office|POS 11) (.+?) (?:is )?(?:subject to (?:the )?deductible|"
                         r"not subject to (?:the )?deductible|deductible (?:applies|waived|does not apply))",
                         " ".join(statement.split()).rstrip("."), re.I)
    if not match or not label_matches(match[1], code):
        return None
    return _procedure_deductible(statement.replace(match[1], "CPT " + code, 1))


def _family_rule(statement: str) -> dict | None:
    text = " ".join(statement.lower().split())
    network = re.findall(r"\b(in[- ]network|out[- ]of[- ]network)\b", text)
    if len(network) != 1 or re.search(r"\b(?:except|unless|may|depending|varies|tier|not)\b|\bnon[- ]?embedded individual\b", text):
        return None
    if not re.search(r"\ball covered medical services\b", text):
        return None
    patterns = (("deductible", "embedded", r"\bembedded individual deductible\b"),
                ("deductible", "aggregate", r"\b(?:aggregate|non[- ]?embedded) family deductible\b"),
                ("oop", "embedded", r"\bembedded individual out[- ]of[- ]pocket (?:maximum|limit)\b"),
                ("oop", "aggregate", r"\b(?:aggregate|non[- ]?embedded) family out[- ]of[- ]pocket (?:maximum|limit)\b"))
    matches = [(kind, mode) for kind, mode, pattern in patterns if re.search(pattern, text)]
    if len(matches) != 1:
        return None
    kind, mode = matches[0]
    return {"kind": "accumulator_scope", "accumulator": kind, "mode": mode,
            "network": "in_network" if network[0].startswith("in") else "out_of_network"}


def _matching_household_annual(payload: dict, kind: str, network: str, day: str, pos: str | None,
                               individual_cents: int, family_cents: int) -> list[str] | None:
    """Require the document's annual amounts to reconcile to the member's payer evidence."""
    from app.insurance.stedi_benefits.accumulator_evidence import LEVELS, IN_NETWORK, OUT_OF_NETWORK, balance
    from app.insurance.stedi_benefits.fields import _network_indicator, _procedure, _stedi_entries, coverage_kind
    from app.insurance.stedi_benefits.status import dated_rows

    indicator = IN_NETWORK if network == "in_network" else OUT_OF_NETWORK
    groups = {"individual": [], "family": []}
    candidates = []
    for row in _stedi_entries(payload):
        level = LEVELS.get(str(row.get("coverageLevelCode") or row.get("coverageLevel") or "").upper())
        positions = row.get("placesOfService") or []
        applicable_pos = not positions or bool(pos and any(
            str(place.get("code") or "") == pos for place in positions if isinstance(place, dict)))
        if (row.get("code") == ("C" if kind == "deductible" else "G") and level in groups
                and set(row.get("serviceTypeCodes") or []) == {"30"} and not _procedure(row)
                and _network_indicator(row) in indicator and applicable_pos
                and coverage_kind(row, payload) != "supplementary"):
            candidates.append(row)
    rows, invalid = dated_rows(payload, candidates, day)
    if invalid:
        return None
    for row in rows:
        groups[LEVELS[str(row.get("coverageLevelCode") or row.get("coverageLevel")).upper()]].append(row)
    family, individual = balance(groups["family"]), balance(groups["individual"])
    if (family.get("conflict") or individual.get("conflict") or family.get("annual_cents") != family_cents
            or individual.get("annual_cents") not in {None, individual_cents}):
        return None
    return list(filter(None, (family.get("annual_source_id"), individual.get("annual_source_id"))))


def _sbc_household_rules(document: dict, payload: dict, day: str, pos: str | None) -> list[dict]:
    """Read explicit household instructions from the standard SBC accumulator rows."""
    text = " ".join(str(document.get("first_page") or "").lower().split())
    text = re.sub(r"out-\s+of-pocket", "out-of-pocket", text)
    if "summary of benefits and coverage" not in text:
        return []
    sections = {
        "deductible": re.search(r"what is the overall deductible\? (.*?) are there services covered", text),
        "oop": re.search(r"what is the out-of-pocket limit for this plan\? (.*?) what is not included", text),
    }
    rules = []
    for kind, match in sections.items():
        if not match:
            continue
        section = match[1]
        if kind == "deductible":
            # The overall deductible rule must not override a distinct
            # service-specific deductible defined elsewhere in the same plan.
            if not re.search(r"are there other deductibles for specific services\? no[.]", text):
                continue
            aggregate = r"\b(?:the )?(?:overall )?family deductible must be met before (?:the )?plan begins to pay\b"
            embedded = r"\beach family member (?:must|has to) meet (?:their|his or her) own (?:individual )?deductible\b[^.]*?\buntil\b[^.]*?\boverall family deductible\b"
        else:
            aggregate = r"\b(?:the )?(?:overall )?family out-of-pocket limit must be met before (?:the )?plan pays all\b"
            embedded = r"\b(?:they have to|each family member must) meet (?:their|his or her) own (?:individual )?out-of-pocket limits? until (?:the )?overall family out-of-pocket limit has been met\b"
        modes = [mode for mode, pattern in (("aggregate", aggregate), ("embedded", embedded)) if re.search(pattern, section)]
        if len(modes) != 1:
            continue
        amount_pattern = r"\b(in-network|out-of-network):\s*\$([\d,]+(?:\.\d{2})?)\s+individual\s*/\s*\$([\d,]+(?:\.\d{2})?)\s+family\b"
        for label, individual, family in re.findall(amount_pattern, section):
            network = "in_network" if label == "in-network" else "out_of_network"
            individual_cents, family_cents = (commercial._stedi_cents(value.replace(",", "")) for value in (individual, family))
            if individual_cents is None or family_cents is None:
                continue
            sources = _matching_household_annual(payload, kind, network, day, pos, individual_cents, family_cents)
            if sources:
                rules.append({"kind": "accumulator_scope", "accumulator": kind, "mode": modes[0],
                              "network": network, "annual_evidence_ids": sources})
    return rules


def candidates(documents: dict, payload: dict, plan_id: str | None, day: str, lines: list[dict],
               provider: dict, pos: str | None, *, product: dict | None = None) -> dict:
    product = product or commercial.plan_details(payload)
    role = office_role(provider.get("roles") or [])
    rules = {}
    for handle, document in documents.items():
        if document.get("status") != "read" or not _bound(document, product, plan_id, day, payload):
            continue
        from app.insurance.prebooking_public_programs import binding
        proof = binding(document, product, day, payload) or {}
        for rule in _sbc_household_rules(document, payload, day, pos):
            source = {"sha256": document["sha256"], "url": document.get("url"), "page": 1,
                      "document_handle": handle, **proof}
            for line in lines:
                code = line["code"]
                rules[f"rule_{len(rules)}"] = {**rule, "code": code, "category": code, "pos": pos,
                                              "year": day[:4], "sources": [source]}
        for passage in document.get("passages") or []:
            # Individual sentences or table rows must establish all relevant
            # conditions together. Never combine terms from separate rows.
            for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z])|\s*\|\s*", passage.get("text") or ""):
                statement_rule = (_noncoverage_rule(sentence, document) or _explicit_rule(sentence)
                        or _procedure_deductible(sentence) or _family_rule(sentence))
                for line in lines:
                    code = line["code"]
                    diagnostic = _diagnostic_rule(sentence, code, pos) if not statement_rule else None
                    rule = statement_rule or diagnostic
                    if not rule:
                        continue
                    if rule.get("kind") == "service_noncoverage":
                        if (pos != "11" or cpt_rules.service_definition(code)["group"] != "visit"
                                or rule["category"] != {"specialist": "specialist_office", "primary_care": "primary_office"}.get(role)):
                            continue
                        category = rule["category"]
                    elif rule.get("kind") == "accumulator_scope":
                        category = code
                    elif diagnostic or re.search(rf"\bCPT\s+{re.escape(code)}\b", sentence, re.I):
                        category = code
                    elif (pos == "11" and role == "specialist" and cpt_rules.service_definition(code)["group"] == "visit"
                          and re.search(r"\bspecialist (?:office )?(?:visit|consultation)s?\b", sentence, re.I)):
                        category = "specialist_office"
                    elif (pos == "11" and role == "primary_care" and cpt_rules.service_definition(code)["group"] == "visit"
                          and re.search(r"\bprimary care (?:office )?(?:visit|consultation)s?\b", sentence, re.I)):
                        category = "primary_office"
                    else:
                        continue
                    if rule.get("kind") == "deductible_applicability" and (pos != "11" or not re.search(
                            r"\b(?:office|POS 11)\b", sentence, re.I)):
                        continue
                    remote = bool(re.search(r"\b(?:virtual|telehealth)\b", sentence, re.I))
                    if pos in {"02", "10"}:
                        # Home versus non-home telehealth must be explicit.
                        if not remote or not re.search(rf"\bPOS\s+{pos}\b", sentence, re.I):
                            continue
                    elif pos != "11" or remote or re.search(r"\b(?:hospital|facility|urgent care)\b", sentence, re.I):
                        continue
                    source = {"sha256": document["sha256"], "url": document.get("url"),
                              "page": passage.get("page"), "document_handle": handle, **proof}
                    key = f"rule_{len(rules)}"
                    if rule.get("kind") == "service_noncoverage":
                        variant_pages = passage.get("variant_pages") or {}
                        if proof.get("variant_sources"):
                            source["variant_sources"] = [{**item, "page": variant_pages.get(item["url"])}
                                                         for item in proof["variant_sources"]]
                        from app.insurance.prebooking_public_programs import PROGRAMS
                        program = PROGRAMS.get(document.get("official_program")) or {}
                        identified = document.get("identified_product") or program.get("name") or next(iter(product.get("names") or []), None)
                        rule = {**rule, "identified_product": identified}
                    rules[key] = {**rule, "code": code, "category": category, "pos": pos,
                                  "year": day[:4], "sources": [source]}
    return rules
