"""Fast, content-bound classification for compact eCW card packets."""

import asyncio
import re
from threading import BoundedSemaphore, Event

import fitz

from app.insurance import golden


# A scan can decode multiple large images. Serialize OCR across concurrent requests in this worker.
CARD_INSPECTION_LOCK = BoundedSemaphore(1)


async def inspect_card_in_worker(operation, *args, **kwargs):
    """Use the shared decoding/OCR memory bound even if the requester times out."""
    cancelled = Event()

    def run():
        if not CARD_INSPECTION_LOCK.acquire(timeout=30):
            raise TimeoutError("Insurance-card decoder is busy")
        try:
            if cancelled.is_set():
                raise TimeoutError("Insurance-card inspection was cancelled")
            return operation(*args, **kwargs)
        finally:
            CARD_INSPECTION_LOCK.release()

    try:
        return await asyncio.to_thread(run)
    except asyncio.CancelledError:
        cancelled.set()
        raise

_MEMBER_LABEL = re.compile(r'\b(?:member|subscriber|participant|identification|medicare)\s*(?:id|number|no\.?|#)\b', re.I)
_PAYER_CUE = re.compile(r'\b(?:insurance|health\s*plan|medicare|medicaid|coverage|payer|rx\s*(?:bin|pcn))\b', re.I)
_CARD_HEADING = re.compile(r'\b(?:insurance|member|health\s*plan|medicare)\s*(?:id\s*)?cards?\b', re.I)
_NON_CARD = re.compile(r'\b(?:explanation of benefits|remittance|eligibility response|clinical summary|progress note)\b', re.I)


def insurance_document_hint(row: dict, attachment: dict) -> bool:
    """Use an insurance-related document label only as supporting evidence."""
    label = ' '.join(str(value or '') for value in
                     (row.get('description'), (row.get('type') or {}).get('text'), attachment.get('title')))
    return bool(_PAYER_CUE.search(label) and not _NON_CARD.search(label))


def scanned_card_pages(document: fitz.Document, content: bytes, *, hint: bool) -> list[tuple[int | None, bytes]] | None:
    """Recognize insurance identity scans even on full-size PDF pages."""
    if not 1 <= document.page_count <= 40:
        return None
    found = []
    inspected = False
    failed = False
    for number, page in enumerate(document):
        images = [item for item in page.get_image_info(xrefs=True) if item['xref'] > 0
                  and fitz.Rect(item['bbox']).get_area() >= page.rect.get_area() * golden.MIN_OCR_IMAGE_COVERAGE]
        if not images:
            continue
        inspected = True
        image = max(images, key=lambda item: fitz.Rect(item['bbox']).get_area())
        try:
            if image["width"] * image["height"] > golden.MAX_PIXELS:
                raise golden.GoldenCaseError("The insurance-card image is too large")
            text = page.get_text(sort=True) + '\n' + golden._image_text(
                document.extract_image(image['xref'])['image'])
        except (golden.GoldenCaseError, golden.OCRServiceError):
            failed = True
            continue
        legacy_scan = (re.search(r'\bparticipant\s*id\s*#?\s*:', text, re.I)
                       and re.search(r'\bgroup\s*id\s*no\.?\s*:', text, re.I)
                       and golden._card_fields(text).get('member_name')
                       and sum(bool(re.search(cue, text, re.I)) for cue in
                               (r'\btype of coverage\b', r'\bmedical network\b',
                                r'\bpharmacy plan\b', r'\brx\s*bin\b')) >= 2)
        if (_MEMBER_LABEL.search(text) and _PAYER_CUE.search(text)
                and (_CARD_HEADING.search(text) or hint or legacy_scan) and not _NON_CARD.search(text)):
            if document.page_count <= 2:
                return [(None, content)]
            with fitz.open() as card_page:
                card_page.insert_pdf(document, from_page=number, to_page=number)
                found.append((number, card_page.tobytes()))
            if document.page_count > 4:
                return found
    if found:
        return found
    if failed:
        raise golden.OCRServiceError('Scanned document OCR is incomplete')
    return [] if inspected else None


def compact_card_packet(document: fitz.Document) -> bool:
    """Accept a short PDF only when its text and every page support a card scan."""
    if not 1 <= document.page_count <= 4:
        return False
    text = '\n'.join(page.get_text(sort=True) for page in document)
    member = re.search(r'\b(?:member\s*(?:id|number)|medicare\s*(?:number|no\.?))\b', text, re.I)
    plan = re.search(r'\b(?:health\s*plan|insurance|medicare|medicaid|pdp|rx\s*(?:bin|pcn))\b', text, re.I)
    return bool(member and plan and all(any(
        image['height'] > 0 and 1.2 <= image['width'] / image['height'] <= 2.5
        and fitz.Rect(image['bbox']).get_area() >= page.rect.get_area() * .03
        for image in page.get_image_info(xrefs=True)
    ) for page in document))


def generic_priority(mime: str, data: bytes, *, hint: bool = False) -> int:
    """Put compact card packets before OCR candidates and defer long PDFs."""
    if mime.startswith('image/'):
        return 4 if hint else 2
    try:
        with fitz.open(stream=data, filetype='pdf') as document:
            if document.page_count > 4:
                return 0
            if compact_card_packet(document):
                return 3
            image_scan = any(fitz.Rect(image['bbox']).get_area() >= page.rect.get_area() * golden.MIN_OCR_IMAGE_COVERAGE
                             for page in document for image in page.get_image_info(xrefs=True))
            return (4 if hint else 2) if image_scan else 1
    except (fitz.FileDataError, fitz.EmptyFileError, ValueError):
        return 1
