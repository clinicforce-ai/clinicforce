"""Officially identified public benefit plans and their benefit documents."""

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from app.insurance import commercial, identity, prebooking_requirements


PROGRAMS = {
    "bcbstx_trs_care_standard_2026": {
        "payer_id": "84980", "group": "485000", "prefix": "T3X",
        "start": "2026-01-01", "end": "2026-12-31",
        "name": "TRS Care Standard Plan",
        "url": "https://www.bcbstx.com/trscarestandard/pdf/trs-cs-sbc-2026.pdf",
        "identification_sources": [
            "https://www.bcbstx.com/provider/education/education/trs-tools",
            "https://joinactivecare.trs.texas.gov/files/documents/slide-deck-trs-care-standard-webinar-2026.pdf",
        ],
    },
}

# State names in payer-reported individual market network labels.
_STATES = dict(zip(
    "alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|district of columbia|florida|georgia|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|massachusetts|michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|new hampshire|new jersey|new mexico|new york|north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|rhode island|south carolina|south dakota|tennessee|texas|utah|vermont|virginia|washington|west virginia|wisconsin|wyoming".split("|"),
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".lower().split(),
))
OSCAR_CDN = "d3ul0st9g52g6o.cloudfront.net"


def _matches_program(plan: dict, product: dict, payload: dict, day: str) -> bool:
    member = identity.normalized((payload.get("subscriber") or {}).get("memberId"))
    return (payload.get("payerId") == plan["payer_id"] and plan["start"] <= day <= plan["end"]
            and len(product.get("names") or []) <= 1
            and identity.normalized(product.get("group_number")) == identity.normalized(plan["group"])
            and member.startswith(identity.normalized(plan["prefix"])))


def catalog_scope(payload: dict, day: str) -> dict | None:
    """Determine a public catalogue search from a single active payer-bound plan."""
    from app.insurance import prebooking, prebooking_plan_identity
    from app.insurance.stedi_benefits.fields import _stedi_entries, coverage_kind
    from app.insurance.stedi_benefits.status import dated_rows

    if (str(payload.get("payerId") or "").upper() != "OSCAR"
            or not prebooking_plan_identity.single_active_medical_scope(payload, day)):
        return None
    product = commercial.plan_details(payload)
    networks = product.get("network_names") or []
    if len(networks) != 1:
        return None
    match = re.fullmatch(r"Individual ([A-Za-z ]+) (EPO|HMO|PPO|POS)", networks[0], re.I)
    if not match or prebooking.plan_type(payload) != match[2].upper():
        return None
    state = _STATES.get(match[1].casefold(), match[1].lower() if match[1].lower() in _STATES.values() else None)
    if not state:
        return None
    # Only the exact product labels sourced from the dated, structured STC30
    # rows are eligible; generic base-metal descriptions never become a lookup.
    rows, invalid = dated_rows(payload, [
        row for row in _stedi_entries(payload)
        if str(row.get("evidence_path") or "").startswith("plans[0].benefits.")
        and "30" in (row.get("serviceTypeCodes") or []) and coverage_kind(row, payload) == "medical"], day)
    names = {commercial._key(row.get(field)) for row in rows for field in ("planCoverage", "planCoverageDescription")}
    names = {name for name in names if len(name) >= 5 and not re.fullmatch(r"base(?:bronze|silver|gold|platinum|catastrophic)", name)}
    if invalid or len(names) != 1 or any(commercial._key(name) not in names and not re.fullmatch(
            r"base(?:bronze|silver|gold|platinum|catastrophic)", commercial._key(name)) for name in product.get("names") or []):
        return None
    return {"state": state, "year": day[:4], "type": match[2].upper(), "product_key": next(iter(names)),
            "catalog_url": f"https://www.hioscar.com/forms/{day[:4]}/{state}"}


def catalog_pdf_url(url: str, scope: dict) -> bool:
    """Only the verified Oscar catalogue CDN and expected state/year SBC path."""
    parsed = urlsplit(url)
    state, year = scope.get("state", "").upper(), scope.get("year", "")
    return (parsed.scheme == "https" and parsed.netloc == OSCAR_CDN and not parsed.query and not parsed.fragment
            and bool(re.fullmatch(rf"/{year}/{state}/sbc/{year}_\d{{5}}{state}\d{{9}}\.pdf", parsed.path)))


def _retained_catalog(scope: dict) -> dict:
    """Use the verified full public catalogue when its publisher is unreachable."""
    state, year = scope.get("state", ""), scope.get("year", "")
    if state not in _STATES.values() or not re.fullmatch(r"20\d{2}", year):
        return {}
    path = Path(__file__).with_name(f"oscar_{state}_{year}_sbc_catalog.json")
    try:
        snapshot = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if (any(snapshot.get(key) != scope.get(key) for key in ("catalog_url", "state", "year"))
            or not re.fullmatch(r"[0-9a-f]{64}", snapshot.get("catalog_sha256", ""))
            or not snapshot.get("retrieved_on")):
        return {}
    product = (snapshot.get("products") or {}).get(scope["product_key"]) or {}
    urls = product.get("variant_urls") or []
    label = product.get("label")
    if (commercial._key(label) != scope["product_key"] or not 1 <= len(urls) <= 4
            or len(set(urls)) != len(urls) or any(not catalog_pdf_url(url, scope) for url in urls)):
        return {}
    return {"catalog_0": {"url": scope["catalog_url"], "label": label, "official_catalog": scope,
                          "variant_urls": urls, "catalog_snapshot": {
                              "retrieved_on": snapshot["retrieved_on"], "sha256": snapshot["catalog_sha256"]}}}


def catalog_documents(payload: dict, payer: dict, day: str) -> dict:
    """Discover every exact same-name SBC on the official individual market catalogue."""
    from lxml import html
    import httpx
    from app.insurance.prebooking_public_plans import _download

    scope = catalog_scope(payload, day)
    if not scope or not prebooking_requirements.same_payer(payload, payer):
        return {}
    page = None
    for official_url in (scope["catalog_url"], scope["catalog_url"].replace("www.hioscar.com", "m.hioscar.com")):
        try:
            candidate = html.fromstring(_download(official_url, ("hioscar.com",)))
        except (ValueError, OSError, httpx.HTTPError, html.etree.ParserError):
            continue
        if any(catalog_pdf_url(anchor.get("href"), scope) for anchor in candidate.xpath("//a[@href]")):
            page = candidate
            break
    if page is None:
        return _retained_catalog(scope)
    found = {}
    for heading in page.xpath("//h2|//h3|//h4"):
        name = " ".join(heading.text_content().split())
        if commercial._key(name) != scope["product_key"]:
            continue
        resolved = False
        for container in list(heading.iterancestors())[:4]:
            # A single adjacent heading and a single download link establish
            # the product and document type without spanning neighbouring plans.
            if len(container.xpath(".//h2|.//h3|.//h4")) != 1:
                break
            anchors = container.xpath(".//a[@href]")
            if not anchors:
                continue
            text = " ".join(container.text_content().split()).casefold()
            if "summary of benefits and coverage" not in text:
                if any(kind in text for kind in ("schedule of benefits", "evidence of coverage", "certificate of coverage")):
                    resolved = True
                break
            if len(anchors) != 1 or not catalog_pdf_url(anchors[0].get("href"), scope):
                return {}
            found[anchors[0].get("href")] = name
            resolved = True
            break
        if not resolved:
            return {}
    if not found or len(found) > 4:
        return {}
    return {"catalog_0": {"url": scope["catalog_url"], "label": next(iter(found.values())),
                          "official_catalog": scope, "variant_urls": sorted(found)}}


def documents(payload: dict, payer: dict, day: str) -> dict:
    """Offer exact public program documents from locally bound policy identifiers."""
    product = commercial.plan_details(payload)
    if not prebooking_requirements.same_payer(payload, payer):
        return {}
    return {
        f"program_{index}": {"url": plan["url"], "label": plan["name"], "official_program": key}
        for index, (key, plan) in enumerate(PROGRAMS.items())
        if _matches_program(plan, product, payload, day)
    }


def binding(document: dict, product: dict, day: str, payload: dict | None) -> dict | None:
    """Revalidate the exact document and policy, including every catalogue variant."""
    if document.get("official_catalog"):
        return _catalog_binding(document, day, payload or {})
    plan = PROGRAMS.get(document.get("official_program"))
    if (not plan or document.get("url") != plan["url"] or not _matches_program(plan, product, payload or {}, day)
            or commercial._key(plan["name"]) not in commercial._key(document.get("cover"))):
        return None
    return {"official_program": document["official_program"], "identity_sources": plan["identification_sources"]}


def _catalog_binding(document: dict, day: str, payload: dict) -> dict | None:
    from app.insurance.prebooking_document_rules import _matching_household_annual, coverage_period_matches

    scope = catalog_scope(payload, day)
    variants = document.get("variants") or []
    if (not scope or scope != document.get("official_catalog") or document.get("url") != scope["catalog_url"]
            or not 1 <= len(variants) <= 4 or {v.get("url") for v in variants} != set(document.get("variant_urls") or [])):
        return None
    sources = []
    for variant in variants:
        first_page = " ".join(str(variant.get("first_page") or "").split())
        cover = re.search(r"Summary of Benefits and Coverage.*?Oscar:\s*(.*?)\s+Plan\b.*?Coverage for:.*?Plan Type:\s*(EPO|HMO|PPO|POS)", first_page, re.I)
        limit = re.search(r"out.of.pocket limit for this plan\?\s*\$([\d,]+) individual / \$([\d,]+) family", first_page, re.I)
        if (not catalog_pdf_url(variant["url"], scope) or not variant.get("sha256")
                or not cover or commercial._key(cover[1]) != scope["product_key"] or cover[2].upper() != scope["type"]
                or not coverage_period_matches(first_page, day) or not limit):
            return None
        individual, family = (commercial._stedi_cents(value.replace(",", "")) for value in limit.groups())
        evidence = _matching_household_annual(payload, "oop", "in_network", day, "11", individual, family)
        if not evidence or len(evidence) != 2:
            return None
        sources.append({"url": variant["url"], "sha256": variant["sha256"], "annual_evidence_ids": evidence})
    proof = {"identity_sources": [scope["catalog_url"]], "variant_sources": sources}
    if document.get("catalog_snapshot"):
        retained = _retained_catalog(scope).get("catalog_0") or {}
        if (retained.get("catalog_snapshot") != document["catalog_snapshot"]
                or set(retained.get("variant_urls") or []) != set(document.get("variant_urls") or [])):
            return None
        proof["catalog_snapshot"] = document["catalog_snapshot"]
    return proof
