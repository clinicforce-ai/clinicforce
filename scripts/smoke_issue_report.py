"""Exercise one synthetic staging issue through private S3 upload and retrieval."""

import json
import urllib.error
import urllib.request
from uuid import uuid4


def synthetic_pdf() -> bytes:
    stream = b"BT /F1 12 Tf 72 720 Td (Synthetic ClinicForce issue evidence) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    document = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, 1):
        offsets.append(len(document))
        document.extend(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    start = len(document)
    document.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        document.extend(f"{offset:010d} 00000 n \n".encode())
    document.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode())
    return bytes(document)


def upload_evidence(base: str, request, prefix: str, evidence: bytes, filename: str,
                    *, for_update: bool = False) -> str:
    started = json.loads(request(prefix + "/files", "POST", {
        "filename": filename, "size_bytes": len(evidence), "for_update": for_update
    }, expected=201))
    if started["part_count"] != 1:
        raise RuntimeError("Synthetic issue file unexpectedly needs multiple parts")
    file_id = started["id"]
    signed = json.loads(request(prefix + f"/files/{file_id}/parts/1", "POST", {}))["url"]
    try:
        preflight = urllib.request.Request(signed, method="OPTIONS", headers={
            "Origin": base, "Access-Control-Request-Method": "PUT"
        })
        with urllib.request.urlopen(preflight, timeout=30) as response:
            if response.headers.get("Access-Control-Allow-Origin") != base:
                raise RuntimeError("Staging issue upload CORS origin is missing")
        upload = urllib.request.Request(signed, data=evidence, method="PUT", headers={"Origin": base})
        with urllib.request.urlopen(upload, timeout=30) as response:
            etag = response.headers.get("ETag")
            if not etag or "etag" not in response.headers.get("Access-Control-Expose-Headers", "").lower():
                raise RuntimeError("Staging issue upload ETag is not exposed to the browser")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Staging issue S3 upload returned HTTP {exc.code}") from None
    except urllib.error.URLError:
        raise RuntimeError("Staging issue S3 upload could not connect") from None
    request(prefix + f"/files/{file_id}/complete", "POST", {
        "parts": [{"part_number": 1, "etag": etag}]
    })
    return file_id


def exercise(base: str, request) -> None:
    evidence = synthetic_pdf()
    issue_id = None
    try:
        issue = json.loads(request("/api/staff/prebooking-issues", "POST", {
            "subject": "Synthetic release check", "description": "Synthetic PDF upload and retrieval check."
        }, expected=201))
        issue_id = issue["id"]
        prefix = f"/api/staff/prebooking-issues/{issue_id}"
        file_id = upload_evidence(base, request, prefix, evidence, "synthetic-release-check.pdf")
        submitted = json.loads(request(prefix + "/submit", "POST", {}))
        if submitted["status"] != "submitted":
            raise RuntimeError("Synthetic issue did not submit")
        downloaded = request(prefix + f"/files/{file_id}/download")
        if downloaded != evidence:
            raise RuntimeError("Staging issue PDF download differs from uploaded bytes")
        print("PASS synthetic issue PDF S3 CORS, upload, submit and authenticated download", flush=True)
        reply_file = upload_evidence(base, request, prefix, evidence, "synthetic-reply.pdf", for_update=True)
        try:
            request(prefix + f"/files/{reply_file}/download")
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
        else:
            raise RuntimeError("An unpublished comment attachment was downloadable")
        payload = {"body": "Synthetic issue reply", "file_ids": [reply_file], "comment_id": str(uuid4())}
        reply = json.loads(request(prefix + "/updates", "POST", payload, expected=201))
        retry = json.loads(request(prefix + "/updates", "POST", payload, expected=201))
        detail = json.loads(request(prefix))
        if (reply["id"] != retry["id"] or len(detail["updates"]) != 1
                or detail["updates"][0]["author_role"] != "staff"
                or detail["updates"][0]["files"][0]["id"] != reply_file):
            raise RuntimeError("Synthetic issue comment or retry did not persist correctly")
        if request(prefix + f"/files/{reply_file}/download") != evidence:
            raise RuntimeError("Staging comment PDF download differs from uploaded bytes")
        if request(prefix + f"/files/{reply_file}/preview") != evidence:
            raise RuntimeError("Staging comment PDF preview differs from uploaded bytes")
        print("PASS synthetic issue comment attachment, private staging, retry, download and preview", flush=True)
    finally:
        if issue_id:
            request(f"/api/staff/prebooking-issues/{issue_id}", "DELETE", expected=204)
            print("PASS synthetic issue and file cleanup", flush=True)
