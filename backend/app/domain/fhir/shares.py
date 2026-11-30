"""FHIR bundle assembly for SMART Health Link shares."""

import base64
import json
from datetime import datetime, timezone
from typing import Any

from app.core.patient_store import PatientProfile
from app.api.settings import FHIR_VERIFICATION_TAG_SYSTEM

from .bundles import combine_document_bundles
from .patient import exchange_patient, patient_reference
from .resources import prepare_exchange_resource
from .tags import append_meta_tag, tag_resource_source


def uploaded_document_reference(document: Any, patient_id: str) -> dict[str, Any]:
    """Build a private metadata reference; never include it in an exchange bundle."""
    reference = {
        "resourceType": "DocumentReference",
        "id": f"uploaded-document-{document.id}",
        "status": "current",
        "subject": patient_reference(patient_id),
        "type": {"text": "Patient-uploaded clinical document"},
        "date": document.uploaded_at,
        "description": "Patient-uploaded PDF; metadata only. Clinician reconciliation required.",
        "content": [{"attachment": {"contentType": "application/pdf", "title": document.filename}}],
    }
    tag_resource_source(reference, "document-extracted")
    return reference


def build_exchange_bundle(
    patient_id: str,
    documents: list[Any],
    records: list[Any],
    epic_bundle: dict[str, Any] | None = None,
    profile: PatientProfile | None = None,
    ecw_compat: bool = False,
    tefca_imports: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a collection containing only transport-safe clinical resources."""
    entries = [{"resource": exchange_patient(patient_id, profile, epic_bundle)}]
    _append_persisted_entries(entries, documents, patient_id, "document-extracted")
    _append_persisted_entries(entries, records, patient_id, "patient-entered")
    if epic_bundle:
        _append_epic_entries(entries, epic_bundle, patient_id)
    for imported in tefca_imports or []:
        _append_tefca_entries(entries, imported, patient_id)
    # The compatibility argument remains for existing callers; it must not
    # manufacture an ID.me assurance assertion.
    _reconcile_entries(entries)
    return {
        "resourceType": "Bundle", "type": "collection",
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "entry": entries,
    }


def attach_summary_pdf(bundle: dict[str, Any], patient_id: str, pdf_bytes: bytes) -> None:
    """Add the rendered report itself to the encrypted FHIR snapshot."""
    if not pdf_bytes.startswith(b"%PDF-"):
        raise ValueError("Rendered report is not a PDF")
    bundle["entry"].append({"resource": {
        "resourceType": "DocumentReference", "id": "clinicforce-share-summary",
        "status": "current", "subject": patient_reference(patient_id),
        "date": bundle["timestamp"],
        "type": {"text": "ClinicForce patient-authorized clinical summary"},
        "content": [{"attachment": {
            "contentType": "application/pdf", "title": "ClinicForce clinical summary.pdf",
            "data": base64.b64encode(pdf_bytes).decode("ascii"),
            "size": len(pdf_bytes),
        }}],
    }})


def _reconcile_entries(entries: list[dict[str, Any]]) -> None:
    """Merge byte-equivalent facts; retain and mark differing clinical states."""
    seen: dict[str, dict[str, Any]] = {}
    by_code: dict[str, list[dict[str, Any]]] = {}
    kept: list[dict[str, Any]] = []
    for entry in entries:
        resource = entry["resource"]
        if resource.get("resourceType") == "Patient":
            kept.append(entry)
            continue
        if resource.get("resourceType") == "DocumentReference":
            # Remote and uploaded references carry neither PDF bytes nor a
            # share-safe URL. Their clinical extracts remain as separate facts.
            continue
        clinical = {key: value for key, value in resource.items() if key not in {"id", "meta", "extension"}}
        fingerprint = json.dumps(clinical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        previous = seen.get(fingerprint)
        if previous is not None:
            original_tags = previous.setdefault("meta", {}).setdefault("tag", [])
            for tag in resource.get("meta", {}).get("tag", []):
                if not any(isinstance(existing, dict) and existing.get("system") == tag.get("system") and existing.get("code") == tag.get("code") for existing in original_tags):
                    original_tags.append(tag)
            original_extensions = previous.setdefault("extension", [])
            for extension in resource.get("extension", []):
                if extension not in original_extensions:
                    original_extensions.append(extension)
            continue
        code_field = {
            "Condition": "code", "AllergyIntolerance": "code",
            "MedicationRequest": "medicationCodeableConcept",
            "MedicationStatement": "medicationCodeableConcept",
        }.get(resource.get("resourceType"))
        coded = resource.get(code_field) if code_field else None
        if isinstance(coded, dict) and coded:
            key = json.dumps([resource["resourceType"], coded], sort_keys=True)
            for other in by_code.get(key, []):
                if _clinical_status(other) != _clinical_status(resource):
                    for conflicting in (other, resource):
                        append_meta_tag(
                            conflicting, FHIR_VERIFICATION_TAG_SYSTEM, "conflict",
                            "Different clinical status across shared sources; clinician review required",
                        )
            by_code.setdefault(key, []).append(resource)
        seen[fingerprint] = resource
        kept.append(entry)
    entries[:] = kept


def _clinical_status(resource: dict[str, Any]) -> str:
    value = resource.get("clinicalStatus") if resource.get("resourceType") in {"Condition", "AllergyIntolerance"} else resource.get("status")
    return json.dumps(value, sort_keys=True)


def _append_tefca_entries(entries: list[dict], imported: dict[str, Any], patient_id: str) -> None:
    bundle = imported.get("fhir_bundle", {})
    for entry in bundle.get("entry", []):
        resource = entry.get("resource") if isinstance(entry, dict) else None
        if not isinstance(resource, dict) or resource.get("resourceType") == "Patient":
            continue
        prepared = prepare_exchange_resource(
            resource, patient_id, "tefca-prismanet", imported.get("source_hcid")
        )
        if prepared is not None:
            prepared.setdefault("extension", []).append({
                "url": "https://clinicforce.example/fhir/StructureDefinition/source-hcid",
                "valueUri": imported["source_hcid"],
            })
            entries.append({"resource": prepared})


def _append_persisted_entries(entries: list[dict], items: list[Any], patient_id: str, source: str) -> None:
    for item in items:
        bundles = combine_document_bundles([item]) if source == "document-extracted" else combine_document_bundles([], [item])
        for entry in bundles["entry"]:
            resource = entry.get("resource") if isinstance(entry, dict) else None
            if isinstance(resource, dict):
                prepared = prepare_exchange_resource(resource, patient_id, source)
                if prepared is not None:
                    entries.append({"resource": prepared})


def _append_epic_entries(entries: list[dict], bundle: dict[str, Any], patient_id: str) -> None:
    for entry in bundle.get("entry", []):
        resource = entry.get("resource") if isinstance(entry, dict) else None
        if not isinstance(resource, dict) or resource.get("resourceType") == "Patient":
            continue
        prepared = prepare_exchange_resource(resource, patient_id, "epic-mychart")
        if prepared is not None:
            entries.append({"resource": prepared})
