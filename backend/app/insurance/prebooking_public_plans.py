"""Public plan research with bounded downloads, exact product binding and provenance.

Only server-derived public identifiers and official URLs leave the application.
Public rules never establish member balances, participation or billing protection.
"""
from __future__ import annotations

import csv
import hashlib
import io
import ipaddress
import socket
import subprocess
from time import monotonic
import re
from functools import lru_cache
from urllib.parse import urljoin, urlsplit, urlunsplit
from zipfile import BadZipFile, ZipFile
from decimal import Decimal, InvalidOperation
from datetime import date

import fitz
import httpx
from lxml import html

from app.insurance import commercial, prebooking_pbp, prebooking_public_tables
from app.insurance.prebooking_plan_identity import cms_plan_id

CMS_ROOT = "https://www.cms.gov/files/zip/pbp-benefits-{year}.zip"
# Public publisher locations, independent of the patient, product and benefit rules.
PUBLISHERS = {
    "humana": ("humana.com", "https://www.humana.com/medicare"),
    "aetna": ("aetna.com", "https://www.aetna.com/medicare.html"),
    "unitedhealthcare": ("uhc.com", "https://www.uhc.com/medicare"),
    "cigna": ("cigna.com", "https://www.cigna.com/individuals-families"),
    "bcbsil": ("bcbsil.com", "https://www.bcbsil.com/producer/sbc-documents"),
    "bluecrossandblueshieldofillinois": ("bcbsil.com", "https://www.bcbsil.com/producer/sbc-documents"),
    "bluecrossblueshieldofillinois": ("bcbsil.com", "https://www.bcbsil.com/producer/sbc-documents"),
    "bluecrossblueshieldillinois": ("bcbsil.com", "https://www.bcbsil.com/producer/sbc-documents"),
    "bcbstx": ("bcbstx.com", "https://www.bcbstx.com/medicare"),
    "bluecrossandblueshieldoftexas": ("bcbstx.com", "https://www.bcbstx.com/medicare"),
    "bluecrossblueshieldoftexas": ("bcbstx.com", "https://www.bcbstx.com/medicare"),
    "bluecrossblueshieldtexas": ("bcbstx.com", "https://www.bcbstx.com/medicare"),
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
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    return (parsed.scheme == "https" and port in {None, 443}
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
        host = urlsplit(url).hostname
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(address[4][0]).is_global for address in addresses):
            raise ValueError("Public publisher resolves to a non-public address")
        with httpx.Client(timeout=httpx.Timeout(12, connect=3), follow_redirects=False, trust_env=False) as client:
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


def _records(archive: ZipFile, filename: str, contract: str, plan: str, segment: str | None) -> list[dict]:
    info = archive.getinfo(filename)
    if info.file_size > 40_000_000:
        raise ValueError("CMS section exceeds retrieval limit")
    with archive.open(info) as source:
        rows = csv.DictReader(io.TextIOWrapper(source, encoding="latin1"), delimiter="\t")
        found = [row for row in rows if row.get("pbp_a_hnumber") == contract
                 and row.get("pbp_a_plan_identifier") == plan
                 and (segment is None or row.get("segment_id", "").zfill(3) == segment)]
    return found


def _record(archive: ZipFile, filename: str, contract: str, plan: str, segment: str | None) -> dict:
    found = _records(archive, filename, contract, plan, segment)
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

def _pdf_pages(content: bytes, *, include_tables: bool = False, prior_pages: list | None = None,
               progressive: bool = False) -> list:
    with fitz.open(stream=content, filetype="pdf") as doc:
        if not 1 <= len(doc) <= 450:
            return []
        pages = []
        ocr_deadline = monotonic() + 12
        table_deadline = monotonic() + 15
        for number, page in enumerate(doc):
            if prior_pages is not None and len(prior_pages) == len(doc) and prior_pages[number] is not None:
                pages.append(prior_pages[number])
                continue
            document_text = page.get_text()
            if len(document_text.strip()) < 40 and (page.get_images() or page.get_drawings()):
                if monotonic() >= ocr_deadline:
                    pages.append(None if progressive else document_text)
                    continue
                try:
                    pixels = page.get_pixmap(dpi=160, colorspace=fitz.csGRAY)
                    result = subprocess.run(["tesseract", "stdin", "stdout", "--psm", "6"],
                        input=pixels.tobytes("png"), capture_output=True,
                        timeout=min(4, max(0.1, ocr_deadline - monotonic())), check=True)
                    document_text = result.stdout.decode(errors="replace")
                except subprocess.TimeoutExpired:
                    if progressive:
                        pages.append(None)
                        continue
                except (OSError, subprocess.SubprocessError):
                    pass
            if (include_tables and monotonic() < table_deadline
                    and re.search(r"(?:copay|coinsurance|deductible)", document_text, re.I)
                    and re.search(r"in[- ]network|out[- ]of[- ]network|network provider", document_text, re.I)):
                try:
                    for table in page.find_tables().tables:
                        for row in prebooking_public_tables.scoped_rows(table.extract()):
                            document_text += "\n[Benefit row] " + row
                except (ValueError, RuntimeError, AttributeError):
                    pass
            pages.append(document_text)
        return pages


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
    except (ValueError, OSError, httpx.HTTPError, html.etree.ParserError):
        pass
    return list(dict.fromkeys(candidates))[:5]


def research(identifier: str, year: str, payer: str, topic: str, directory_record: dict | None = None) -> dict:
    """Retrieve and reuse versioned public rules for the exact plan and year."""
    from app.core import prebooking_public_intelligence as intelligence
    from app.insurance import prebooking_runtime
    execution = prebooking_runtime.current.get()
    durable = bool(execution and execution.job_id and cms_plan_id(identifier))
    if durable and (cached := intelligence.plan_rules(identifier, year, payer, topic)):
        return cached
    result = _research(identifier, year, payer, topic, directory_record)
    if durable and result.get("status") == "rules_recovered":
        intelligence.remember_plan(identifier, year, payer, topic, result)
    return result


def _research(identifier: str, year: str, payer: str, topic: str, directory_record: dict | None = None) -> dict:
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
                directory_roots = _publishers(payer, directory_record)
                website = str(product.get("pbp_a_org_website") or (directory_roots[0][1] if directory_roots else ""))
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
            oon = _records(archive, "pbp_Section_C_OON.txt", contract, plan, segment) if "pbp_Section_C_OON.txt" in archive.namelist() else []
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
                          "cost_share_sequence": "deductible_first",
                          **({"referral_required": office[prefix+"refer_yn"] == "1"} if office.get(prefix+"refer_yn") in {"1", "2"} else {}),
                          **({"authorization_required": False} if office.get(prefix+"auth_yn") == "2" else {})}
    rules.update(prebooking_pbp.telehealth_rules(office, deductible_applies, _fixed, _fixed_percent))
    if topic in {"diagnostic", "all"}:
        rules.update(prebooking_pbp.diagnostic_rules(diagnostic, deductible_applies, _fixed, _fixed_percent))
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
            except (ValueError, OSError, RuntimeError, httpx.HTTPError):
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
    oon_rules = prebooking_pbp.out_of_network_rules(oon, annual, _fixed, _fixed_percent)
    if oon_rules:
        sources.append({"url": url, "sha256": hashlib.sha256(content).hexdigest(),
                        "section": "PBP Section C OON and D", "plan": identifier, "year": year})
    return {"status": "rules_recovered" if rules or oon_rules else "plan_rules_incomplete",
            "plan_id": identifier, "year": year, "annual_deductible_cents": annual_amount,
            "rules": rules, "oon_rules": oon_rules, "sources": sources, "member_services_phone": product.get("pbp_a_curmbr_phone")}


_TOPICS = {
    "cost_sharing": r"copay|coinsurance|cost.sharing",
    "deductible": r"deductible|embedded|aggregate",
    "out_of_pocket": r"out.of.pocket|maximum",
    "network": r"network|participat",
    "secondary_coverage": r"coordination of benefits|secondary|medicaid|qmb",
    "service_limits": r"authorization|referral|limit|exclusion|not covered",
    "pricing": r"allowance|fee schedule|rate|reimbursement",
    "collection_authority": (r"hold harmless|explanation of estimate|(?:collect|charge|bill|accept)[^.\n]{0,60}"
                             r"(?:deposit|advance payment|prepayment|cost share|cost.sharing|copay|deductible|coinsurance)|"
                             r"(?:point|time) of (?:care|service)"),
}


def search_pages(pages: list[str], topic: str, section: str = "general") -> list[dict]:
    pattern = _TOPICS.get(topic)
    if not pattern:
        return []
    hits = []
    section_patterns = {"specialist": r"specialist|physician office", "diagnostic": r"diagnostic|electrodiagnostic|nerve conduction|EEG|electroencephal|CPT",
                        "primary_care": r"primary care|PCP", "telehealth": r"telehealth|virtual", "general": ""}
    scope_pattern = section_patterns.get(section, "")
    seen = set()
    authority = topic == "collection_authority"
    for number, page in enumerate(pages, 1):
        if not page:
            continue
        for row in re.findall(r"^\[Benefit row\] (.+)$", page, re.M):
            if re.search(pattern, row, re.I) and (not scope_pattern or re.search(scope_pattern, row, re.I)):
                hits.append((5, number, row))
        for match in re.finditer(pattern, page, re.I):
            preceding, following = (390, 700) if authority else (220, 440)
            passage = " ".join(page[max(0, match.start() - preceding):match.end() + following].split())
            if passage in seen:
                continue
            seen.add(passage)
            if scope_pattern and not re.search(scope_pattern, passage, re.I):
                continue
            score = bool(re.search(r"\$\s*\d|\d+\s*%", passage)) * 2 + bool(scope_pattern)
            if authority:
                score += 3 * bool(re.search(r"\b(?:except|unless|shall not|outstanding|shall be permitted|may collect)\b", passage, re.I))
            hits.append((score, number, passage))
    return [{"page": number, "text": passage} for _, number, passage in
            sorted(hits, key=lambda item: (-item[0], item[1]))[:8]]


def _publishers(payer: str, directory_record: dict | None = None) -> list[tuple[str, str]]:
    """Only the verified Stedi directory and maintained official roots authorize URLs."""
    roots = [publisher] if (publisher := _publisher(payer)) else []
    if directory_record and directory_record.get("displayName") == payer:
        website = (directory_record.get("urls") or {}).get("website")
        if isinstance(website, str):
            try:
                parsed = urlsplit(website if "://" in website else "https://" + website)
                host = parsed.hostname or ""
                domain = host.removeprefix("www.")
                root = urlunsplit(("https", parsed.netloc, parsed.path or "/", "", ""))
                if (parsed.scheme == "https" and re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", domain)
                        and _allowed(root, (domain,))):
                    roots.append((domain, root))
            except ValueError:
                pass
    return list(dict.fromkeys(roots))


def discover_documents(payer: str, product_names: list[str], year: str, directory_record: dict | None = None) -> dict:
    """Find publisher-owned links. Product matching occurs locally, without PHI in requests."""
    publishers = _publishers(payer, directory_record)
    domains = tuple(dict.fromkeys(domain for domain, _ in publishers))
    queued = [root for _, root in publishers]
    visited = set()
    candidates = {}
    deadline = monotonic() + 18
    while queued and len(visited) < 20 and monotonic() < deadline:
        page_url = queued.pop(0)
        if page_url in visited:
            continue
        visited.add(page_url)
        try:
            page = html.fromstring(_download(page_url, domains))
        except (ValueError, OSError, httpx.HTTPError, html.etree.ParserError):
            continue
        for anchor in page.xpath("//a[@href]"):
            url = urljoin(page_url, anchor.get("href"))
            if not _allowed(url, domains):
                continue
            title = " ".join(anchor.text_content().split())[:160]
            description = f"{title} {url}".casefold()
            document_link = re.search(r"evidence.of.coverage|summary.of.benefits|plan.documents|\bsbc\b|\beoc\b|certificate.of.coverage|benefit.booklet", description)
            if document_link and (".pdf" in url.casefold() or re.search(r"(?:eoc|sbc)\d{2,4}pdf", url, re.I)):
                resolved_name = commercial._key(description)
                score = sum(len(commercial._key(name)) for name in product_names
                            if commercial._key(name) and commercial._key(name) in resolved_name)
                candidates[url] = {"url": url, "label": title, "match_score": score + (year in description)}
            elif url not in visited and url not in queued and len(queued) < 100:
                if document_link:
                    queued.insert(0, url)
                elif re.search(r"member|benefit|coverage|resource|health.plan|medicare|employer|individual|document|form", description):
                    queued.append(url)
    ordered = sorted(candidates.values(), key=lambda row: row["match_score"], reverse=True)[:15]
    return {f"doc_{index}": row for index, row in enumerate(ordered)}


def read_document(payer: str, document: dict, topic: str, section: str = "general", directory_record: dict | None = None) -> dict:
    if document.get("official_catalog"):
        if commercial._key(payer) != "oscarhealth":
            return {"status": "publisher_scope_mismatch"}
        from app.insurance.prebooking_public_catalog import read_catalog_document
        return read_catalog_document(document)
    domains = tuple(domain for domain, _ in _publishers(payer, directory_record))
    if not domains:
        return {"status": "publisher_unknown"}
    url = document["url"]
    if not _allowed(url, domains):
        return {"status": "publisher_scope_mismatch"}
    from app.core import prebooking_public_intelligence
    from app.insurance import prebooking_runtime
    execution = prebooking_runtime.current.get()
    durable = bool(execution and execution.job_id)
    cached = prebooking_public_intelligence.recent(url) if durable else None
    try:
        if cached and None not in cached["pages"]:
            digest, pages = cached["sha256"], cached["pages"]
        else:
            file = _download(url, domains)
            digest = hashlib.sha256(file).hexdigest()
            prior = cached["pages"] if cached and cached["sha256"] == digest else None
            pages = _pdf_pages(file, include_tables=True, prior_pages=prior, progressive=True)
            if durable and pages:
                prebooking_public_intelligence.remember(url, digest, pages)
    except (ValueError, OSError, RuntimeError, httpx.HTTPError):
        return {"status": "document_unavailable"}
    pending = sum(page is None for page in pages)
    if not pending and not any(page and page.strip() for page in pages):
        return {"status": "document_no_extractable_text", "url": url, "sha256": digest}
    return {"status": "read", "url": url, "sha256": digest, "official_program": document.get("official_program"),
            "passages": search_pages(pages, topic, section), "cover": " ".join(page or "" for page in pages[:3])[:10000],
            "first_page": (pages[0] or "")[:10000] if pages else "",
            "ocr_pages_pending": pending}
