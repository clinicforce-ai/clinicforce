"""Synthetic IAS adapter and exchange safety checks; no vendor calls."""

import base64
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from app.core.patient_store import PatientProfile
from app.domain.fhir.shares import attach_summary_pdf, build_exchange_bundle
from app.ingestion import prismanet_ias


CLAIMS = {
    "given_name": "Alex", "family_name": "Example", "birthdate": "1980-01-01",
    "address": {"street_address": "1 Test St", "locality": "Testville", "regionality": "NY", "postal_code": "10001"},
    "email": "alex@example.test",
}


class FakeClient:
    def __init__(self, candidate, bundle):
        self.candidate = candidate
        self.bundle = bundle
        self.tokens = []
        self.mismatches = []

    async def discover(self, token, verified_claims, self_asserted, consent_version):
        self.tokens.append(token)
        return [self.candidate]

    async def retrieve(self, token, patient):
        self.tokens.append(token)
        return self.bundle

    async def report_mismatch(self, patient):
        self.mismatches.append(patient)


class AdapterTests(IsolatedAsyncioTestCase):
    async def test_matching_patient_imports_without_persisting_claims_token(self):
        candidate = prismanet_ias.DiscoveredPatient("urn:oid:1.2.3", "remote-1", {
            "given_name": "Alex", "family_name": "Example", "birthdate": "1980-01-01",
            "email": "alex@example.test",
        })
        bundle = {"resourceType": "Bundle", "entry": [
            {"resource": {"resourceType": "Patient", "id": "remote-1", "name": [{"given": ["Alex"], "family": "Example"}], "birthDate": "1980-01-01"}},
            {"resource": {"resourceType": "Condition", "code": {"text": "Asthma"}}},
        ]}
        client = FakeClient(candidate, bundle)
        with patch.object(prismanet_ias.patient_ias, "has_active_consent", return_value=True), patch.object(
            prismanet_ias.patient_ias, "record_event"
        ) as event, patch.object(prismanet_ias.patient_ias_imports, "save") as save:
            count = await prismanet_ias.query("local-1", "synthetic.signed.token", CLAIMS, {}, client)
        self.assertEqual(count, 1)
        self.assertEqual(client.tokens, ["synthetic.signed.token", "synthetic.signed.token"])
        save.assert_called_once_with("local-1", "urn:oid:1.2.3", bundle)
        self.assertNotIn("synthetic.signed.token", repr(save.call_args))
        self.assertEqual([call.args[1] for call in event.call_args_list], ["query_started", "query_completed"])

    async def test_mismatched_responder_is_reported_and_purged(self):
        candidate = prismanet_ias.DiscoveredPatient("urn:oid:1.2.3", "wrong-patient", {
            "given_name": "Jordan", "family_name": "Other", "birthdate": "1980-01-01",
            "email": "alex@example.test",
        })
        client = FakeClient(candidate, {})
        with patch.object(prismanet_ias.patient_ias, "has_active_consent", return_value=True), patch.object(
            prismanet_ias.patient_ias, "record_event"
        ), patch.object(prismanet_ias.patient_ias_imports, "save") as save, patch.object(
            prismanet_ias.patient_ias_imports, "purge"
        ) as purge:
            count = await prismanet_ias.query("local-1", "synthetic.signed.token", CLAIMS, {}, client)
        self.assertEqual(count, 0)
        self.assertEqual(client.mismatches, [candidate])
        purge.assert_called_once_with("local-1", "urn:oid:1.2.3")
        save.assert_not_called()

    async def test_unconfigured_adapter_fails_closed(self):
        with self.assertRaises(prismanet_ias.PrismanetUnavailable):
            await prismanet_ias.query("local-1", "synthetic.signed.token", CLAIMS, {})


class BundleTests(TestCase):
    def test_duplicates_conflicts_pdf_and_no_unsupported_identity_assertions(self):
        profile = PatientProfile("local-1", given_name="Alex", family_name="Example", birth_date="1980-01-01", administrative_gender=None)
        def imported(hcid, status):
            return {"source_hcid": hcid, "fhir_bundle": {"entry": [{"resource": {
                "resourceType": "Condition", "code": {"text": "Asthma"},
                "clinicalStatus": {"coding": [{"code": status}]},
            }}]}}
        bundle = build_exchange_bundle("local-1", [], [], profile=profile, ecw_compat=True,
            tefca_imports=[imported("urn:oid:1", "active"), imported("urn:oid:2", "active"), imported("urn:oid:3", "resolved")])
        conditions = [item["resource"] for item in bundle["entry"] if item["resource"]["resourceType"] == "Condition"]
        self.assertEqual(len(conditions), 2)
        source_hcids = {extension["valueUri"] for extension in conditions[0]["extension"] if extension["url"].endswith("source-hcid")}
        self.assertEqual(source_hcids, {"urn:oid:1", "urn:oid:2"})
        self.assertTrue(all(any(tag["code"] == "conflict" for tag in item["meta"]["tag"]) for item in conditions))
        self.assertNotIn("security", bundle["entry"][0]["resource"].get("meta", {}))
        self.assertTrue(bundle["timestamp"].endswith("Z"))
        attach_summary_pdf(bundle, "local-1", b"%PDF-synthetic")
        pdf = bundle["entry"][-1]["resource"]["content"][0]["attachment"]
        self.assertEqual(base64.b64decode(pdf["data"]), b"%PDF-synthetic")
