"""Patient IAS consent route boundaries with synthetic state."""

import unittest
from unittest.mock import patch

import httpx

from app.api.routers import tefca
from app.main import app


class ConsentRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8000")

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_grant_requires_origin_current_notice_and_available_transport(self):
        body = {"accepted": True, "notice_version": tefca.patient_ias.NOTICE_VERSION}
        with patch.object(tefca, "_authenticate", return_value="synthetic-patient"), patch.object(
            tefca.patient_ias, "available", return_value=True
        ), patch.object(tefca.patient_ias, "grant") as grant, patch.object(
            tefca.patient_ias, "status", return_value={"consented": True, "events": []}
        ), patch.object(tefca.patient_ias_imports, "list_summaries", return_value=[]):
            no_origin = await self.client.post("/api/patient/tefca/consent", json=body)
            wrong_version = await self.client.post("/api/patient/tefca/consent", json={**body, "notice_version": "old"}, headers={"Origin": "http://localhost:8000"})
            accepted = await self.client.post("/api/patient/tefca/consent", json=body, headers={"Origin": "http://localhost:8000"})
        self.assertEqual(no_origin.status_code, 403)
        self.assertEqual(wrong_version.status_code, 409)
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(accepted.headers["cache-control"], "no-store")
        grant.assert_called_once_with("synthetic-patient", tefca.patient_ias.NOTICE_VERSION)

    async def test_revocation_works_when_adapter_is_unavailable(self):
        with patch.object(tefca, "_authenticate", return_value="synthetic-patient"), patch.object(
            tefca.patient_ias, "available", return_value=False
        ), patch.object(tefca.patient_ias, "revoke") as revoke, patch.object(
            tefca.patient_ias, "status", return_value={"consented": False, "events": []}
        ), patch.object(tefca.patient_ias_imports, "list_summaries", return_value=[]):
            response = await self.client.delete("/api/patient/tefca/consent", headers={"Origin": "http://localhost:8000"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["consented"])
        revoke.assert_called_once_with("synthetic-patient")
