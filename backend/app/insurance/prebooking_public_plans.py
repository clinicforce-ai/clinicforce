"""Public plan research with bounded downloads, exact product binding and provenance.

Only server-derived public identifiers and official URLs leave the application.
Public rules never establish member balances, participation or billing protection.
"""
from __future__ import annotations

import csv
import hashlib
import io
import re
from functools import lru_cache
from urllib.parse import urljoin, urlsplit
from zipfile import BadZipFile, ZipFile
from decimal import Decimal, InvalidOperation
from datetime import date

import fitz
import httpx
from lxml import html

from app.insurance import commercial, cpt_rules
from app.insurance.prebooking_plan_identity import cms_plan_id

CMS_ROOT = "https://www.cms.gov/files/zip/pbp-benefits-{year}.zip"
# Public publisher locations, independent of the patient, product and benefit rules.
PUBLISHERS = {
    "humana": ("humana.com", "https://www.humana.com/medicare"),
    "aetna": ("aetna.com", "https://www.aetna.com/medicare.html"),
    "unitedhealthcare": ("uhc.com", "https://www.uhc.com/medicare"),
    "cigna": ("cigna.com", "https://www.cigna.com/individuals-families"),
    "bcbstx": ("bcbstx.com", "https://www.bcbstx.com/medicare"),
    "bluecrossandblueshieldoftexas": ("bcbstx.com", "https://www.bcbstx.com/medicare"),
    "bluecrossblueshieldtx": ("bcbstx.com", "https://www.bcbstx.com/medicare"),
    "anthem": ("anthem.com", "https://www.anthem.com/medicare"),
    "wellcare": ("wellcare.com", "https://www.wellcare.com/"),
    "molina": ("molinahealthcare.com", "https://www.molinahealthcare.com/"),
    "ambetter": ("ambetterhealth.com", "https://www.ambetterhealth.com/"),
    "oscar": ("hioscar.com", "https://www.hioscar.com/"),
    "umr": ("umr.com", "https://www.umr.com/"),
    "baylor": ("bswhealthplan.com", "https://www.bswhealthplan.com/"),
    "medicare": ("medicare.gov", "https://www.medicare.gov/"),
    "medicaid": ("medicaid.gov", "https://www.medicaid.gov/"),
}
MAX_PUBLIC_BYTES = 35_000_000


def _allowed(url: str, domains: tuple[str, ...]) -> bool:
    parsed = urlsplit(url)
    return (parsed.scheme == "https" and parsed.port in {None, 443}
            and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment
            and any(parsed.hostname == domain or (parsed.hostname or "").endswith("." + domain)
                    for domain in domains))


def _download(url: str, domains: tuple[str, ...]) -> bytes:
    return _download_on_day(url, domains, date.today().isoformat())


@lru_cache(maxsize=8)
def _download_on_day(url: str, domains: tuple[str, ...], checked_day: str) -> bytes:
    for _ in range(3):
        if not _allowed(url, domains):
            raise ValueError("Public document location is outside the publisher scope")
        with httpx.Client(timeout=httpx.Timeout(12, connect=3), follow_redirects=False) as client:
            with client.stream("GET", url) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    url = urljoin(url, response.headers["location"])
                    continue
                response.raise_for_status()
                content = bytearray()
                for chunk in response.iter_bytes():
                    content.extend(chunk)
                    if len(content) > MAX_PUBLIC_BYTES:
                        raise ValueError("Public document exceeds retrieval limit")
                return bytes(content)
    raise ValueError("Public document redirects exceeded retrieval limit")


def _record(archive: ZipFile, filename: str, contract: str, plan: str, segment: str | None) -> dict:
    info = archive.getinfo(filename)
    if info.file_size > 40_000_000:
        raise ValueError("CMS section exceeds retrieval limit")
    with archive.open(info) as source:
        rows = csv.DictReader(io.TextIOWrapper(source, encoding="latin1"), delimiter="\t")
        found = [row for row in rows if row.get("pbp_a_hnumber") == contract
                 and row.get("pbp_a_plan_identifier") == plan
                 and (segment is None or row.get("segment_id", "").zfill(3) == segment)]
    return found[0] if len(found) == 1 else {}


def _publisher(payer: str) -> tuple[str, str] | None:
    key = commercial._key(payer)
    return next((value for alias, value in PUBLISHERS.items() if alias in key), None)


def _money(value: str | None) -> int | None:
    return commercial._stedi_cents(str(value).replace(",", "")) if value is not None else None


def _fixed(row: dict, low: str, high: str) -> int | None:
    first, second = _money(row.get(low)), _money(row.get(high))
    return first if first is not None and first == second else None



def _fixed_percent(row: dict, indicator: str, low: str, high: str) -> str | None:
    if row.get(indicator) == "2":
        return "0"
    if row.get(indicator) not in {"1", "3"}:
        return None
    try:
        first, second = Decimal(row[low]), Decimal(row[high])
        return format(first.normalize(), "f") if first == second and 0 <= first <= 100 else None
    except (InvalidOperation, KeyError):
        return None

def _pdf_pages(content: bytes) -> list[str]:
    with fitz.open(stream=content, filetype="pdf") as doc:
        if not 1 <= len(doc) <= 450:
            return []
        return [page.get_text() for page in doc]


def _exact_document(pages: list[str], identifier: str, year: str) -> bool:
    cover = " ".join(pages[:3]).upper()
    contract, plan, *_ = identifier.split("-")
    return (year in cover and "EVIDENCE OF COVERAGE" in cover
            and re.search(rf"\b{contract}[ -]?{plan}\b", cover) is not None)


def _diagnostic_office_copay(pages: list[str]) -> tuple[int, int] | None:
    candidates = set()
    for number, page in enumerate(pages, 1):
        for section in re.split(r"(?i)\bOut-of-Network\s*:", page):
            if "In-Network:" not in section or "Outpatient diagnostic tests and therapeutic services" not in section:
                continue
            block = section.split("In-Network:")[-1]
            match = re.search(r"Diagnostic Procedures and Tests\s+(.+?)(?:Advanced Imaging Services|Basic Radiological Services|Laboratory Services|$)",
                              block, re.S | re.I)
            if not match:
                continue
            amounts = re.findall(r"\$([\d,.]+)\s+copayment\s*[–—-]\s*Specialist(?:'|’)s Office", match[1], re.I)
            for value in amounts:
                if (cents := _money(value)) is not None:
                    candidates.add((cents, number))
    return next(iter(candidates)) if len(candidates) == 1 else None


def _document_candidates(publisher: tuple[str, str], identifier: str, year: str) -> list[str]:
    domain, root = publisher
    candidates = []
    # Publisher's public document naming convention. The exact CMS product
    # identifier and year are variable and the downloaded cover must match.
    if domain == "humana.com":
        compact = identifier.replace("-", "")
        candidates.append(f"https://assets.humana.com/is/content/humana/{compact}EOC{year[-2:]}pdf")
    try:
        page = html.fromstring(_download(root, (domain,)))
        for link in page.xpath("//a[@href]"):
            url = urljoin(root, link.get("href"))
            description = " ".join([url, link.text_content()]).casefold()
            if (_allowed(url, (domain,)) and identifier[:9].replace("-", "").lower() in
                    re.sub(r"[^a-z0-9]", "", description)
                    and any(word in description for word in ("evidence of coverage", "eoc", "summary of benefits", "sbc"))):
                candidates.append(url)
    except (ValueError, httpx.HTTPError, html.etree.ParserError):
        pass
    return list(dict.fromkeys(candidates))[:5]


def research(identifier: str, year: str, payer: str, topic: str) -> dict:
    """Retrieve exact CMS plan rows and applicable official EOC passages."""
    identifier = cms_plan_id(identifier)
    if not identifier or not re.fullmatch(r"20[2-4]\d", year):
        return {"status": "plan_identifier_missing"}
    contract, plan, *segments = identifier.split("-")
    url = CMS_ROOT.format(year=year)
    try:
        content = _download(url, ("cms.gov",))
        with ZipFile(io.BytesIO(content)) as archive:
            segment = segments[0] if segments else None
            product = _record(archive, "pbp_Section_A.txt", contract, plan, segment)
            if not product:
                return {"status": "plan_segment_unresolved"}
            segment = product["segment_id"].zfill(3)
            identifier = f"{contract}-{plan}-{segment}"
            publisher = _publisher(payer)
            marketing = product.get("pbp_a_org_marketing_name") or ""
            if not publisher:
                # The official CMS product record can identify a publisher
                # outside the maintained common-payer domain directory.
                if commercial._key(marketing) != commercial._key(payer):
                    return {"status": "plan_payer_mismatch"}
                website = str(product.get("pbp_a_org_website") or "")
                website = website if website.startswith("https://") else "https://" + website
                host = urlsplit(website).hostname or ""
                if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", host) or not _allowed(website, (host,)):
                    return {"status": "official_publisher_unavailable"}
                publisher = host, website
            elif _publisher(marketing) != publisher:
                return {"status": "plan_payer_mismatch"}
            annual = _record(archive, "pbp_Section_D.txt", contract, plan, segment)
            office = _record(archive, "pbp_b7_health_prof.txt", contract, plan, segment)
            diagnostic = _record(archive, "pbp_b8_clin_diag_ther.txt", contract, plan, segment)
    except (ValueError, KeyError, OSError, BadZipFile, httpx.HTTPError):
        return {"status": "cms_source_unavailable"}
    if not annual or annual.get("pbp_d_diff_deduct_yn") == "1":
        return {"status": "plan_deductible_structure_complex"}
    deductible_status = annual.get("pbp_d_ann_deduct_yn")
    if deductible_status not in {"1", "2"}:
        return {"status": "plan_deductible_scope_missing"}
    if deductible_status == "1" and annual.get("pbp_d_diff_deduct_yn") != "2":
        return {"status": "plan_deductible_structure_complex"}
    deductible_categories = set(annual.get("pbp_d_ann_deduct_inn_mc_cats", "").split(";")) - {""}
    all_categories = annual.get("pbp_d_ann_deduct_inn_mc_yn") == "1"
    annual_amount = 0 if deductible_status == "2" else _money(annual.get("pbp_d_ann_deduct_amt"))
    if deductible_status == "1" and (not (deductible_categories or all_categories) or annual_amount is None):
        return {"status": "plan_deductible_scope_missing"}

    def deductible_applies(category):
        return deductible_status == "1" and (all_categories or category in deductible_categories)

    sources = [{"url": url, "sha256": hashlib.sha256(content).hexdigest(),
                "section": "PBP Section A, D and B7/B8", "plan": identifier, "year": year}]
    rules = {}
    for category, prefix, key in (("7a", "pbp_b7a_", "primary_office"), ("7d", "pbp_b7d_", "specialist_office")):
        if office.get(prefix + "ded_yn") != "2" or office.get(prefix + "maxenr_yn") != "2":
            continue
        copay = (0 if office.get(prefix + "copay_yn") == "2" else
                 _fixed(office, prefix + "copay_amt_mc_min", prefix + "copay_amt_mc_max"))
        coins = _fixed_percent(office, prefix + "coins_yn", prefix + "coins_pct_mc_min", prefix + "coins_pct_mc_max")
        if copay is not None and coins is not None and (copay == 0 or coins == "0"):
            rules[key] = {"copay_cents": copay, "coinsurance_percent": coins,
                          "deductible_applies": deductible_applies(category), "period": "VISIT",
                          "cost_share_sequence": "deductible_first"}
    if topic in {"diagnostic", "all"}:
        fixed_copay = (0 if diagnostic.get("pbp_b8a_copay_yn") == "2" else
                       _fixed(diagnostic, "pbp_b8a_copay_min_dmc_amt", "pbp_b8a_copay_max_dmc_amt"))
        coins = _fixed_percent(diagnostic, "pbp_b8a_coins_yn", "pbp_b8a_coins_pct_dmc", "pbp_b8a_coins_pct_dmc_max")
        if (diagnostic.get("pbp_b8a_ded_yn") == "2" and diagnostic.get("pbp_b8a_maxenr_yn") == "2"
                and fixed_copay is not None and coins is not None and (fixed_copay == 0 or coins == "0")
                and (fixed_copay == 0 or diagnostic.get("pbp_b8a_copay_max_yn") == "1")):
            rules["diagnostic_office"] = {"copay_cents": fixed_copay, "coinsurance_percent": coins,
                "deductible_applies": deductible_applies("8a1"), "period": "VISIT",
                "cost_share_sequence": "deductible_first"}
        for document_url in _document_candidates(publisher, identifier, year):
            try:
                document = _download(document_url, (publisher[0],))
                pages = _pdf_pages(document)
            except (ValueError, RuntimeError, httpx.HTTPError):
                continue
            if not _exact_document(pages, identifier, year):
                continue
            fixed = _diagnostic_office_copay(pages)
            if not fixed or diagnostic.get("pbp_b8a_ded_yn") != "2" or diagnostic.get("pbp_b8a_maxenr_yn") != "2":
                continue
            if (diagnostic.get("pbp_b8a_coins_yn") != "2" or diagnostic.get("pbp_b8a_copay_yn") not in {"1", "3"}
                    or diagnostic.get("pbp_b8a_copay_max_yn") != "1"):
                continue
            low, high = (_money(diagnostic.get(f"pbp_b8a_copay_{kind}_dmc_amt")) for kind in ("min", "max"))
            if low is None or high is None or not low <= fixed[0] <= high:
                continue
            rules["diagnostic_office"] = {"copay_cents": fixed[0], "coinsurance_percent": "0",
                "deductible_applies": deductible_applies("8a1"),
                "period": "VISIT",
                "cost_share_sequence": "deductible_first"}
            sources.append({"url": document_url, "sha256": hashlib.sha256(document).hexdigest(),
                            "page": fixed[1], "plan": identifier, "year": year})
            break
    return {"status": "rules_recovered" if rules else "plan_rules_incomplete",
            "plan_id": identifier, "year": year, "annual_deductible_cents": annual_amount,
            "rules": rules, "sources": sources, "member_services_phone": product.get("pbp_a_curmbr_phone")}


_TOPICS = {
    "cost_sharing": r"copay|coinsurance|cost.sharing",
    "deductible": r"deductible|embedded|aggregate",
    "out_of_pocket": r"out.of.pocket|maximum",
    "network": r"network|participat",
    "secondary_coverage": r"coordination of benefits|secondary|medicaid|qmb",
    "service_limits": r"authorization|referral|limit|exclusion",
    "pricing": r"allowance|fee schedule|rate|reimbursement",
}


def search_pages(pages: list[str], topic: str, section: str = "general") -> list[dict]:
    pattern = _TOPICS.get(topic)
    if not pattern:
        return []
    hits = []
    section_patterns = {"specialist": r"specialist|physician office", "diagnostic": r"diagnostic|electrodiagnostic|nerve conduction",
                        "primary_care": r"primary care|PCP", "telehealth": r"telehealth|virtual", "general": ""}
    scope_pattern = section_patterns.get(section, "")
    seen = set()
    for number, page in enumerate(pages, 1):
        for match in re.finditer(pattern, page, re.I):
            passage = " ".join(page[max(0, match.start() - 220):match.end() + 440].split())
            if passage in seen:
                continue
            seen.add(passage)
            if scope_pattern and not re.search(scope_pattern, passage, re.I):
                continue
            score = bool(re.search(r"\$\s*\d|\d+\s*%", passage)) * 2 + bool(scope_pattern)
            hits.append((score, number, passage))
    return [{"page": number, "text": passage} for _, number, passage in
            sorted(hits, key=lambda item: (-item[0], item[1]))[:8]]


def discover_documents(payer: str, product_names: list[str], year: str) -> dict:
    """Find official EOC/SBC/Summary links, matching product locally.

    Public requests use publisher-owned links only. Product names and group
    numbers are used locally and never added to a public URL.
    """
    publisher = _publisher(payer)
    if not publisher:
        return {}
    domain, root = publisher
    queued = [root]
    visited = set()
    candidates = {}
    while queued and len(visited) < 5:
        page_url = queued.pop(0)
        if page_url in visited:
            continue
        visited.add(page_url)
        try:
            page = html.fromstring(_download(page_url, (domain,)))
        except (ValueError, httpx.HTTPError, html.etree.ParserError):
            continue
        for anchor in page.xpath("//a[@href]"):
            url = urljoin(page_url, anchor.get("href"))
            if not _allowed(url, (domain,)):
                continue
            title = " ".join(anchor.text_content().split())[:160]
            description = f"{title} {url}".casefold()
            if not re.search(r"evidence.of.coverage|summary.of.benefits|plan.documents|\bsbc\b|\beoc\b", description):
                continue
            if ".pdf" in url.casefold() or re.search(r"(?:eoc|sbc)\d{2,4}pdf", url, re.I):
                resolved_name = commercial._key(description)
                score = sum(len(commercial._key(name)) for name in product_names
                            if commercial._key(name) and commercial._key(name) in resolved_name)
                candidates[url] = {"url": url, "label": title, "match_score": score + (year in description)}
            elif url not in visited:
                queued.append(url)
    ordered = sorted(candidates.values(), key=lambda row: row["match_score"], reverse=True)[:15]
    return {f"doc_{index}": row for index, row in enumerate(ordered)}


def read_document(payer: str, document: dict, topic: str, section: str = "general") -> dict:
    publisher = _publisher(payer)
    if publisher is None:
        return {"status": "publisher_unknown"}
    try:
        file = _download(document["url"], (publisher[0],))
        pages = _pdf_pages(file)
    except (ValueError, RuntimeError, httpx.HTTPError):
        return {"status": "document_unavailable"}
    return {"status": "read", "url": document["url"], "sha256": hashlib.sha256(file).hexdigest(),
            "passages": search_pages(pages, topic, section), "cover": " ".join(pages[:3])[:10000]}
