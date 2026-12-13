"""Private S3 multipart uploads for staff issue evidence."""

from __future__ import annotations

import os

import boto3
from botocore.config import Config


PART_MIN = 8 * 1024 * 1024
PART_MAX = 5 * 1024 * 1024 * 1024
MAX_PARTS = 10_000


def _client():
    return boto3.client("s3", region_name=os.getenv("AWS_REGION", "us-east-1"),
                        config=Config(signature_version="s3v4"))


def _bucket() -> str:
    bucket = os.getenv("S3_BUCKET", "").strip()
    if not bucket:
        raise RuntimeError("Issue file storage is not configured.")
    return bucket


def part_size(size: int) -> int:
    # The final part may be smaller; S3 permits at most 10,000 parts.
    return max(PART_MIN, ((size + MAX_PARTS - 1) // MAX_PARTS + PART_MIN - 1) // PART_MIN * PART_MIN)


def part_count(size: int) -> int:
    return (size + part_size(size) - 1) // part_size(size)


def start(key: str, content_type: str) -> str:
    args = {"Bucket": _bucket(), "Key": key, "ContentType": content_type,
            "ServerSideEncryption": "aws:kms"}
    if os.getenv("S3_KMS_KEY_ID"):
        args["SSEKMSKeyId"] = os.environ["S3_KMS_KEY_ID"]
    return _client().create_multipart_upload(**args)["UploadId"]


def sign_part(key: str, upload_id: str, number: int) -> str:
    return _client().generate_presigned_url("upload_part",
        Params={"Bucket": _bucket(), "Key": key, "UploadId": upload_id, "PartNumber": number},
        ExpiresIn=900, HttpMethod="PUT")


def complete(key: str, upload_id: str, parts: list[dict], expected_size: int) -> None:
    client = _client()
    client.complete_multipart_upload(Bucket=_bucket(), Key=key, UploadId=upload_id,
        MultipartUpload={"Parts": parts})
    actual = client.head_object(Bucket=_bucket(), Key=key)["ContentLength"]
    if actual != expected_size:
        client.delete_object(Bucket=_bucket(), Key=key)
        raise ValueError("The uploaded file size did not match. Add the file again.")


def abort(key: str, upload_id: str) -> None:
    _client().abort_multipart_upload(Bucket=_bucket(), Key=key, UploadId=upload_id)


def open_file(key: str):
    return _client().get_object(Bucket=_bucket(), Key=key)["Body"]


def delete(key: str) -> None:
    _client().delete_object(Bucket=_bucket(), Key=key)


def delete_all_versions(key: str) -> None:
    """Permanently remove an issue file, including old versions and delete markers."""
    client = _client()
    bucket = _bucket()
    paginator = client.get_paginator("list_object_versions")
    versions = []
    for page in paginator.paginate(Bucket=bucket, Prefix=key):
        versions.extend(
            {"Key": key, "VersionId": item["VersionId"]}
            for kind in ("Versions", "DeleteMarkers")
            for item in page.get(kind, []) if item["Key"] == key
        )
    for offset in range(0, len(versions), 1000):
        result = client.delete_objects(Bucket=bucket,
            Delete={"Objects": versions[offset:offset + 1000], "Quiet": True})
        if result.get("Errors"):
            raise RuntimeError("S3 did not delete every issue file version")


def signature_ok(key: str, content_type: str) -> bool:
    response = _client().get_object(Bucket=_bucket(), Key=key, Range="bytes=0-31")
    head = response["Body"].read(32)
    if content_type == "application/pdf":
        return head.startswith(b"%PDF-")
    if content_type == "image/png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if content_type == "image/jpeg":
        return head.startswith(b"\xff\xd8\xff")
    if content_type == "image/gif":
        return head.startswith((b"GIF87a", b"GIF89a"))
    if content_type == "image/webp":
        return head.startswith(b"RIFF") and head[8:12] == b"WEBP"
    if content_type == "image/bmp":
        return head.startswith(b"BM")
    if content_type == "image/tiff":
        return head.startswith((b"II*\x00", b"MM\x00*"))
    if content_type in {"image/heic", "image/heif"}:
        return head[4:8] == b"ftyp" and head[8:12] in {
            b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"}
    if content_type in {"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}:
        return head.startswith(b"PK\x03\x04")
    if content_type in {"application/msword", "application/vnd.ms-excel"}:
        return head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
    return False
