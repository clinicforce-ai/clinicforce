"""Request and response contracts for pre-booking and its eligibility tools."""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import Field, StrictBool, StrictFloat, StrictInt, StrictStr, field_validator, model_validator

from app.api.schemas.commercial import BillingProtectionInput
from app.api.schemas.prebooking_medicare import PrebookingMedicareScheduling, PrebookingPayerAnswerVerification
from app.api.schemas.staff import Model


class PrebookingEligibility(Model):
    """Prospective-person eligibility inquiry; it creates no clinic patient."""

    payer_id: str = Field(min_length=1, max_length=100, description="Stedi payer ID selected from the payer directory")
    given_name: str = Field(min_length=1, max_length=100)
    family_name: str = Field(min_length=1, max_length=100)
    birth_date: date
    member_id: str = Field(default="", max_length=80, description="Optional; some payers require it to identify coverage")

    @field_validator("given_name", "family_name", "member_id")
    @classmethod
    def no_control_characters(cls, value: str) -> str:
        if any(ord(char) < 32 for char in value):
            raise ValueError("Remove control characters from insurance details")
        return value

    @field_validator("birth_date")
    @classmethod
    def plausible_birth_date(cls, value: date) -> date:
        if not date(1850, 1, 1) <= value <= date.today():
            raise ValueError("Enter a valid birth date that is not in the future")
        return value

class PrebookingPayerOption(Model):
    id: str
    name: str
    eligibility_support: Literal["NOT_SUPPORTED"] | None = Field(default=None, description="When present, Stedi cannot check this payer's eligibility; selecting it can show only clinic pricing until an electronic benefit route exists")


class PrebookingOptions(Model):
    payers: list[PrebookingPayerOption]


class PrebookingDiscoveryRequest(Model):
    """Unsaved demographic search before a prospective patient is in eCW."""

    given_name: str = Field(min_length=1, max_length=100)
    family_name: str = Field(min_length=1, max_length=100)
    birth_date: date
    member_id: str = Field(default="", max_length=80, description="Optional card ID used to reject a conflicting discovery match")
    service_date: date | None = Field(default=None, description="Tentative visit date; defaults to today")
    network_context_id: str | None = Field(default=None, max_length=100)
    appointment_id: str | None = Field(default=None, max_length=120,
        description="Optional existing eCW appointment key. Verified payments and approvals require this exact visit.")
    discovery_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,200}$",
        description="Resume a pending Stedi discovery without submitting another paid search")

    @field_validator("given_name", "family_name", "member_id")
    @classmethod
    def clean_identity(cls, value: str) -> str:
        if any(ord(char) < 32 for char in value) or not value.strip() and value != "":
            raise ValueError("Enter a valid patient name or member ID")
        return value.strip()

    @field_validator("birth_date")
    @classmethod
    def plausible_birth_date(cls, value: date) -> date:
        if not date(1850, 1, 1) <= value <= date.today():
            raise ValueError("Enter a valid birth date that is not in the future")
        return value


class PrebookingRecoveryRequest(Model):
    """One bounded identity-recovery 270; each call makes at most one payer inquiry."""

    payer_id: str = Field(min_length=1, max_length=100)
    given_name: str = Field(min_length=1, max_length=100)
    family_name: str = Field(min_length=1, max_length=100)
    birth_date: date
    member_id: str = Field(min_length=1, max_length=80)
    variant: Literal['full', 'without_member', 'without_birth_date'] = 'full'


class PrebookingRecoveryResponse(Model):
    status: Literal['matched', 'unresolved', 'unavailable']
    check_id: str | None = None
    error_codes: list[str] = Field(default_factory=list)
    given_name: str | None = None
    family_name: str | None = None
    message: str


class PrebookingDiscoveryResponse(Model):
    status: Literal["matched", "no_match", "multiple", "pending", "unavailable"]
    message: str
    discovery_id: str | None = None
    payer_id: str | None = None
    payer_name: str | None = None
    member_id: str | None = None
    relationship: Literal["self", "dependent"] | None = None
    subscriber_given_name: str | None = None
    subscriber_family_name: str | None = None
    subscriber_birth_date: date | None = None
    payer_eligibility_support: Literal["NOT_SUPPORTED"] | None = None


class PrebookingResult(Model):
    """Payer rejection is separate from inactive coverage and an unanswered inquiry."""
    status: Literal["active_today", "inactive_today", "needs_review", "payer_rejected"]
    message: str
    checked_at: datetime
    checked_on: date
    payer: str
    check_id: str | None
    coverage_start: date | None
    coverage_end: date | None


class PrebookingPlanRequest(Model):
    """Reason-only clinical planning before any payer transaction."""

    reason: str = Field(default="", max_length=800, description="Optional visit reason; explicit planned procedure codes improve service planning")
    visit_type: Literal["new", "established", "unknown"] = "unknown"

    @field_validator("reason")
    @classmethod
    def valid_reason(cls, value: str) -> str:
        if any(ord(char) < 32 and char not in "\n\t" for char in value):
            raise ValueError("Remove control characters from the visit reason")
        return value


class PrebookingSelectedService(Model):
    code: str = Field(pattern=r"^(?:[0-9]{5}|[A-Z][0-9]{4}|[0-9]{4}[A-Z])$")
    units: int = Field(ge=1, le=10000, strict=True)
    modifiers: list[str] = Field(default_factory=list, max_length=4,
        description="Validated billing modifiers for exact fee matching.")

    @field_validator("modifiers")
    @classmethod
    def valid_modifiers(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)) or any(not re.fullmatch(r"[A-Z0-9]{2}", value) for value in values):
            raise ValueError("Enter distinct two-character CPT modifiers")
        return values


class PrebookingRequestedService(PrebookingSelectedService):
    units: StrictInt | StrictFloat | StrictBool | Annotated[StrictStr, Field(max_length=40)] | None = Field(default=None, description="Requested count. A missing, noninteger or unsupported count requires explicit scope correction before pricing.")


class PrebookingEstimateRequest(PrebookingEligibility, PrebookingPlanRequest):
    """Prospective planning scenario; no eCW encounter is implied."""

    payer_id: str = Field(default="", max_length=100, description="Selected Stedi payer ID when known.")
    insurer_text: str = Field(default="", max_length=200, description="Insurance administrator printed on the card, or an explicit Self-pay election without a member ID.")
    given_name: str = Field(default="", max_length=100, description="Optional legacy input. ClinicForce recovers names in the interactive flow using member and birth-date evidence.")
    family_name: str = Field(default="", max_length=100, description="Optional legacy input. ClinicForce recovers names in the interactive flow using member and birth-date evidence.")
    member_id: str = Field(default="", max_length=80, description="Optional for name-and-birth-date discovery; needed for a member-bound insured estimate unless the payer returns it")
    selected_services: list[PrebookingRequestedService] = Field(default_factory=list, max_length=8, description="Optional requested services. Ambiguous or unsupported scope requires confirmation while independent eligibility proceeds.")
    planning_resume_job_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", description="Owner-bound previous clinical planning result; exact inquiry receipts are reused for iterative changes on the same patient, date and provider context.")
    planning_source: Literal['explicit_reason', 'bedrock_extracted', 'bedrock_provisional', 'clinic_scenario', 'front_desk_correction', 'office_baseline', 'reason'] | None = Field(
        default=None, description='Source of the selected service scenario. Only independently supported benefits authorize collection.')
    payer_eligibility_support: Literal["NOT_SUPPORTED"] | None = Field(default=None, description="Stedi directory option marker; the server verifies an unsupported route before skipping a 270")
    network_context_id: str | None = Field(default=None, max_length=100)
    appointment_id: str | None = Field(default=None, max_length=120,
        description="Optional existing eCW appointment key. Verified payments and approvals require this exact visit.")
    service_date: date | None = Field(default=None, description="Optional intended visit date. Defaults to the current clinic date when omitted.")
    payment_preference: Literal["insurance", "self_pay"] = Field(
        default="insurance", description="Legacy integration input. The pre-booking screens use insurance coverage by default.")
    relationship: Literal["self", "dependent"] = Field(default="self",
        description="Legacy integration input. ClinicForce recovers policyholder information from coverage evidence.")
    subscriber_given_name: str = Field(default="", max_length=100)
    subscriber_family_name: str = Field(default="", max_length=100)
    subscriber_birth_date: date | None = Field(default=None, description="Optional policyholder birth date; Stedi discovery may omit it for a dependent")

    billing_protection: BillingProtectionInput | None = Field(default=None, description="Optional administrator-verified QMB status with current payer or Medicaid source; applied only after exact member and Medicare Advantage plan binding")

    @field_validator("member_id")
    @classmethod
    def member_id_from_card(cls, value: str) -> str:
        return value.strip()

    @field_validator("subscriber_given_name", "subscriber_family_name")
    @classmethod
    def valid_subscriber_name(cls, value: str) -> str:
        if any(ord(char) < 32 for char in value):
            raise ValueError("Remove control characters from policyholder details")
        return value

    @field_validator("subscriber_birth_date")
    @classmethod
    def valid_subscriber_birth_date(cls, value: date | None) -> date | None:
        if value and not date(1850, 1, 1) <= value <= date.today():
            raise ValueError("Enter a valid policyholder birth date")
        return value

    @model_validator(mode="after")
    def validate_scenario(self):
        if bool(self.given_name.strip()) != bool(self.family_name.strip()):
            raise ValueError("Enter both patient names or leave both blank for a member ID and birth-date inquiry")
        if self.relationship == "dependent" and not (self.given_name.strip() and self.family_name.strip()):
            raise ValueError("Enter the dependent patient name before checking their policy")
        if self.relationship == "dependent" and not (self.subscriber_given_name
                                                       and self.subscriber_family_name):
            raise ValueError("Enter the policyholder name for dependent coverage")
        return self


class PrebookingPlanCandidate(Model):
    code: str
    label: str
    reason: str
    role: str
    service_type: str | None
    selected_by_default: bool = Field(default=False, description="Planning baseline included automatically; optional ideas remain unselected")
    default_units: int = Field(default=1, ge=1, le=10000)


class PrebookingPlanGroup(Model):
    label: str
    description: str
    selection_mode: Literal["single", "multiple"]
    codes: list[PrebookingPlanCandidate]


class PrebookingPlanning(Model):
    kind: Literal['unknown', 'other', 'office', 'emg_ncs']
    source: str
    policy_version: int | None = Field(default=None, description='Active clinic CPT planning policy revision, when configured')
    codes: list[PrebookingSelectedService] = Field(default_factory=list)
    ncs_study_count: int | None = Field(default=None, ge=1, le=99, description="Explicit planned nerve conduction study count; independent of billing units and needle examinations.")
    separate_office: bool = False
    question: str = ''
    assumptions: list[str] = Field(default_factory=list)


class PrebookingPlanResponse(Model):
    groups: list[PrebookingPlanGroup]
    notes: list[str]
    message: str
    planning: PrebookingPlanning = Field(description="Automatic service intent, source, provisional assumptions and front-desk question")


class PrebookingContextOption(Model):
    id: str
    label: str


class PrebookingContextsResponse(Model):
    contexts: list[PrebookingContextOption]

class PrebookingEstimateTerms(Model):
    copay_cents: int | None
    copay_scope: Literal["specialist", "office", "diagnostic", "primary_care"] | None = None
    coinsurance_percent: str | None
    deductible_annual_cents: int | None
    deductible_remaining_cents: int | None
    oop_annual_cents: int | None
    oop_remaining_cents: int | None
    copay_remaining_cents: int | None = Field(default=None, description="Remaining separately reported individual copay maximum.")
    copay_family_remaining_cents: int | None = Field(default=None, description="Remaining separately reported family copay maximum.")
    separate_copay_limit: bool | None = Field(default=None, description="Payer reports a distinct copay accumulator.")
    oop_scope: Literal["family"] | None = Field(default=None, description="Family annual limit and remaining balance apply to the selected service.")
    oop_balance_scope: str | None = Field(default=None, description="Scope of the current OOP accumulator, including unresolved family applicability.")
    deductible_balance_scope: str | None = Field(default=None, description="Scope of the current deductible accumulator.")
    deductible_applicability: str | None
    deductible_default_source: str | None = Field(default=None, description="Clinic deductible inference used when the payer does not report an applicable service-specific rule.")
    authorization_signal: str | None
    referral_signal: str | None
    resolved_service_type: str | None
    accumulator_evidence: dict | None = Field(default=None, description="Reported individual and family accumulators by benefit tier, including amounts, source paths and conflicts. category_oop is contextual evidence only, separate from the applicable procedure limits.")
    service_coverage_confirmed: bool | None = Field(default=None, description="Whether applicable evidence establishes coverage for the selected provider tier and service.")
    service_noncovered_public: bool | None = Field(default=None, description="A date- and product-bound official plan document explicitly excludes the selected routine out-of-network service.")
    prospective_public_plan_rule: dict | None = Field(default=None, description="Bound official benefit rule and document provenance, including URL and checksum.")


class PrebookingEstimateCoverage(Model):
    """AAA rejection keeps all member network and financial results unknown."""
    status: Literal["active_today", "inactive_today", "needs_review", "payer_rejected"]
    message: str
    coverage_start: date | None
    coverage_end: date | None


class PrebookingEstimateLine(Model):
    code: str
    units: int
    role: str
    service_type: str | None
    allowed_cents: int | None
    patient_cents: int | None
    modeled_patient_min_cents: int | None = Field(default=None, ge=0, description="Lower conditional modeled patient share, distinct from complete liability.")
    modeled_patient_max_cents: int | None = Field(default=None, ge=0, description="Upper conditional modeled patient share, distinct from complete liability.")
    rate_basis: str | None = Field(default=None, description="Fee source classification, including negotiated RDS rates, approved BCBSTX and Medicare benchmarks, and public Transparency in Coverage references. Original submitted charges are independent of this field.")
    rate_source: str | None = Field(description="Matched NMCT contract or dated Medicare fee source for this selected service; available even when patient cost sharing is unknown")
    rate_scope_issue: str | None = Field(default=None, description="Verified document restriction on using the displayed rate reference as a current product-specific contracted allowance.")
    benefits: PrebookingEstimateTerms
    issues: list[str]
    conditions: list[str]


class PrebookingPatientAddress(Model):
    """Address returned for the identity-bound patient by Stedi, when supplied by the payer."""

    line1: str | None = None
    line2: str | None = None
    city: str | None = None
    state: str | None = None
    postal_code: str | None = None
    country: str | None = None


class PrebookingPatientRegistration(Model):
    """Payer demographics shown only after exact patient and member binding."""

    member_id: str | None = None
    gender: str | None = None
    relationship: str | None = None
    email: str | None = None


class PrebookingCollectionComponents(Model):
    copay_cents: int | None
    deductible_cents: int | None
    coinsurance_cents: int | None
    allowed_cap_adjustment_cents: int | None
    oop_adjustment_cents: int | None


class PrebookingScenarioService(Model):
    code: str
    units: int = Field(ge=1)


class PrebookingCollectionScenario(Model):
    services: list[PrebookingScenarioService] = Field(description="Selected services covered by this advance")
    rate_basis: Literal["contracted", "reference"]
    minimum_cents: int = Field(ge=0, description="Supported lower bound on the modeled share before verified payments")
    maximum_cents: int = Field(ge=0, description="Upper planning bound for these services before verified payments")


class PrebookingCollection(Model):

    arrival_action: Literal["collect", "no_payment"] | None = Field(default=None, description="Final staff instruction for the visit. No payment means take $0 at arrival. It does not establish zero liability. Omitted during unfinished recovery.")
    amount_cents: int | None = Field(ge=0, description="Amount to take at arrival in cents. Null during unfinished or failed technical recovery.")
    estimated_patient_responsibility_cents: int | None = Field(default=None, ge=0,
        description="Complete supported patient estimate in cents. Null when patient responsibility is undetermined, even if the upfront collection decision is $0.")
    basis: str = Field(description="Insured calculation, invariant service share, separately supported copay, authorized refundable advance, billing protection, or explicit clinic deferral or routine out-of-network service exclusion basis")
    decision: Literal["insured", "partial", "deposit", "self_pay", "protected", "deferred", "hold", "pending", "unavailable"] = "deferred"
    reason: str = Field(description="Collection policy and any remaining insurer benefit or pricing uncertainty")
    balance_billing_cents: int | None = Field(default=None, ge=0, description="Additional charge independently authorized for this exact out-of-network visit.")
    secondary_share_cents: int | None = Field(default=None, ge=0, description="Amount covered by a verified secondary plan.")
    office_copay_rule: Literal["shared", "shared_deductible_unknown", "separate", "no_office_copay", "unresolved"] | None = Field(
        default=None, description="Whether an office copay adds to the diagnostic copay for the same visit. A shared copay can leave office deductible liability unresolved.")
    components: PrebookingCollectionComponents | None
    scenario: PrebookingCollectionScenario | None = Field(default=None, description="Optional financial range behind a refundable advance")


class PrebookingNextStep(Model):
    why: str
    action: str
    value_to_check: str


class PrebookingCashReference(Model):
    amount_cents: int = Field(ge=0, description="Exact active clinic cash schedule price for the stated scope; not a verified insured patient share")
    source: str
    basis: Literal["clinic_cash_schedule"]
    scope: Literal["full_visit", "office_component"] = Field(description="Whether the exact cash price covers all selected services or only the selected office visit")


class PrebookingDepositLine(Model):
    code: str
    units: int
    amount_cents: int = Field(ge=0)
    basis: Literal["clinic_cash_schedule", "medicare_fee_benchmark", "payer_fee_benchmark", "bcbstx_rate_fallback",
                   "prior_contract_reference", "clinic_contract", "payer_fee_schedule", "aetna_fee_schedule",
                   "medicare_fee_schedule", "payer_out_of_network", "bcbstx_published_reference",
                   "clinic_cash_schedule_reference", "tic_published_reference", "historical_adjudicated_reference"]
    source: str


class PrebookingProviderPortal(Model):
    name: str
    url: str = Field(description="Official public provider portal instructions with no patient identifiers.")
    instructions: str = Field(description="Manual staff evidence request using existing portal access.")
    evidence_to_record: str


class PrebookingPayerQuestion(Model):
    question: str
    impact: str = Field(description="Why this answer matters and how it can affect the arrival collection decision.")


class PrebookingPayerCall(Model):
    name: str | None = None
    phone: str | None = Field(description="Payer contact number from the selected payer or its eligibility response; null if neither supplies one")
    source: str | None = Field(default=None, description="Official payer provider directory link when the phone is sourced from it.")
    contact_evidence: str | None = None
    missing_information: list[str] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)
    question_impacts: list[PrebookingPayerQuestion] = Field(default_factory=list)
    provider_portal: PrebookingProviderPortal | None = Field(default=None, description="Optional staff-only manual payer recovery channel.")
    script: str = Field(description="Questions for the payer after electronic recovery. Use the payer’s secure process for member identifiers.")


class PrebookingCardRecovery(Model):
    link_id: str = Field(description="Staff-owned estimate continuation identifier.")
    url: str = Field(description="Private write-only card upload link. Share only with the intended patient.")


class PrebookingBookingReadiness(Model):
    status: Literal["ready", "verification_required", "do_not_schedule"]
    reasons: list[str]


class PrebookingVisitClassification(Model):
    requested: Literal["new", "established", "unknown"]
    effective: Literal["new", "established", "unknown"]
    correction: Literal["verified_ecw_prior_office_visit"] | None = Field(default=None, description="A completed prior office visit with the same rendering clinician established a returning-patient automatic baseline.")
    history_status: Literal["unavailable"] | None = Field(default=None, description="The linked patient history could not be verified; the requested office baseline remains provisional.")
    selected_services: list[PrebookingSelectedService] = Field(description="Exact service scope used for eligibility and pricing, including any validated automatic correction.")


class PrebookingEstimateResponse(Model):
    """An unsaved estimate; a named scenario can receive a clinic deposit without a payer route."""

    coverage: PrebookingEstimateCoverage
    visit_classification: PrebookingVisitClassification | None = None
    eligibility_verification: Literal["verified_active", "verified_inactive", "rejected", "unverified"] = Field(
        default="unverified", description="Whether a bound insurer response verified coverage for the requested date.")
    recovery_job_id: str | None = Field(default=None, description="Private staff or patient recovery handle for an estimate that continues in the background.")
    recovery_pending: bool = Field(default=False, description="Background recovery continues without a completed collection decision.")
    offer_patient_card: bool = Field(default=False,
        description="Offer the signed-in patient pre-booking card upload when clinic sources cannot resolve identity.")
    card_recovery: PrebookingCardRecovery | None = Field(default=None, description="One-use insurance information capture linked to this estimate. ClinicForce resumes after validating the patient-provided correction.")
    card_link_retry_token: str | None = Field(default=None, description="Owner-scoped completed estimate token to retry a failed secure patient link without a new payer inquiry.")
    patient_card_clinic_npi: str | None = Field(default=None,
        description="Public clinic NPI for the patient self-service upload link.")
    payer: str
    payer_route_id: str | None = Field(default=None, description="Directory route actually used for this estimate; may differ from the initial selection when independently corrected.")
    checked_at: datetime
    checked_on: date
    check_ids: list[str]
    patient_given_name: str = Field(description="First name supplied by an existing caller or resolved from scoped patient and policy evidence")
    patient_family_name: str = Field(description="Last name supplied by an existing caller or resolved from scoped patient and policy evidence")
    patient_birth_date: date = Field(description="Entered birth date for this unsaved inquiry")
    patient_address: PrebookingPatientAddress | None = Field(
        description="Patient address returned by the matched Stedi response; null if absent or identity is unverified")
    patient_registration: PrebookingPatientRegistration | None = Field(default=None,
        description="Matched payer member ID, gender, relationship and optional patient email; null when the payer identity is unverified. Email may be absent from 271 responses.")
    network_status: Literal["in_network", "out_of_network", "unknown"]
    medicare_scheduling: PrebookingMedicareScheduling | None = Field(default=None, description="Evidence-based Medicare Advantage and secondary-payer checks. ClinicForce automatically confirms a bound active in-network private plan when payer order is resolved; staff confirmation remains available for unresolved evidence, independent of collection.")
    booking_readiness: PrebookingBookingReadiness | None = Field(default=None, description="Coverage and service prerequisites for scheduling. A ready status expresses evidence for the selected services and still requires any separate Medicare insurance confirmation.")
    original_medicare: bool = Field(default=False, description="The payer response identifies a CMS Original Medicare route; a separately verified current Part B status is required for office pricing, and commercial network participation does not apply")
    qmb_protected: bool = Field(default=False, description="Payer evidence identified QMB billing protection; the arrival collection policy is $0")
    deposit_protected: bool = Field(default=False, description="The returned payer evidence identifies a QMB billing protection or another payer that blocks the generic refundable clinic deposit")
    network_evidence: dict[str, Any] | None
    plan_name: str | None
    plan_type: Literal["PPO", "HMO", "EPO", "POS"] | None = Field(description="Plan type reported on the active general-medical payer status; null if absent or conflicting, and never evidence of this provider's network participation")
    benefits: PrebookingEstimateTerms | None
    lines: list[PrebookingEstimateLine]
    allowed_total_cents: int | None = Field(description="Total matched allowed charges or complete approved estimation references for selected services, independently of unresolved liability; see each line rate_basis and rate_scope_issue.")
    plan_total_cents: int | None = Field(description="Estimated insurer share of the allowed total; null unless the complete visit is priced")
    patient_min_cents: int | None = Field(description="Estimated insured liability, including an explicitly labeled approved reference estimate when applicable; distinct from the upfront collection policy.")
    patient_max_cents: int | None
    collection: PrebookingCollection
    collection_blocker: str | None = None
    self_pay_items: list[dict[str, Any]] = Field(default_factory=list)
    patient_question: str | None = Field(default=None, description="A missing patient fact ClinicForce can act on after electronic recovery.")
    required_patient_identity_fields: list[Literal["given_name", "family_name"]] = Field(default_factory=list, description="Patient name fields still needed after applicable electronic identity recovery. An empty list requires no prominent name request.")
    planning_question: str | None = Field(default=None, description="Care scope to confirm before pricing. Independent identity and coverage may already be verified.")
    planning_resume_job_id: str | None = Field(default=None, description="Owner-bound continuation for an unanswered planning question.")
    recovery_reason: str | None = Field(default=None, description="Classified payer or visit evidence gap, including birth_date_mismatch for an explicitly correctable rejected date of birth.")
    eligibility_recovery: dict[str, str] = Field(default_factory=dict, description="Verified route, provider, identity, member-ID correction, birth-date correction and insurance discovery outcomes after eligibility recovery. birth_date=month_day_swap_verified corroborates a literal date format reversal from an exact retained payer-bound member record and requires confirmation. No patient identifiers are included.")
    identity_dependencies: list[str] = Field(default_factory=list, description="Exact electronic identity source outcomes, including the live eCW demographic search and Encounter-derived Coverage index, when identity could not be verified.")
    benefit_review: dict | None = Field(default=None, description="Financial resolution, missing fields, scoped accumulator conflicts, provenance of recovered plan rules, and termination reason. date_mismatch_protection records independent Medicare protection checks on mismatched visit dates. stall_recovery records the additional specialist’s source outcomes, handoff and remaining dependency when the usual investigation stalls.")
    place_of_service: str | None = Field(default=None, description="Place of service used to bind the estimate and any payer inquiry.")
    secondary_evidence: dict | None = Field(default=None, description="Bound secondary eligibility check, evidence paths and applicable verified rule.")
    cost_share_protected: bool = Field(default=False, description="The current member-bound payer response establishes a medical cost-sharing protection.")
    coordination_status: str | None = Field(default=None, description="Classification from an applicable Stedi coordination check.")
    financial_gaps: list[str] = Field(default_factory=list, description="Outstanding financial facts after electronic recovery, including diagnosis-qualified terms. A verified arrival component or invariant share can be collected while additional claim-liability facts remain unresolved. Display-only missing accumulator facts remain in benefit review.")
    payer_answer_verification: PrebookingPayerAnswerVerification | None = None
    provider_verified_financial_answers: bool = False
    payer_call: PrebookingPayerCall | None = Field(default=None, description="Verified payer contact and exact missing evidence when a payer inquiry is needed after electronic recovery.")
    cash_reference: PrebookingCashReference | None = Field(default=None, description="Exact dated clinic cash price supporting a separately labeled refundable deposit when insured liability is unknown")
    pricing_reference_lines: list[PrebookingDepositLine] = Field(default_factory=list, description="Scoped planning references for selected CPTs when an insured share is incomplete.")
    deposit_lines: list[PrebookingDepositLine] = Field(default_factory=list, description="Clinic cash or dated fee references used only to set a refundable deposit, never an insurer allowed amount")
    stedi_eligibility_support: Literal["NOT_SUPPORTED"] | None = Field(default=None, description="Stedi directory confirms this payer has no live eligibility route; no patient 270 was submitted")
    estimate_status: Literal["priced", "conditional", "needs_review"]
    clinical_order_status: Literal["matched", "not_established"] | None = Field(default=None,
        description="Whether a dated patient-bound eCW order established the selected testing scope. An unavailable or incomplete order leaves the scenario provisional.")
    planning_provisional: bool = Field(default=False, description='Selected testing extent is a cost-planning assumption. A separately supported fixed diagnostic day copay may still apply. An explicitly planned office visit is checked separately for additional cost sharing.')
    issues: list[str]
    next_steps: list[PrebookingNextStep] = Field(default_factory=list,
        description="Ordered reasons, actions and exact values needed to resolve an unknown insured share; empty when the numeric arrival policy is set")
