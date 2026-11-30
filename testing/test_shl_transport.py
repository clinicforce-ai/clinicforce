"""SHL transport conformance and PIN-brute-force protections."""

from __future__ import annotations

import base64
import json
import sys
import threading
import unittest
from urllib.parse import parse_qs, urlsplit
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.core import patient_store  # noqa: E402
from app.core.shl import create_shl_uri, encrypt_bundle, generate_symmetric_key, hash_pin  # noqa: E402
from app.api.services.sharing import create_upload_shl  # noqa: E402
from app.core import object_store  # noqa: E402
from app.core import patient_records  # noqa: E402


class _Result:
    def __init__(self, row: dict[str, object] | None) -> None:
        self._row = row

    def fetchone(self) -> dict[str, object] | None:
        return self._row


class _ManifestConnection:
    """A thread-safe narrow fake for the SQL used by verify_manifest_pin()."""

    def __init__(self, hashed_pin: str | None) -> None:
        self.lock = threading.Lock()
        self.row: dict[str, object] = {
            "patient_id": "patient-1",
            "encrypted_jwe": "encrypted",
            "hashed_pin": hashed_pin,
            "failed_pin_attempts": 0,
            "revoked_at": None,
        }

    def __enter__(self) -> "_ManifestConnection":
        self.lock.acquire()
        return self

    def __exit__(self, *_args: object) -> None:
        self.lock.release()

    def execute(self, query: str, params: tuple[object, ...]) -> _Result:
        if query.lstrip().startswith("SELECT"):
            if self.row["revoked_at"] is not None:
                return _Result(None)
            return _Result(dict(self.row))
        if query.lstrip().startswith("UPDATE shl_manifests"):
            maximum = int(params[0])
            self.row["failed_pin_attempts"] = int(self.row["failed_pin_attempts"]) + 1
            if int(self.row["failed_pin_attempts"]) >= maximum:
                self.row["revoked_at"] = str(params[1])
            return _Result({"failed_pin_attempts": self.row["failed_pin_attempts"]})
        raise AssertionError(query)


class ShlTransportTests(unittest.TestCase):
    def test_new_direct_qr_has_get_only_url_and_pin_qr_keeps_manifest_url(self) -> None:
        def make_uri(require_passcode: bool) -> dict[str, object]:
            uri, _, _ = create_upload_shl(
                patient_id="synthetic-patient", fhir_bundle={"resourceType": "Bundle", "entry": []},
                passcode="1234" if require_passcode else None,
                source="local" if require_passcode else "ecw_compat",
                require_passcode=require_passcode, public_base_url="https://app.example",
                ttl_seconds=3600, generate_key=generate_symmetric_key,
                encrypt_bundle=encrypt_bundle, hash_pin=hash_pin,
                create_manifest=lambda *_args: "A" * 43,
                create_uri=create_shl_uri, generate_qr=lambda _uri: "synthetic-qr",
            )
            encoded = uri.split("shlink:/", 1)[1]
            return json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))

        direct = make_uri(False)
        protected = make_uri(True)
        self.assertEqual(direct["url"], "https://app.example/manifest/direct/" + "A" * 43)
        self.assertEqual(direct["flag"], "U")
        self.assertEqual(protected["url"], "https://app.example/manifest/" + "A" * 43)
        self.assertEqual(protected["flag"], "P")

    def test_download_url_uses_kms_compatible_sigv4_and_at_most_one_hour(self):
        import boto3
        create_client = boto3.client
        def synthetic_client(service, **kwargs):
            return create_client(service, region_name='us-east-1',
                                 aws_access_key_id='synthetic-access',
                                 aws_secret_access_key='synthetic-secret', **kwargs)
        with patch.object(object_store, 'S3_BUCKET', 'synthetic-share-bucket'), \
             patch.object(object_store.boto3, 'client', side_effect=synthetic_client):
            url = object_store.presign_shl_payload('synthetic.jwe', expires_in=7200)
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query['X-Amz-Algorithm'], ['AWS4-HMAC-SHA256'])
        self.assertEqual(query['X-Amz-Expires'], ['3600'])
        self.assertNotIn('AWSAccessKeyId', query)

    def test_manifest_tokens_are_43_character_base64url_256_bit_values(self) -> None:
        tokens = {patient_store.generate_manifest_token() for _ in range(20)}
        self.assertEqual(len(tokens), 20)
        for token in tokens:
            self.assertRegex(token, r"^[A-Za-z0-9_-]{43}$")

    def test_jwe_uses_required_shl_headers(self) -> None:
        key = generate_symmetric_key()
        key_bytes = base64.urlsafe_b64decode(key + "=" * (-len(key) % 4))
        encrypted = encrypt_bundle({"resourceType": "Bundle", "entry": []}, key_bytes)
        header = json.loads(base64.urlsafe_b64decode(encrypted.split(".", 1)[0] + "=="))
        self.assertEqual(header, {"alg": "dir", "enc": "A256GCM", "cty": "application/fhir+json"})

    def test_shlink_payload_is_versioned_and_carries_expiry(self) -> None:
        uri = create_shl_uri("https://app.example/manifest/" + "A" * 43, generate_symmetric_key(), "ClinicForce records", 1_800_000_000)
        encoded = uri.removeprefix("shlink:/")
        payload = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        self.assertEqual(payload["v"], 1)
        self.assertEqual(payload["flag"], "P")
        self.assertEqual(payload["exp"], 1_800_000_000)

    def test_viewer_wrapped_shlink_keeps_the_standard_payload_in_the_fragment(self) -> None:
        uri = create_shl_uri(
            "https://app.example/manifest/" + "A" * 43,
            generate_symmetric_key(),
            "ClinicForce records",
            1_800_000_000,
            viewer_url="https://viewer.example/",
        )
        viewer_url, shlink_uri = uri.split("#", 1)
        self.assertEqual(viewer_url, "https://viewer.example/")
        self.assertTrue(shlink_uri.startswith("shlink:/"))
        encoded = shlink_uri.removeprefix("shlink:/")
        payload = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        self.assertEqual(payload["url"], "https://app.example/manifest/" + "A" * 43)
        self.assertEqual(payload["flag"], "P")

    def test_no_pin_shlink_is_a_bare_direct_file_uri(self) -> None:
        uri = create_shl_uri(
            "https://app.example/manifest/" + "A" * 43,
            generate_symmetric_key(),
            "ClinicForce eClinicalTouch test",
            1_800_000_000,
            require_passcode=False,
        )
        self.assertTrue(uri.startswith("shlink:/"))
        self.assertNotIn("#", uri)
        encoded = uri.removeprefix("shlink:/")
        payload = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        self.assertEqual(payload["v"], 1)
        self.assertEqual(payload["flag"], "U")
        self.assertEqual(payload["exp"], 1_800_000_000)

    def test_no_pin_manifest_resolves_without_consuming_a_pin_attempt(self) -> None:
        connection = _ManifestConnection(None)
        with patch("app.core.patient_store._connection", return_value=connection):
            manifest = patient_store.verify_manifest_pin("A" * 43, "")
        self.assertEqual(manifest["encrypted_jwe"] if manifest else None, "encrypted")
        self.assertEqual(connection.row["failed_pin_attempts"], 0)

    def test_direct_file_fetch_is_scoped_to_active_ecw_shares_and_audited(self) -> None:
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.execute.side_effect = [_Result({"encrypted_jwe": "synthetic-jwe"}), _Result(None)]
        with patch("app.core.patient_records._connection", return_value=connection):
            payload = patient_records.get_direct_shl_payload("synthetic-token", "NMCT")
        self.assertEqual(payload, "synthetic-jwe")
        select, audit = connection.execute.call_args_list
        self.assertIn("source = 'ecw_compat'", select.args[0])
        self.assertIn("hashed_pin IS NULL", select.args[0])
        self.assertIn("revoked_at IS NULL", select.args[0])
        self.assertIn("expires_at", select.args[0])
        self.assertEqual(audit.args[1][:2], ("synthetic-token", "NMCT"))

        unavailable = MagicMock()
        unavailable.__enter__.return_value = unavailable
        unavailable.execute.return_value = _Result(None)
        with patch("app.core.patient_records._connection", return_value=unavailable):
            self.assertIsNone(patient_records.get_direct_shl_payload("synthetic-token", "NMCT"))
        unavailable.execute.assert_called_once()

    def test_lifetime_pin_limit_is_not_reset_by_a_success_and_is_race_safe(self) -> None:
        connection = _ManifestConnection(hash_pin("1234"))
        results: list[int | None] = []
        results_lock = threading.Lock()

        def attempt() -> None:
            try:
                patient_store.verify_manifest_pin("A" * 43, "0000")
                result: int | None = None
            except patient_store.InvalidManifestPin as exc:
                result = exc.remaining_attempts
            with results_lock:
                results.append(result)

        with patch("app.core.patient_store._connection", return_value=connection):
            workers = [threading.Thread(target=attempt) for _ in range(10)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()

            self.assertEqual(connection.row["failed_pin_attempts"], patient_store.MANIFEST_PIN_MAX_ATTEMPTS)
            self.assertIsNotNone(connection.row["revoked_at"])
            self.assertEqual(sorted(result for result in results if result is not None), [0, 1, 2, 3, 4])
            self.assertEqual(sum(result is None for result in results), 5)
            self.assertIsNone(patient_store.verify_manifest_pin("A" * 43, "1234"))
