"""S3-backed storage for PHI artifacts.

The database stores only object keys and metadata; PDF bytes stay in S3. All
callers run these synchronous boto3 operations in a FastAPI worker thread.
"""

from __future__ import annotations

import json
import os
from hashlib import sha256
from pathlib import PurePath
from uuid import uuid4

import boto3
from botocore.config import Config


S3_BUCKET = os.getenv("S3_BUCKET", "").strip()
S3_PREFIX = os.getenv("S3_PREFIX", "clinicforce").strip("/")
S3_KMS_KEY_ID = os.getenv("S3_KMS_KEY_ID", "").strip()


def enabled() -> bool:
    return bool(S3_BUCKET)


def _safe_segment(value: str) -> str:
    """Keep user-controlled names out of S3 key path traversal and ambiguity."""
    name = PurePath(value).name
    return "".join(char if char.isalnum() or char in "._-" else "_" for char in name) or "file.pdf"


def _key(patient_id: str, artifact_type: str, filename: str) -> str:
    # Do not disclose a patient-entered identifier in S3 paths, CloudTrail, or logs.
    patient_partition = sha256(patient_id.encode("utf-8")).hexdigest()
    return "/".join((S3_PREFIX, "patients", patient_partition, artifact_type, str(uuid4()), _safe_segment(filename)))


def put_patient_pdf(patient_id: str, filename: str, content: bytes, artifact_type: str) -> str:
    if not S3_BUCKET:
        raise RuntimeError("S3_BUCKET must be configured for S3 storage")
    key = _key(patient_id, artifact_type, filename)
    arguments = {
        "Bucket": S3_BUCKET,
        "Key": key,
        "Body": content,
        "ContentType": "application/pdf",
        "ServerSideEncryption": "aws:kms",
    }
    if S3_KMS_KEY_ID:
        arguments["SSEKMSKeyId"] = S3_KMS_KEY_ID
    boto3.client("s3").put_object(**arguments)
    return key


def put_insurance_evidence(case_id: str, filename: str, content: bytes, content_type: str = "application/octet-stream") -> str:
    """Store short-lived insurance evidence under the lifecycle-managed case prefix."""
    if not S3_BUCKET:
        raise RuntimeError("S3_BUCKET must be configured for S3 storage")
    key = "/".join((S3_PREFIX, "insurance-cases", _safe_segment(case_id), str(uuid4()), _safe_segment(filename)))
    arguments = {
        "Bucket": S3_BUCKET, "Key": key, "Body": content, "ContentType": content_type,
        "ServerSideEncryption": "aws:kms",
    }
    if S3_KMS_KEY_ID:
        arguments["SSEKMSKeyId"] = S3_KMS_KEY_ID
    boto3.client("s3").put_object(**arguments)
    return key


def put_insurance_pdf(case_id: str, filename: str, content: bytes) -> str:
    return put_insurance_evidence(case_id, filename, content, "application/pdf")


def put_staff_document(practice_id: str, record_id: str, filename: str, content: bytes, content_type: str = "application/octet-stream") -> str:
    """Durable practice files live outside the short-lived insurance-case lifecycle."""
    if not S3_BUCKET:
        raise RuntimeError("S3_BUCKET must be configured for S3 storage")
    suffix = PurePath(filename).suffix.lower()
    suffix = suffix if suffix in {".pdf", ".png", ".jpg", ".jpeg", ".csv", ".835", ".edi", ".x12", ".txt"} else ".bin"
    key = "/".join((S3_PREFIX, "staff-insurance", sha256(practice_id.encode()).hexdigest(),
                    _safe_segment(record_id), str(uuid4()), "source" + suffix))
    arguments = {"Bucket": S3_BUCKET, "Key": key, "Body": content, "ContentType": content_type,
                 "ServerSideEncryption": "aws:kms"}
    if S3_KMS_KEY_ID:
        arguments["SSEKMSKeyId"] = S3_KMS_KEY_ID
    boto3.client("s3").put_object(**arguments)
    return key


def get_pdf(key: str) -> bytes:
    if not S3_BUCKET:
        raise RuntimeError("S3_BUCKET must be configured for S3 storage")
    response = boto3.client("s3").get_object(Bucket=S3_BUCKET, Key=key)
    return response["Body"].read()


def get_object_bytes(key: str) -> bytes:
    """Read an opaque private object without assuming its content type."""
    if not S3_BUCKET:
        raise RuntimeError("S3_BUCKET must be configured for S3 storage")
    response = boto3.client("s3").get_object(Bucket=S3_BUCKET, Key=key)
    return response["Body"].read()


def verified_json(key: str, digest: str) -> dict | None:
    """Decode a retained payload only when it matches the recorded byte digest."""
    raw = get_object_bytes(key)
    if sha256(raw).hexdigest() != digest:
        return None
    payload = json.loads(raw)
    return payload if isinstance(payload, dict) else None


def owns_staff_document(key: str, practice_id: str, record_id: str) -> bool:
    prefix = "/".join((S3_PREFIX, "staff-insurance", sha256(practice_id.encode()).hexdigest(),
                       _safe_segment(record_id), ""))
    return key.startswith(prefix)


def delete_object(key: str) -> None:
    """Remove an orphaned upload when a later persistence step fails."""
    if S3_BUCKET:
        boto3.client("s3").delete_object(Bucket=S3_BUCKET, Key=key)


def put_shl_payload(manifest_id: str, encrypted_jwe: str) -> str:
    """Store an already-encrypted SHL file for a short-lived signed download."""
    if not S3_BUCKET:
        raise RuntimeError("S3_BUCKET must be configured for oversized SHL files")
    key = "/".join((S3_PREFIX, "shl", f"{manifest_id}.jwe"))
    arguments = {
        "Bucket": S3_BUCKET,
        "Key": key,
        "Body": encrypted_jwe.encode("ascii"),
        "ContentType": "application/jose",
        "ServerSideEncryption": "aws:kms",
    }
    if S3_KMS_KEY_ID:
        arguments["SSEKMSKeyId"] = S3_KMS_KEY_ID
    boto3.client("s3").put_object(**arguments)
    return key


def presign_shl_payload(key: str, expires_in: int = 3600) -> str:
    """Return an SHL file URL valid for no more than the one-hour spec limit."""
    if not S3_BUCKET:
        raise RuntimeError("S3_BUCKET must be configured for oversized SHL files")
    # KMS-encrypted objects require SigV4, including in us-east-1 where the SDK
    # can otherwise select the older S3 presigning format.
    return boto3.client("s3", config=Config(signature_version="s3v4")).generate_presigned_url(
        "get_object",
        Params={"Bucket": S3_BUCKET, "Key": key, "ResponseContentType": "application/jose"},
        ExpiresIn=min(max(expires_in, 1), 3600),
    )
