"""Staff verification and scoped Medicare scheduling evidence."""
from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import Field

from app.api.schemas.staff import Model


class PrebookingMedicareAdvantage(Model):
    insurer: str
    plan_type: str | None = None
    plan_name: str | None = None
    network_status: Literal["in_network", "out_of_network", "unknown"]
    can_confirm: bool


class PrebookingMedicareSecondary(Model):
    primary_payer: str | None = None
    primary_plan_name: str | None = Field(default=None, description="Current commercial plan verified by a separate provider- and patient-bound Stedi eligibility check.")
    primary_network_status: Literal["in_network", "out_of_network", "unknown"] | None = None
    primary_order_corroborated: bool | None = Field(default=None, description="HETS names the primary plan and its dated eligibility reply also reports Medicare Part B as secondary. This does not establish the remaining claim balance.")
    reason: Literal["working_aged", "disability", "esrd", "workers_compensation", "liability", "other", "unknown"]


class PrebookingMedicareScheduling(Model):
    status: Literal["do_not_schedule", "verification_required", "verified"] = Field(description="Verified means current evidence establishes the private policy and applicable provider network, or staff confirmation is recorded where evidence is incomplete. Service prerequisites remain independent.")
    medicare_advantage: PrebookingMedicareAdvantage | None = None
    medicare_secondary: PrebookingMedicareSecondary | None = None
    confirmation_token: UUID | None = Field(default=None, description="Owner-scoped, expiring completed estimate receipt. A hard stop and automatically verified insurance never have a confirmation receipt.")


class PrebookingInsuranceConfirmation(Model):
    confirmation_token: UUID
    verified_in_network: bool = False
    msp_reason: Literal["working", "retired", "other_or_unknown"] | None = None
    msp_other_reason: Literal["esrd", "disability", "workers_compensation", "liability", "other", "unknown"] | None = None
    retirement_date: date | None = None
    verified_primary_card: bool = False
    verified_coordination: bool = False
    verified_primary_network: bool = False


class PrebookingInsuranceConfirmed(Model):
    status: Literal["verified"]


class PrebookingPayerAnswerVerification(Model):
    verification_token: str = Field(description="Opaque reference to the completed staff estimate")
    deductible: bool
    out_of_pocket: bool
    deductible_applies: bool = False
    copay: bool = False
    coinsurance: bool = False
    cost_share_sequence: bool = False
