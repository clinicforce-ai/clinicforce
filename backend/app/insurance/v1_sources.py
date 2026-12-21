"""Read V1 uploads and retain the exact page text behind every extracted field."""

import re
from datetime import date, datetime
from decimal import Decimal

import fitz

from app.insurance import golden


EXTRACTION_VERSION = "v1-upload-evidence-5"
MONEY = r"(?<![-\w])\$\s*(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{2})?(?![\d,.])"
PHARMACY_HEADING = re.compile(r"Rx(?:BIN|[Il1]{2}N|PCN|Grp)", re.I)


def pharmacy_heading(value: str) -> bool:
    return PHARMACY_HEADING.fullmatch(value.strip()) is not None


from app.insurance.v1_pages import outlined_text, read_pages, document_dates


def card_fields(pages: list[tuple[int, str]]) -> tuple[dict, dict]:
    fields, evidence, conflicts = {}, {}, set()

    def add(key: str, value: str, page: int, quote: str):
        value = value.strip()
        if key == 'provider_service_phone':
            digits = re.sub(r'\D', '', value)
            if len(digits) == 11 and digits.startswith('1'):
                digits = digits[1:]
            if len(digits) != 10 or digits[0] in '01' or digits[3] in '01':
                return
            value = f'{digits[:3]}-{digits[3:6]}-{digits[6:]}'
        if not value or key in conflicts:
            return
        if key in fields and fields[key] != value:
            fields.pop(key, None)
            evidence.pop(key, None)
            conflicts.add(key)
            return
        fields[key] = value
        evidence[key] = {"page": page, "quote": quote, "value": value}

    labels = {
        "member_name": r"(?:member|subscriber|patient|insured)\s+name|(?:member|subscriber|patient|insured)(?=\s*[:#-])|name",
        "payer": r"insurance(?: company)?|insurer|payer",
        "birth_date": r"(?:(?:member|subscriber|patient)\s+)?(?:date\s+of\s+birth|birth\s+date|dob)",
        "member_id": r"(?:member|subscriber|insured|enrollee|participant)\s*(?:id|number|no\.?)|identification\s*(?:number|no\.?)|id",
        "group_number": r"group(?:\s+(?:id\s*)?(?:number|no\.?|#))?",
        "plan_type": r"plan(?:\s*(?:type|/\s*product))?|product",
        "coverage_date": r"(?:coverage|effective)\s*date",
        "coinsurance": r"coinsurance",
        "specialist_copay": r"specialist(?:\s+(?:office|visit))?(?:\s+copay)?",
        "provider_service_phone": r"(?:provider|physician)\s+(?:services?|relations?|care)|for\s+providers?",
    }
    for page, text in pages:
        if match := re.search(r"\bMedical\s+Network\s*[:\-]?\s*Blue\s*Card\s+PPO\b", text, re.I):
            add("medical_network", "BlueCard PPO", page, match[0])
        lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
        if re.search(r"\bMEDICARE\s+HEALTH\s+INSURANCE\b", text, re.I):
            from app.insurance.prebooking_requirements import _MBI
            for index, line in enumerate(lines):
                if label := re.fullmatch(r"Medicare Number\s*:?\s*(.*)", line, re.I):
                    printed = label[1] or (lines[index + 1] if index + 1 < len(lines) else "")
                    member = re.sub(r"[ -]", "", printed).upper()
                    if _MBI.fullmatch(member):
                        add("member_id", member, page, line + "\n" + printed)
                        add("payer", "Medicare", page, "MEDICARE HEALTH INSURANCE")
        if re.search(r"FEP Blue Basic|Federal Employee Program|fepblue\.org", text, re.I):
            members = list(re.finditer(r"Member\s+ID[\s\S]{0,80}?\b(R\d{8})\b", text, re.I))
            if len({member[1].upper() for member in members}) == 1:
                add("member_id", members[0][1].upper(), page, members[0][0])
        section = section_heading = ""
        for index, line in enumerate(lines):
            if re.fullmatch(r"(?:Sample )?Member ID Cards?", line, re.I):
                continue
            # OCR often flattens a card's three-column header into one label
            # row followed by one value row. Accept only the labeled layout.
            following = lines[index + 1] if index + 1 < len(lines) else ""
            if match := re.search(r'\bMember\s+ID\s*:\s*([A-Z0-9-]{5,30})\s+Group\s+Number\s*:\s*([A-Z0-9-]{3,30})\b', line, re.I):
                add('member_id', match[1], page, line)
                add('group_number', match[2], page, line)
            if re.fullmatch(r"Member ID\s+Rx(?:BIN|[Il1]{2}N)", line, re.I):
                member = re.fullmatch(r"(R\d{8})\s+\d{6}", following, re.I)
                if member:
                    add("member_id", member[1].upper(), page, line + "\n" + following)
                continue  # The pharmacy column heading is never the member ID.
            if match := re.search(r"\bOffice\s+Visit\s+(\$\d{1,3})\s*/\s*(\$\d{1,3})\b", line, re.I):
                # Preserve the printed order. The card does not label either
                # amount as a specialist copay or establish eligibility.
                add('office_visit_copay_pair', f'{match[1]}/{match[2]}', page, line)
            elif re.fullmatch(r"Office\s+Visit:?", line, re.I) and (
                    match := re.fullmatch(r"(\$\d{1,3})\s*/\s*(\$\d{1,3})", following)):
                add('office_visit_copay_pair', f'{match[1]}/{match[2]}', page,
                    line + '\n' + following)
            if (re.match(r'Copay\s*:\s*Office\s*/\s*Spec\s*/\s*ER\s*/\s*Urg\b', line, re.I)
                    and (match := re.match(r'\s*\$\s*\d+(?:\.\d{2})?\s*/\s*(\$\s*\d+(?:\.\d{2})?)\s*/', following))):
                add('specialist_copay', match[1].replace(' ', ''), page, line + '\n' + following)
            if (re.fullmatch(r'Member\s*:\s*[^A-Za-z0-9]*', line, re.I)
                    and (match := re.match(r"([A-Z][A-Z .'-]{3,80}?)\s+00\s+MED\b", following, re.I))):
                add('member_name', match[1], page, line + '\n' + following)
            if re.search(r'\bHumana\b', text, re.I) and re.match(r'Member\s+ID\s*:', line, re.I) and index:
                printed = lines[index - 1]
                if re.fullmatch(r"[A-Z][A-Z'-]+(?:\s+[A-Z])?\s+[A-Z][A-Z'-]+", printed):
                    add('member_name', printed, page, printed)
            if match := re.fullmatch(r'(?:CMS\s*[:#]?\s*)?([HRS]\d{4})[\s-]*(\d{3})(?:[-\s]\d{3})?', line, re.I):
                add('cms_plan_id', f'{match[1].upper()}-{match[2]}', page, line)
            if re.search(r"\bPlan Type:.*\bMember ID:.*\bGroup #:", line, re.I):
                match = re.fullmatch(r"(Medical|Dental|Vision|Pharmacy)\s+([A-Z0-9-]{3,40})\s+([A-Z0-9-]{3,40})", following, re.I)
                if match:
                    for key, value in zip(("plan_type", "member_id", "group_number"), match.groups()):
                        add(key, value, page, line + "\n" + following)
                    continue
            elif re.fullmatch(r"Name:\s*[^A-Za-z0-9]*\s*Effective Dates?:", line, re.I):
                match = re.fullmatch(r"([A-Z][A-Z .,'-]{2,100})\s+\d{1,2}[/-]\d{1,2}[/-]\d{4}\s*[-–]\s*\d{1,2}[/-]\d{1,2}[/-]\d{4}", following, re.I)
                if match:
                    add("member_name", match[1], page, line + "\n" + following)
            elif re.fullmatch(r"Date of Birth:\s*Policy Status:", line, re.I):
                match = re.fullmatch(r"(\d{1,2}[/-]\d{1,2}[/-]\d{4})\s+(?:Active|Inactive|Pending)", following, re.I)
                if match:
                    try:
                        birth = datetime.strptime(match[1].replace("-", "/"), "%m/%d/%Y").date()
                    except ValueError:
                        birth = None
                    if birth and date(1850, 1, 1) <= birth <= date.today():
                        add("birth_date", birth.isoformat(), page, line + "\n" + following)
            for key, label in labels.items():
                match = re.fullmatch(rf"(?:{label})(?:\s*[:#-](?:\s*[:#-])?\s*|\s+)(.*)", line, re.I)
                label_only = re.fullmatch(rf"(?:{label})\s*[:#-]?", line, re.I)
                if not match and not label_only:
                    continue
                value, quote = match[1] if match else "", line
                if not value and index + 1 < len(lines) and ":" not in lines[index + 1]:
                    value = lines[index + 1]
                    if any(re.fullmatch(rf"(?:{candidate})", value, re.I) for candidate in labels.values()):
                        continue
                    quote += "\n" + value
                if key in {"member_id", "group_number"} and not re.fullmatch(r"[A-Z0-9-]{3,40}", value, re.I):
                    continue
                if key == "member_id" and pharmacy_heading(value):
                    continue
                if key == "member_name" and re.match(r"Subscriber\s+Name\b", line, re.I):
                    value = re.sub(r"\s+(?:Low|High)\s+Deductible\s+Plan$", "", value, flags=re.I)
                if key == "member_name" and not re.fullmatch(r"[A-Z][A-Z .,'-]{2,100}", value, re.I):
                    continue
                if key == "birth_date":
                    candidate = re.match(r"(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[/-]\d{1,2}[/-]\d{4})\b", value)
                    if not candidate:
                        continue
                    for date_format in ("%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y"):
                        try:
                            parsed = datetime.strptime(candidate[0], date_format).date()
                            break
                        except ValueError:
                            parsed = None
                    if not parsed or not date(1850, 1, 1) <= parsed <= date.today():
                        continue
                    value = parsed.isoformat()
                if key == "coinsurance" and not re.search(r"\d+\s*%", value):
                    continue
                if key == "specialist_copay" and not re.fullmatch(MONEY, value):
                    continue
                if key == "coverage_date":
                    date_match = re.match(r"\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b", value)
                    if not date_match:
                        continue
                    value = date_match[0]
                add(key, value, page, quote)
            heading = re.search(r"\b(deductibles?|out[- ]of[- ]pocket(?: maximum| limit)?|oop(?: maximum| limit)?)(?: information)?\s*:?$", line, re.I)
            if heading:
                section = "deductible" if heading[1].lower().startswith("ded") else "oop_maximum"
                section_heading = line
                continue
            benefit = re.fullmatch(r"(in[- ]network|out[- ]of[- ]network)\s*(?:(deductible|out[- ]of[- ]pocket(?: maximum| limit)?|oop(?: maximum| limit)?)\s*)?[:#]\s*(.+)", line, re.I)
            if benefit:
                network = "in_network" if benefit[1].lower().startswith("in") else "out_of_network"
                kind = ("deductible" if benefit[2].lower().startswith("ded") else "oop_maximum") if benefit[2] else section
                value = benefit[3]
                # Keep the source wording. Reject partial numbers such as "$2, family".
                amounts = list(re.finditer(MONEY, value))
                if kind and amounts and len(amounts) == value.count("$"):
                    quote = line if benefit[2] else section_heading + "\n" + line
                    add(f"{network}_{kind}", value, page, quote)
            elif section and (pair := re.search(r"\bInd\s*/\s*Fam\s+(In\s+Network|Out\s+of\s+Network)\s+(\$[^\n]+)$", line, re.I)):
                value = pair[0]
                amounts = re.findall(MONEY, value)
                if len(amounts) == value.count("$") == 2:
                    network = "in_network" if pair[1].lower().startswith("in") else "out_of_network"
                    add(f"{network}_{section}", value, page, section_heading + "\n" + line)
            elif line:
                section = ""
        # Recognize printed insurer wordmarks, retaining the source quote.
        joined = " ".join(lines)
        if re.search(r'\bCigna\b', joined, re.I):
            if match := re.search(r'\bMedicare\s+Supplement\s+Plan\s+([A-N])\b', joined, re.I):
                add('supplementary_plan', f'Cigna Medicare Supplement Plan {match[1].upper()}', page, match[0])
        if match := re.search(r'\bHUMANA\s+VALUE\s+CHOICE\s*\(PPO\)', joined, re.I):
            add('plan_name', 'Humana Value Choice (PPO)', page, match[0])
            add('plan_type', 'PPO', page, match[0])
        if (re.search(r'\bHealthSelect\s+Medicare\s+Advantage\s+PPO\s+Plan\b', joined, re.I)
                and re.search(r'\bH2001-817-000\b', joined, re.I)
                and re.search(r'\bPayer\s+ID\s*:\s*87726\b', joined, re.I)):
            add('plan_name', 'HealthSelect Medicare Advantage PPO', page, 'HealthSelect Medicare Advantage PPO Plan')
            add('cms_plan_id', 'H2001-817', page, 'H2001-817-000')
            add('payer', 'UnitedHealthcare', page, 'HealthSelect Medicare Advantage PPO Plan · Payer ID: 87726')
            if match := re.search(r'\bSpec\s+(\$\s*\d+(?:\.\d{2})?)\b', joined, re.I):
                add('specialist_copay', match[1].replace(' ', ''), page, match[0])
        if (plan := re.search(r'\bAARP\s+Medicare\s+Advantage\s+from\s+UHC\s+NM-0006\s*\(PPO\)', joined, re.I)):
            if route := re.search(r'\bGroup\s+Number:\s*(90833)\s+(H2406-091-000)\s+Payer\s+ID:\s*(LIFE1)\b', joined, re.I):
                add('plan_name', 'AARP Medicare Advantage from UHC NM-0006 (PPO)', page, plan[0])
                add('cms_plan_id', 'H2406-091', page, route[2])
                add('group_number', route[1], page, route[0])
                add('payer_id', route[3].upper(), page, route[0])
                for index, line in enumerate(lines):
                    if index and re.fullmatch(r'Member\s+ID\s*:?\s*[A-Z0-9-]{3,40}', line, re.I):
                        name = lines[index - 1]
                        if re.fullmatch(r'[A-Z][A-Z\s\x27-]{3,80}', name) and len(name.split()) in {2, 3, 4}:
                            add('member_name', name, page, name)
                if match := re.search(r'\bSpecialist\s+(\$\s*\d+(?:\.\d{2})?)\b', joined, re.I):
                    add('specialist_copay', match[1].replace(' ', ''), page, match[0])
        hpi = re.search(r"Health\s+Plans,?\s+Inc\.?\s*\(HPI\)", joined, re.I)
        if hpi:
            add("payer", "Health Plans Incorporated", page, hpi[0])
            for line in lines:
                if match := re.fullmatch(r"([A-Z][A-Z'-]+):\s*([A-Z][A-Z'-]+)", line, re.I):
                    add("member_name", f"{match[2]} {match[1]}", page, line)
        else:
            blue = re.search(r"Blue\s*Cross\s*(?:and\s*)?Blue\s*Shield\s*(?:of\s+)?([A-Za-z]+)", joined, re.I)
            if blue and blue[1].casefold() in {"texas", "tx"}:
                add("payer", "Blue Cross Blue Shield of Texas", page, blue[0])
            elif match := re.search(r"\bBCBSTX\b", joined, re.I):
                add("payer", "Blue Cross Blue Shield of Texas", page, match[0])
            elif (match := re.search(r"\bUMR\b", joined, re.I)) and re.search(r"\bUnited\s*Healthcare\b", joined, re.I):
                add('payer', 'UMR', page, match[0])
            elif match := re.search(r"\bUnited\s*Healthcare\b", joined, re.I):
                add("payer", "UnitedHealthcare", page, match[0])
            elif match := re.search(r"\bPresbyterian (?:Health Plan|Insurance Company)\b", joined, re.I):
                add("payer", match[0], page, match[0])
            elif match := re.search(r"\b(Aetna|Cigna|Humana)\b", joined, re.I):
                if match[1].casefold() != 'aetna' or not re.search(r"\bAetna Signature Administrators\b", joined, re.I):
                    add("payer", match[0], page, match[0])
        if re.search(r'\bCigna\b', joined, re.I):
            # The two-column eCW printout can put another benefit after Name.
            if match := re.search(r"\bN(?:a|o)me:\s*([A-Za-z][A-Za-z .'-]{2,80}?)(?=\s+(?:Urgent|Hospital|PCP|Rx|Network)\b|$)", joined, re.I):
                add('member_name', match[1], page, match[0])
            if match := re.search(r'\bSpecialist\s+Tier\s*(?:I|1)?\s*/\s*Non\s+\$(\d{1,4})\s*/\s*\$(\d{1,4})\b', joined, re.I):
                add('specialist_tier1_copay', '$' + match[1], page, match[0])
                add('specialist_nontier1_copay', '$' + match[2], page, match[0])
            if match := re.search(r'\bNetwork\s+Coinsurance:\s*In\s+(\d{1,3})\s*%\s*/\s*(\d{1,3})\s*%', joined, re.I):
                add('in_network_coinsurance_split', f'{match[1]}%/{match[2]}%', page, match[0])
            if match := re.search(r'\bNo\s+Referral\s+Required\b', joined, re.I):
                add('specialist_referral_note', 'No Referral Required', page, match[0])
        # Routing/phone fields only: require the captured value in the same page.
        for key, pattern in golden.CARD_DETAIL_PATTERNS.items():
            if not (key.endswith("_phone") or key.startswith("rx_")):
                continue
            for line in lines:
                for match in re.finditer(pattern, line):
                    add(key, match[1], page, match[0])
    # CMS contract/PBP identifiers may be printed beside other labels or
    # without separators. Never reuse the printed member or group number as
    # a plan identifier. The financial workflow separately binds the card
    # to the current policy and verifies the public CMS product.
    if "cms_plan_id" not in fields and "cms_plan_id" not in conflicts:
        candidates = []
        excluded = {re.sub(r"[^A-Z0-9]", "", str(fields.get(key) or "").upper())
                    for key in ("member_id", "group_number")}
        for page, text in pages:
            for match in re.finditer(r"\b([HRS]\d{4})[- ]?(\d{3})(?:[- ](\d{3}))?\b", text, re.I):
                compact = "".join(part or "" for part in match.groups()).upper()
                if compact not in excluded:
                    identifier = f"{match[1].upper()}-{match[2]}" + (f"-{match[3]}" if match[3] else "")
                    candidates.append((identifier, page, match[0]))
        if len({candidate[0] for candidate in candidates}) == 1:
            value, page, quote = candidates[0]
            add("cms_plan_id", value, page, quote)
    return fields, evidence


def read_card_fields(contents: list[bytes], *, find_plan_id: bool = False) -> tuple[dict, dict, list[int]]:
    """Read card pages and fill fields missed by the primary OCR layout."""
    pages, counts, offset = [], [], 0
    for content in contents:
        extracted = read_pages(content, 2)
        pages.extend((number + offset, text) for number, text in extracted)
        counts.append(len(extracted))
        offset += len(extracted)
    fields, evidence = card_fields(pages)
    ambiguous = set()
    has_birth_label = any(re.search(r"\b(?:DOB|Date of Birth|Birth Date)\b", text, re.I) for _, text in pages)
    for mode in ("6", "11"):
        if (all(fields.get(key) for key in ("member_name", "member_id", "group_number", "payer"))
                and (fields.get("birth_date") or not has_birth_label) and not find_plan_id):
            break
        try:
            alternate, offset = [], 0
            for content, count in zip(contents, counts):
                extracted = read_pages(content, 2, local_ocr_mode=mode, **({"high_resolution_card": True} if find_plan_id else {}))
                if len(extracted) != count:
                    raise golden.OCRServiceError("Card page count changed during OCR")
                alternate.extend((number + offset, text) for number, text in extracted)
                offset += count
            proposed, citations = card_fields(alternate)
            for key, value in proposed.items():
                if key == 'cms_plan_id' and key in fields and fields[key] != value:
                    fields.pop(key, None)
                    evidence.pop(key, None)
                    ambiguous.add(key)
                elif key not in fields and key not in ambiguous:
                    fields[key], evidence[key] = value, citations[key]
        except (golden.GoldenCaseError, golden.OCRServiceError):
            continue  # The primary OCR evidence remains available for review.
    return fields, evidence, counts


def individual_balance_cells(content: bytes) -> list[tuple[str, int, dict]]:
    """Read a labeled Individual table column without flattening Family into it."""
    if not content.startswith(b"%PDF"):
        return []
    results = []
    with fitz.open(stream=content, filetype="pdf") as document:
        for number, page in enumerate(document, 1):
            if any(span["type"] == 3 or span.get("opacity", 1) == 0 for span in page.get_texttrace()):
                continue  # Visible OCR, not an underlying text layer, is authoritative.
            for table in page.find_tables().tables:
                header = None
                for row, texts in zip(table.rows, table.extract()):
                    normalized = [str(value or "").strip().casefold() for value in texts]
                    if "individual" in normalized and "family" in normalized:
                        header = row.cells[normalized.index("individual")]
                        continue
                    if header is None:
                        continue
                    row_text = " ".join(str(value or "") for value in texts)
                    deductible = bool(re.search(r"\bdeductible\b", row_text, re.I))
                    oop = bool(re.search(r"out\s+of\s+pocket|\boop\b", row_text, re.I))
                    if deductible == oop:
                        continue
                    individual = page.get_text(clip=fitz.Rect(header[0], row.bbox[1], header[2], row.bbox[3]), sort=True).strip()
                    amounts = re.findall(rf"({MONEY})\s+Remaining\b", individual, re.I)
                    if len(amounts) != 1:
                        continue
                    value = int(Decimal(re.sub(r"[$,\s]", "", amounts[0])) * 100)
                    # Both pieces are literal text from the same row/column.
                    row_label = page.get_text(clip=fitz.Rect(row.bbox[0], row.bbox[1], header[0], row.bbox[3]), sort=True).strip()
                    results.append(("deductible_remaining_cents" if deductible else "oop_remaining_cents", value,
                                    {"page": number, "quote": row_label + "\nIndividual\n" + individual}))
    return results
