"""Commercial estimate route workflow."""
from __future__ import annotations
from app.api.routers import commercial_estimator as _api
from app.insurance import cpt_policy
from .commercial_previsit_correction import intake_coverage
from app.api.routers.commercial_flow.commercial_previsit_saved import reuse_saved_eligibility
from app.api.routers.commercial_flow.commercial_previsit_reuse import reuse_previsit_case, retain_saved_group_binding, support_saved_card_conflict, saved_visit_cases, saved_visit_review_date, telehealth_inquiry_coverage, telehealth_setting
from app.api.routers.commercial_flow.commercial_previsit_submit import submit_previsit_eligibility
from app.api.routers.commercial_flow.commercial_recovery_cards import _prepare_independent_ecw_check, _unique_ecw_member_conflict, prepare_uhc_medicare_ecw_check
from app.api.routers.commercial_flow.commercial_previsit_appointment import load_previsit_appointment, load_visit_card
from app.api.routers.commercial_flow.commercial_previsit_service_scope import inquiry_service_types
@_api.router.post("/appointments/previsit", description=(
    "On a booked Original Medicare visit with a malformed MBI rejected by CMS, exhausted empty recovery retains the insurance record and uses a zero check-in advance while coverage is unverified. A new eligibility check can resume the unsubmitted MBI lookup once enrollment is available. Verified in-network UHC Medicare Advantage specialist office benefits prefer expressly named specialist BY rows, with zero advance when QMB protection remains unresolved. Estimate a patient-bound eCW visit. A generic booked EMG visit automatically selects one editable provisional study-count and muscle-exam scenario using the LLM or bounded clinic-authorized fallback. NMCT booked insured estimates produce a numeric claim-first zero advance when no supported positive advance is available after terminal calculation. A signed BlueCard office visit with explicit same-plan family deductible applicability, zero copay, sourced specialist coinsurance and individual out-of-pocket cap can collect a refundable deposit from the resolved BCBSTX fee fallback. For eligible family-tier HSA Aetna Choice POS II office alternatives, compute the lowest priced suggested E/M coinsurance share after the met family deductible and apply the family medical out-of-pocket cap; collect it as a refundable advance after a visit-date response, or defer collection at $0 on prior-date evidence. Card OCR reads the uniquely newest dated document when timestamps order the returned current eCW insurance cards. When one complete UMR card is accompanied by partial scans without a unique newest document, reconcile their identifiers before the payer request. A payer-confirmed UMR Choice Plus office policy may use the clinic's current UHC Choice Plus roster and commercial CPT fees for the same provider, date and location; the card and payer must agree on the group and member. The returned specialist copay is a provisional advance subject to visit selection and collection guards. For a patient-bound NMCT BCBS Texas specialist office visit with a current clinic contract and no applicable copay, use the payer's EPO coinsurance after the remaining deductible; a scoped clinic fee reference supports only a refundable advance under approved policy. Exact patient-bound 2026 FEP Blue Focus diagnostic CPT 95908 or 95886 may use the published Preferred 30% after-deductible term when scoped Blue Choice PPO participation and matching payer diagnostic rows support it; BCBSTX fallback fees remain provisional. A single matched in-network office CPT may use a refundable full-deductible advance only when its clinic rate is entirely within sourced individual deductible and out-of-pocket remainders, with no other pricing issue and approved collection policy. For a confirmed eCW patient, card retrieval and OCR overlap the appointment read, but card comparison still finishes before a new Stedi request. Insurance checking opens 31 calendar days before the appointment in the practice timezone; later coverage start dates and staff holds can defer it. An existing saved visit can be re-read by its original service date after its start time; cancelled encounters remain excluded. Compatible saved payer evidence is reused without another "
    "eligibility request. A patient-bound correction triggers one fresh Stedi inquiry on any plan. Confirmed intake fields take precedence over eCW for the same patient and payer. The selected policy can be checked before coordination of benefits. "
    "Only a matching follow-up can supply benefits. A card-supplied group that matches a fresh, patient-bound saved payer "
    "response and member ID preserves that visit binding for reuse. A recent single discovery "
    "candidate with an address conflict can trigger "
    "one automatic member-specific payer inquiry; only a matching active 271 supplies benefits. BCBSTX can reject a next-month visit date with AAA 62. For a single NMCT insured office E/M with one active eCW policy and no conflicting evidence, the clinic no-upfront hold returns amount_cents=0 and claim_after_service only until the visit month opens; it does not assert coverage, network or patient share. The scheduled job checks unresolved booked visits exactly two clinic calendar days ahead, including eligible prior-month AAA 62 rejections. Verify coverage before collection and use Check again if needed. "
    "For an uncoded new-patient visit with only limb numbness or tingling, the active clinic office default supplies a provisional E/M level when available and authorized. For a new NMCT right-arm sensory complaint, the editable estimate can include one model-proposed NCS range and one limited or complete needle EMG limb. Removing testing preserves the office service. A fresh check requests office and diagnostic benefits subject to payer routing. For one NMCT POS 11 office visit with a matched active UHC group and only the Choice Plus network, the individual in-network STC 98 PHY VISIT - SPECIALIST copay can set collection_guidance.amount_cents under nmct_fixed_office_copay_advance without a UHC fee. The clinic contract, deductible waiver, zero coinsurance, a positive remaining out-of-pocket balance and collection checks must pass. The full visit copay is due once. "
    "A confirmed exhausted out-of-pocket limit overrides an eCW billing-note copay. A payer AAA 72 rejection takes priority over empty discovery. Verify the member ID against the current card or payer record before repeating eligibility. A completed Stedi response uses its payer-returned patient name and member ID for visit-estimate identity; an eCW name difference does not trigger a second payer inquiry or block an otherwise supported collection amount. "
    "For staff checks, a completed empty eCW Coverage read with no payer, insurance candidate or active saved eligibility selects Cash for NMCT and other eligible commercial visits and skips Stedi; a failed coverage read does not. A current saved view corrects an older Insurance result from the retained completed-empty read and reprices selected services from the active clinic cash schedule without changing historical snapshots or submitting another payer inquiry. This does not assert that the patient is uninsured. "
    "Exactly two active visit-date Optum Care and UnitedHealthcare eCW records with the same nonempty member ID and no group conflict keep an unresolved saved visit in Insurance review; this does not verify benefits or an amount to collect. "
    "A dated eCW appointment note, general comment, or staff-recorded General Notes payment preference that explicitly records self-pay selects cash mode for non-UHC visits unless staff chose a payment mode; patient-entered healow comments are excluded. An exact EMG 4 Areas booking, including that reason in the eCW combined visit text when the separate reason is absent, automatically quotes the active full arms-and-legs cash package with NCS alternatives or compatible documented NCS/EMG codes; no staff package selection is required. Identical active source rows count as one package, but conflicting prices remain unresolved. An earlier manual package choice is replaced for this exact booking; the package and CPT edit controls are hidden for this matched visit, and available planning CPTs appear beside the amount. Confirm four-limb scope before collecting; planning CPTs are not performed codes. "
    "For booked SF HDHP HERITAGE office visits, a sourced family deductible may support a refundable advance subject to clinic policy. A booked EMG/NCS visit without a study count returns one provisional scenario with mutually exclusive CPT levels; an exact suggested CPT plan is priced immediately "
    "from patient-bound benefits and clinic rates, and clinician edits recalculate it. A missing commercial insurer CPT fee for a verified in-network visit uses a matching active BCBSTX Clinical Library fee for the same provider, office, date, CPT and modifier as a labeled provisional fallback. If both fees are missing, the result names the CPT and insurer schedule needing an entry. When a scoped Blue Cross clinic fee exists only as a provisional reference, the result asks for member-product and BlueCard allowance confirmation instead of a duplicate fee entry. A general medical ACTIVE_COVERAGE status with unknown network tier can establish dated enrollment without establishing provider participation; unrelated non-face-to-face, education and PCP cost-share rows are excluded from a specialist POS 11 E/M calculation. A card member-ID conflict remains visible for review. One approved Excellus Blue PPO Signature Deductible 3 office deposit can use a single independently matched eCW policy, patient-bound Stedi benefits, individual balances and a scoped clinic fee without card OCR as benefit evidence; collection_rule.mode is bluecard_individual_office_refundable_deposit and the payment is refundable after claim processing. Saved visits reprice from current rates without a new payer inquiry. The fallback is not the insurer's confirmed allowance. A positive in-network individual deductible remaining is assumed to apply to each CPT only when service applicability is unstated; explicit waiver, met balance, conflicting or conditional benefit evidence takes precedence, and the assumption is labeled. Missing individual deductible and out-of-pocket remaining values may use unique same-plan family balances as labeled planning fallbacks. For one verified in-network office E/M with sourced zero copay and coinsurance, met family deductible and family out-of-pocket fallback, claim_after_service can set amount_cents=0 and collect_today_cents=0 while referral, authorization or benefit limits remain open. This is a check-in deferral, not final zero liability. A booked unilateral "
    "cervical radiculopathy EMG can preview 95909 plus 95886 when no study count or usable model plan exists; "
    "the study and muscle counts remain clinician-review assumptions. A distinct planned "
    "follow-up may add provisional established CPT 99213 when office history supports that status; "
    "final MDM or time and modifier need clinician review. An uncoded "
    "established-patient office visit without a supported level starts with provisional CPT 99213, "
    "which requires clinician review before billing. Established TIA follow-up with proposed CTA uses provisional 99214 when moderate MDM is assumed; final coding follows documented MDM or time. "
    "For an NMCT Cash established televisit, one unmodified E/M consultation uses the active clinic cash schedule less recorded payments. A results-review appointment with a completed same-clinic new or established office visit may preview CPT 99213 even when the prior CPT is absent. Saved reads also reprice this scenario without insured POS or Stedi prerequisites. A generic televisit with no eCW patient-status label may use a completed same-clinic office "
    "visit to propose provisional CPT 99213 when the model returns no usable plan; the clinician "
    "must confirm status, modality, patient location and E/M level before billing. A telehealth "
    "appointment inheriting office POS 11 cannot use that office rate or office-only authorization "
    "rule for collection. Its inquiry omits the inherited office POS and collection stays unresolved "
    "until the home audio-video default or a saved/explicit setting has applicable telehealth benefits. Staff may submit "
    "telehealth_pos and telehealth_modality together to override the home audio-video default; the visit retains "
    "that setting and uses a separate payer inquiry slot. A fresh same-visit, patient-bound dependent "
    "response can supply the verified policyholder identity for the new inquiry. Office-only fee "
    "schedules do not price a telehealth visit. A skin-biopsy "
    "booking without a site count starts with editable CPT 11104 x1. An explicit established "
    "follow-up adds provisional CPT 99213; separate E/M needs documented evaluation and modifier review. A supported "
    "fixed office copay is the visit-time amount unless an applicable individual in-network "
    "out-of-pocket limit reduces the covered visit share to zero. A payer-reported zero balance "
    "whose medical scope cannot be confirmed withholds a positive advance and sets "
    "collection_guidance.unconfirmed_zero_oop. Later costs are estimated separately. A confirmed zero individual out-of-pocket remaining balance on active, patient-bound, visit-date payer benefits sets collection_guidance.amount_cents and encounter_summary.collect_today_cents to zero before payer-specific collection rules, regardless of new or returning patient status. For an exact Aetna Medicare (V01) ESA PPO single office E/M visit at POS 11, the same zero check-in deferral also applies when the payer echoes a different service date; the date warning remains visible and claim_after_service does not represent final liability. collection_rule.mode is individual_oop_zero_deferral. If selected services do not support a complete in-network zero-share estimate, claim_after_service means only the check-in collection is zero; final responsibility follows the claim. For an NMCT single-service Aetna Medicare Signature PPO DBS programming visit with patient-bound active benefits and a nonconflicting in-network tier, an unpriced or miscoded programming selection can return claim_after_service / clinic_zero_arrival_default with amount_cents=0 and encounter_summary.collect_today_cents=0 despite Aetna’s earlier-date echo. This is a no-advance decision; patient liability, correct CPT, in-network remaining out-of-pocket balance and billing protections remain unresolved. When exactly two active eCW medical policies have ordered coverage records and the selected "
    "primary payer's current Stedi 271 explicitly names the other policy as secondary, benefits.primary_secondary_order records that evidence. For one in-network office E/M CPT, an approved fixed-copay policy may set collection_guidance.amount_cents to the provisional primary office copay and primary_secondary_copay to true. The full patient share remains unresolved until both claims process. Outside the separate commercial copay-only rule, unknown order, a third policy, QMB protection, conflicting benefits or no approved policy withhold a positive advance. For any matched active medical payer that supports Stedi COB, including Cigna, overlapping coverage can trigger a COB check on a supported nonfuture date. Reported roles appear in coordination but do not establish the selected policy as primary or permit collection until all active policies are reconciled. "
    "For multiple active policies, a current patient-bound Stedi response may support a provisional office copay under an approved clinic collection policy. A readable card must match that response; without a card, the initially selected Stedi response is used. With a positive remaining out-of-pocket balance, collect the full sourced copay once. If no applicable copay is supported, the check-in decision is $0 and any balance follows the claims. Medicare secondary and QMB billing protections take precedence. "
    "For up to four patient-bound uploads with consistent submitted member IDs, the previsit check reads differing sets separately and selects the newest upload matching the selected active eCW policy by printed payer, member, name, and any recorded group. An unresolved match stays in review. Identical sets are read once. For an NMCT Aetna physician-office NCS plus needle EMG visit with an active eCW policy and no contrary coverage evidence, an unsupported positive advance yields a $0 claim-after-service check-in decision while the final patient share remains unknown. A supported positive advance takes precedence. A Medicare Part A-only other-payer row is excluded from physician office benefits and does not alone set has_secondary. An older saved result clears that legacy flag only after its protected 271 and single-policy evidence are verified; a rejected eligibility response never supplies a visit-time amount. A legacy saved date/status conflict is reparsed from its hash-verified 271 and replaced only after a patient-bound inactive result is confirmed. A completed patient-bound response that explicitly reports inactive coverage with eligibility ending before the visit date sets collection_guidance.check_in_collection_cents=0 and check_in_decision=inactive_policy_hold when no other active policy is found. After completed recovery finds no active replacement or conflicting card, if a complete clinic cash price exists and staff did not explicitly choose Insurance, the visit automatically selects Cash and collection_guidance.amount_cents uses the clinic price less verified payments; staff confirm other coverage before charging. An explicit Insurance selection retains the inactive-policy hold and a separate self-pay recommendation. An expired discovery suggestion, an unroutable PHCS network label, or a rejected check never establishes inactive coverage or authorizes an insured amount. For one priced POS 11 office E/M with an unroutable PHCS/MultiPlan label, completed exhausted discovery, no active alternative or conflicting evidence, and no explicit staff Insurance choice, saved-result projection selects the clinic Cash price less verified payments as collection_guidance.amount_cents; cash_fallback.kind is phcs_routing_unresolved. Coverage remains unverified and staff confirm other coverage and the performed CPT before charging. "
    "A patient-bound active office E/M 271 reporting Original Medicare Part B as secondary records "
    "benefits.medicare_part_b_secondary and collects $0 at check-in under claim_after_service / cms_msp_part_b_deferral; final patient share and claim order remain unresolved. An active patient-bound Texas CMS Part B response may echo payer ID 04412 and report networkless Part B terms. For one routine physician-office E/M visit, Original Medicare stays in insurance mode, its sourced referral and authorization decisions are Not required, and a matched clinic fee with met deductible estimates the 20% Part B coinsurance for a sole active policy. With another active policy, ClinicForce generally records a $0 claim-after-service advance while secondary payment remains unknown; the exact Medicare-first and Blue Cross-second CPT 99203 office pattern with patient-bound active Part B, a met deductible, 20% coinsurance and a dated clinic fee instead returns a refundable primary-share advance under medicare_verified_office_advance, less recorded payments. For the exact October–December 2026 Houston POS 11 eCW-scheduled 99214 plus 95970 scenario, active patient-bound Part B, a $0 remaining deductible, 20% coinsurance and no adverse or QMB evidence support a refundable $31.51 primary-share advance before recorded payments, using CMS public one-unit fees ($137.41 and $20.13) rounded by CPT. Secondary payment and final coding may reduce the balance, so excess collection must be refunded. Other DBS plans remain claim-first. A scheduled eCW code without units is a one-unit planning assumption, not a payable quantity. A missing fee, QMB protection, CMS Medicare Secondary Payer report, conflicting COB, or unresolved CPT withholds a positive advance. Alternative E/M levels retain a $0 claim-after-service advance. Part A and pharmacy rows do not replace office benefits. For a patient-bound, date-matched, in-network Aetna Choice POS II NMCT new-patient POS 11 office visit, one common sourced specialist copay across priced unselected E/M alternatives can be a refundable visit advance when every applicable collection guard passes; collection_rule.mode=aetna_common_office_copay_advance and the final CPT and claim allowance remain open. "
    "For an active patient-bound Original Medicare EMG booking with no selected CPT and only seven unmodified NCS study-count alternatives, original_medicare_uncoded_emg_deferral returns amount_cents=0 and collect_today_cents=0 under claim_after_service when no conflicting or adverse evidence exists. The order, billable CPT, Medicare allowance and final liability remain unresolved. For a selected single unmodified Original Medicare NCS CPT 95907–95913 with active patient-bound eligibility, a missing approved Medicare fee or unreported remaining Part B deductible leaves patient liability unpriced. If the visit has no adverse requirement or source error, original_medicare_ncs_deferral records an explicit $0 claim-first amount_cents and collect_today_cents, names the missing inputs, and leaves final liability to the remittance. The clinic Blue Cross and cash Library prices do not substitute for a Medicare allowance; a commercial network link is not required. " "For an active visit-date patient-bound Original Medicare Part B visit with one unpriced CPT 96372 and at most one office E/M line, collection_rule.mode original_medicare_injection_deferral sets amount_cents and collect_today_cents to zero under claim_after_service. This is a clinic claim-first advance decision, not zero patient liability; the full share and missing CPT fee stay unresolved. The cost table opens with the available fee and a conditional 96372-only illustration when Part B terms support it. Original Medicare does not require a commercial network tier. Inactive, unbound, rejected, date-mismatched or conflicting evidence does not qualify. collection_guidance.office_visit_copay_advance contains the approved single-office-visit advance after network, member, requirement and collection-policy checks; otherwise it is null. A fresh payer check includes service categories from saved selected CPTs. For QDTRP Preferred Provider Option Plus Medical office visits, a missing deductible in the STC 98 response triggers a separate visit-date STC 30 limit inquiry. Its rejection preserves the office copay but cannot establish a complete patient share. For Aetna routes 60054 and HPQRS, "
    "an office-only visit requests STC 98 without general STC 30 so remaining accumulators can be returned. A corroborated Aetna self policy may return identity.status warning and reconciliation_rule aetna_payer_demographics when the member, surname, shortened first and middle name, single linked coverage, and nonconflicting group and plan identify one patient despite a different eCW birth date; payer demographics then drive the estimate. The discrepancy stays visible and an earlier payer service-date echo still blocks a positive visit-date collection amount. A patient-bound Choice POS II single established office E/M visit with one linked $0 remaining individual in-network medical out-of-pocket balance, $0 remaining deductible, and a clinic fee can return $0 at check-in under aetna_office_individual_oop_deferral for an exact one-day date echo. aetna_office_planning.gross_coinsurance_cents gives the fee-times-coinsurance illustration; coinsurance_scope distinguishes a telemedicine-only source row from an in-person office rate. Telemedicine-only copay and coinsurance are labeled as such, and the medical cap drives the zero check-in decision. A scoped clinic attestation may establish the exact 2026 product, group, provider and office network source, separately from payer participation. The fee and modeled plan share are references; the claim sets final liability. A patient-bound active Aetna Commercial video CPT 99213 visit can report the appointment-date clinic fee as a reference and defer check-in collection to $0 when one linked in-network medical individual out-of-pocket remainder is zero; an earlier payer echo does not establish current benefits or final telehealth allowance. For BCBSTX route QDTRP, "
    "each service category uses its own 270 inquiry; linked responses must match the member, medical "
    "plan and visit date before combined pricing. CPT 72195 uses MRI service type 62; office service type 98 coinsurance does not price it. A missing second response leaves collection unresolved. "
    "A matching exact-CPT Stedi inquiry automatically resolves authorization for the bound member and visit setting. A compatible fresh saved 271 can trigger a missing CPT inquiry without repeating the plan check; an uncertain CPT inquiry is held for review. A corroborated Cigna member suffix supports the member-specific rule check, and a single Cigna OAP product label uses the Open Access Plus office referral rule. "
    "For an NMCT office E/M visit with a current patient-bound Stedi service type 98 copay, verified Clinical Library in-network contract, 0% office coinsurance, a positive remaining individual out-of-pocket balance and no conflicting service or billing evidence, collection_rule.mode nmct_fixed_office_copay_advance can return the full copay even if the CPT allowance is unavailable. The amount is a refundable advance, not a full patient-share estimate; an explicit deferral policy or missing matched copay row blocks it. For one in-network Blue Advantage HMO physician-office CPT 99203 with 50% selected STC 98 coinsurance, a met STC 30 individual medical deductible, a linked positive individual medical out-of-pocket remainder no greater than half the scoped clinic Blue Cross fee reference, and no applicable office copay selected from returned rows, collection_rule.mode blue_advantage_hmo_oop_deposit sets a refundable advance equal to that remaining balance less recorded payments. Total payer allowance and final patient share stay unresolved; conflicting source rows, other coverage, adverse requirements or clinic deferral block the deposit. "
    "For a booked insured visit, including telehealth, a selected positive copay with a positive remaining out-of-pocket balance can set collection_guidance.basis to visit_copay_advance even when unrelated benefit limits or missing rates prevent full pricing. The encounter summary rechecks the copay source. QMB protection blocks collection. "
    "A booked Aetna Choice POS II office encounter can use a unique in-network STC 98 specialist visit copay at POS 11, including a family-level row with no period. The office benefit stays separate from the EMG/NCS price. A matched individual zero balance sets individual_oop_zero_deferral even on a prior-day Aetna response. The earlier date supports zero collection only. "
    "An active single-plan Stedi service type 30 Medicare-risk HMO insurance type sets plan_details.medicare_hmo_evidence. For a current member-bound in-network office E/M visit, the clinic-approved Humana Medicare payer_fee_schedule supplies the selected CPT allowance and a sourced service type 98 specialist copay can set the amount to collect with automatic visit-bound non-QMB evidence. For booked Medicare Advantage HMO and PPO visits, missing protection evidence defers collection and a cleared copay is capped by the remaining medical limit. An actual payer- or Medicaid-reported QMB finding still prohibits Medicare cost-sharing collection. Unknown family out-of-pocket, referral or authorization terms do not replace the fixed copay or block it absent an explicit adverse decision. "
    "When one selected, separately billable office E/M line has a patient-bound fixed copay and an approved collection rule, unresolved rates, units or requirements on other planned procedures do not erase the office advance. collection_guidance.scope=office_only, office_only_line_id and unresolved_service_issues identify the limited amount and remaining work. encounter_summary.collect_today_cents includes only that advance; complete remains false and unpriced_codes retain the procedures. The office service, date, identity, network, cost share, payment and billing protections must still pass their normal gates. "
    "For one in-network Cigna Open Access Plus specialist audio-video office E/M visit at POS 10, a current member-bound Stedi specialist office copay with $0 office deductible and 0% office coinsurance can set collection_guidance.amount_cents without a CPT allowance or a separate route policy. The separate contracted-vendor telehealth copay is excluded. A matched card must agree if its copay was read; an unavailable card does not erase the payer benefit. The response also reports payer_reported_office_copay_cents and collection_rule.mode cigna_oap_televisit_office_copay. With a positive remaining out-of-pocket balance, the visit amount equals the full copay; the full claim remains subject to the processed allowance. POS 02 stays on the usual benefit path because some Cigna plans have a different POS 02 cost share. An unresolved active Cigna home-video POS 10 result includes cigna_price_resolution with separately scoped clinic video, office and cash references and missing evidence. Any unresolved insured payer visit also includes payer_call_resolution with the missing coding, network, price and benefit inputs, a last-resort provider call checklist, and a provider number from a matched patient card, payer official source, or labeled clinic contact research when available. Contact guidance and reference prices never set collection_guidance.amount_cents by themselves. "
    "For one self-subscribed UHC Choice Plus policy, an exact member ID and birth date, one active linked eCW Coverage, a one-edit eCW given-name variant, and an eCW surname matching the first part of the payer surname can bind the payer response with identity.reconciliation_rule payer_registration_variant. For a verified in-network specialist audio-video office E/M visit at POS 10, the current Stedi BY Provider Role OTHER copay takes precedence over generic office rows and may set collection_guidance.amount_cents and collection_rule.mode uhc_choice_plus_registration_copay for one provisional CPT, even when the allowed amount is unavailable. The dated UHC Choice Plus rule marks CPT 99213 referral and prior authorization not required for a covered participating office or video visit, absent contrary member-specific evidence. An actual member, group, provider, network, service or benefit conflict still withholds the amount. A saved visit read can reproject the protected 271 without another payer call. "
    "For one in-person neurology office E/M line on a patient-bound Highmark BlueCard EPO plan, a signed Texas BlueCard agreement and scoped provider-network record can support collection_rule.mode bluecard_epo_neurology_office_copay without a separate advance-policy record. The single returned BCBS EPO, NATIONAL MED/SURG product must report the $70 specialist copay, $0 office deductible, 0% office coinsurance and a positive remaining medical out-of-pocket balance. No amount is inferred from the product label; the payer row supplies it. With a positive remaining out-of-pocket balance, amount_cents equals the full copay. A different provider, product, selected service, place of service, card conflict, unverified network or adverse approval uses the ordinary collection review path. "
    "For NMCT Cigna visits with active patient-bound coverage but no returned financial terms, a complete set of selected-CPT BCBS Texas Clinical Library references may set collection_guidance.basis to bcbstx_refundable_advance. The amount is a refundable clinic deposit after recorded payments, not Cigna allowed amount or estimated liability; an explicit deferral policy or any returned financial value disables it. For home video POS 10, the reference may come from the scoped office POS 11 schedule and temporary_rate_reference.reference_place_of_service identifies that source. For an NMCT Texas Blue PPO POS 11 visit with one office E/M and/or the selected 95908 plus 95886 diagnostic pair, matched clinic fees, family-only remaining deductible and out-of-pocket balances, and 20% coinsurance on every selected service, collection_guidance can return an automatic deductible-first refundable quote despite missing individual balances or a positive copay. collection_rule.mode is blue_ppo_family_deductible_quote; reference_total_cents is the prepayment quote, clinic_fee_reference_cents is the price basis, and amount_cents subtracts recorded payments. The quote assumes the family deductible applies and is reconciled after the claim. Conflicting coverage, provider tier, benefits, service selection or an explicit deferral policy prevent this rule. For one in-network POS 11 Blue Cross Texas Preferred Provider Option Plus Medical CPT 99213 with a resolved clinic allowance and 20% office coinsurance but no copay or remaining individual deductible/out-of-pocket balances, collection_rule.mode bcbstx_plus_office_deferral returns amount_cents=0 as a check-in deferral, while patient share stays unknown. The guidance reason shows conditional 20% and full-deductible examples from that allowance; they are not charges. For one in-network POS 11 Plus Medical CPT 99204 with a resolved clinic allowance but no applicable office copay or coinsurance, remaining individual balances, or office deductible rule, the same mode returns amount_cents=0 as a claim-after-service check-in deferral without requiring annual limit amounts; the patient share remains unknown and no conditional coinsurance example is shown. Other products, services, coverage conflicts and explicit policies retain their existing path. "
    "For service dates from 2026-11-13, patient-bound Cigna Commercial, Wellpoint Advantage, UHC Commercial, Humana Medicare and MultiPlan PHCS selected CPTs use payer_fee_schedule database rows after product and network checks; missing codes stay unpriced and older fee proxies are suppressed. A single active Humana medical plan whose STC 30 status explicitly says Medicare PPO retains the actual plan name and exposes plan_details.medicare_ppo_evidence for this fee category and Medicare billing-protection checks. Named specialist STC 98 office rows are selected separately from other office services, and a positive advance still requires a member-specific QMB determination. For earlier active patient-bound in-network Cigna POS 11 visits from 2026-11-12, active clinic-wide manual Cigna rate rows price listed unmodified CPTs; matched BCBS Texas clinic fees or the dated unmodified published 95992 fee supply a disclosed proxy for other selected CPTs. fee_proxy_estimate.basis and collection_guidance.basis are cigna_clinic_fee_quote when each selected service is priced and has compatible individual remaining medical deductible, out-of-pocket and coinsurance terms with no returned copay, secondary coverage, conflicting requirements or deferral policy. The clinic-directed refundable advance applies deductible before coinsurance, caps at remaining out-of-pocket, and subtracts verified payments. One matched unassigned individual in-network STC 30 remaining deductible/out-of-pocket pair with an explicit deductible-to-OOP note may supply a disclosed provisional balance; the confirmed 99203 plus 95992 dizziness plan excludes only preventive-labeled office deductible waivers and marks applicability assumed. It is not a Cigna Cost of Care Estimator result or Explanation of Estimate. Proxy rows remain distinct from Cigna contracted allowances. CPT 92084 is unsupported for the 2026 visual-field service and blocks a full selected-visit quote until corrected. For the exact patient-bound 2026 Texas UHC Dual Complete H4514-024-000 QMB product with an active $0 office copay, one unmodified CPT 99203 at POS 11 or the existing single CPT 99213 office visit can return collection_guidance.basis=published_uhc_tx_qmb_office and amount_cents=0. The exact payer allowance, participation and referral or authorization evidence are evaluated independently. The UHC Commercial fee schedule does not apply. For one selected nerve conduction CPT and one needle EMG add-on at an in-network NMCT physician office, a complete patient-bound visit-date Humana Essentials Medicare PPO response with unresolved QMB or an incomplete visit share returns collection_guidance.amount_cents=0 and basis=claim_after_service when the coverage, identity, and source checks pass. The same rule applies on saved read. The claim and applicable Medicare protections determine any later balance. "
    "For NMCT Cigna PPO POS 11 with only CPT 99203, active patient-bound coverage, no office copay, 20% office coinsurance, matched clinic BCBS Texas CPT fee and same-plan individual and family deductible/out-of-pocket remaining balances each at least as large as the fee, collection_rule.mode cigna_ppo_deductible_quote returns the refundable clinic fee quote less recorded payments. An unassigned office coinsurance source row may match same-plan medical balances by plan index and office service category, with conflicting office terms still blocking the quote. Network tier and Cigna allowance remain unconfirmed; the total payer allowed row stays unpriced. Other products, services, missing or conflicting terms, secondary coverage and deferral policies do not use this rule. "
    "For a matched in-network Cigna Open Access Plus office E/M visit, an unqualified plan-wide family-only accumulator and matching general coinsurance may support a conditional BCBS Texas fee-reference scenario when exact-CPT terms are diagnosis-qualified for another condition. The table marks office deductible applicability as assumed; no Cigna allowance or final patient liability is established. With no fixed copay and clear collection guards, Cigna cost-estimate guidance supports a $0 check-in request while deductible and coinsurance await its Explanation of Estimate or the processed claim. "
    "When a patient-bound Cigna response names Allegiance as its medical-benefit contact, separate STC 98 office and STC 30 medical inquiries can supply matched cost sharing while retaining Cigna identity and network evidence. A fresh saved Cigna response missing those inquiries performs them once without repeating the Cigna check; incomplete results remain review-only. For a matching NMCT office visit, clinic-attested Cigna participation is labeled clinic_attested_cigna_tpa and yields to contrary provider evidence; a fixed copay still requires the clinic collection policy and payment checks. "
    "A current Aetna Oxy PPO with Rx in-network office CPT 99204 may use the published 2026 no-referral and no-precertification rules; other CPTs need separate decisions. A signed "
    "same-payer clinic agreement may set benefits.network_source to clinic_group_agreement and "
    "return mismatch_warnings for differing product or provider details. For NMCT, one positive copay applies to the entire selected visit across multiple CPTs or units even when the payer omits a copay period; different positive copay amounts require review. Other practices retain payer-period calculation rules. A $0 copay needs no period. This does not establish the insurer allowance or approve collection. A matching in-network UHC "
    "Group LPPO diagnostic visit may show a provisional per-CPT Blue Cross fee proxy when payer "
    "allowances are missing; positive collection still needs clinic policy and non-QMB evidence. For a patient-bound UHC POS CHOICE PLUS CPT 99203 or 99213 office visit, a $0 BY copay and met family deductible may support collection_guidance.amount_cents=0 under collection_rule.mode=uhc_choice_plus_family_oop_deferral. The clinic-confirmed CHOICE PLUS roster entry also matches the payer's POS CHOICE PLUS label; an unknown saved tier rechecks that roster for the bound member, provider, office and date. CPT 99203 requires verified in-network participation and a confirmed met family out-of-pocket balance. CPT 99213 may use unassigned zero individual and family in-network STC 30 remaining rows alongside a separately identified vision plan, with any specialist copay also $0. In that narrow follow-up, an unknown provider tier can defer arrival collection to $0 without changing its network label or calculating a $0 patient share; an explicit out-of-network tier blocks it. This claim-after-service check-in deferral does not resolve medical applicability, the UHC allowance or final liability. A rate-only saved-pricing change does not invalidate it when current contract participation remains verified. "
    "A booked NMCT insured visit with completed active patient-bound in-network eligibility and no selected or priced CPT can return a zero advance under clinic_zero_arrival_default / claim_after_service. Candidate CPTs remain provisional, existing supported amounts take precedence, and final liability follows the performed services and claim. Conflicting or invalid evidence retains review. " "A patient-bound in-network UHC Choice Plus single CPT 99214 office visit with an active, patient-bound payer response with no applicable office copay selected from returned rows, positive family deductible and out-of-pocket remainders, one unassigned $0 individual in-network out-of-pocket remaining row and no conflicting individual row can return collection_guidance.amount_cents=0 under collection_rule.mode=uhc_choice_plus_unassigned_oop_deferral even when its contracted rate is unavailable. This claim-after-service decision leaves medical applicability and final patient share unresolved. "
    "A patient-bound in-network UHC Choice Plus single CPT 99214 office visit with no applicable office copay selected from returned rows, positive family deductible and out-of-pocket remainders, one unassigned $0 individual in-network out-of-pocket remaining row and no conflicting individual row can return collection_guidance.amount_cents=0 under collection_rule.mode=uhc_choice_plus_unassigned_oop_deferral even when its contracted rate is unavailable. This claim-after-service decision leaves medical applicability and final patient share unresolved. "
    "NMCT booked visits treat all Blue Cross Blue Shield, Aetna, Cigna, Humana, UnitedHealthcare and Original Medicare Part A and B networks as in network for active matched coverage. The clinic source is clinic_nmct_insurer_policy. Specific payer participation evidence and conflicts retain priority. A contract or fee schedule is still needed for an allowed amount. CPTs 99203, 99204, 99213 and 99214 have no referral or prior authorization requirement under NMCT policy outside HMO plans. HMO and other CPT decisions use their own evidence. With a positive remaining individual out-of-pocket balance, one applicable Stedi copay takes priority over deductible and coinsurance. collection_guidance.copay_type identifies the benefit. Collect the full copay once. The allowance, positive remaining balance, separate copay limit and recorded payments do not reduce the amount. A zero or absent copay with a percentage uses the applicable deductible plus coinsurance on the remaining allowance. "
    "A current NMCT database roster can support clinic_product_roster for a matching active product. A shared-word match cannot select an exact fee. For one selected non-Medicare POS 11 office E/M with active patient-bound medical coverage, one sourced Stedi in-network specialist copay, a positive individual out-of-pocket remainder, one approved, eCW-scheduled or sole recommended CPT, and intact identity, service and billing gates yield a provisional office-copay advance under collection_rule.mode=nmct_stedi_provisional_office_copay even when a deductible or coinsurance may apply later. The amount equals the full copay; other cost sharing and final liability follow the processed claim. A sourced zero individual out-of-pocket remainder yields zero to collect for covered in-network care. An inactive status or coverage end before the visit date never authorizes this advance. Missing evidence uses the NMCT $0 no-upfront default. A sourced Stedi office copay may also appear as potential_office_collection with exact eCW and payer identity differences, QMB status and unpriced proposed CPTs; it is conditional and separate from amount_cents. "
    "Contradictory provider-specific payer evidence requires review. evidence_resolution reports "
    "unresolved facts; an in-network tier alone does not establish an amount to collect. A sole card member-ID conflict can be resolved using a completed Stedi response that independently confirms the eCW policy, patient, provider and booked date. The result records card_check.verified_policy_source=ecw and retains the original fields in resolved_conflicts. Card discrepancies retain their evidence and do not set an amount. A completed NMCT Medicare Advantage visit check can use explicit Stedi QMB evidence or check CMS HETS for a matched beneficiary and visit date. A confirmed non-QMB result permits the normal copay calculation. Protected cost sharing remains zero. For an eCW UHC Medicare self policy, a printed UHC ID with the same nine digits plus 00 or a current card without readable identity or policy fields can use the eCW ID through Stedi route 87726. Matching patient, provider and UHC Group Medicare Advantage PPO payer evidence verifies the eCW policy and clears any matching format difference. At NMCT, one covered established office service with a sourced positive copay and unverified QMB protection shows a $0 check-in hold. With exactly two active ordered eCW policies, a saved card conflict that cannot support a card-directed check permits an independent inquiry of the selected first policy using its eCW member ID. card_check.independent_ecw_check records this path; the card discrepancy remains visible and cannot support a positive advance. A matched HealthSelect MA group 13546 virtual visit or POS 11 office 99213 plus punch biopsy 11104 proposal can show a $0 arrival amount only from patient-bound payer office and, for biopsy, surgical zero copay/coinsurance, the published no-deductible rule and verified network. Biopsy authorization, payer order and final claim remain open. A matching patient-specific pending upload sets card_check.reference_only for a conditional published plan reference and never supplies inquiry fields or collection. A matched HPI card can expose card_check.office_copay_cents for office-only planning, not payer-confirmed liability or imaging costs. A matched card may expose card_check.office_visit_copay_pair as a printed, unlabeled office reference; inactive payer coverage authorizes no insured collection from that pair. A matching HPI card replaces an eCW PHCS or MultiPlan network label for payer routing and clears its payer IDs before the Stedi directory search. For NMCT on or after October 30, 2026, a matched active HPI/PHCS or HPI/MultiPlan card can use the dated clinic-stated in-network tier unless provider-specific payer evidence conflicts; this does not establish an HPI allowance. Unmodified 70496 and 70498 may use the published 2026 BCBSTX Other Codes fee as a labeled temporary reference, not another payer allowance or amount to collect. "
    "A Cigna Medicare Supplement card paired with an Original Medicare eCW policy appears as card_check.supplementary_plan. It does not replace the primary payer or verify secondary benefits. A Presbyterian issuer on the card takes precedence over an Aetna Signature Administrators network logo; a fresh card-issuer payer response matching the card identity (including a Presbyterian commercial four-digit subgroup suffix after the printed base group) resolves the visit check and clears the old rejection while preserving the eCW comparison for staff correction. A missing card member ID does not fail comparison. A sole group-number difference on one patient-bound card with matching name and member ID may start one card-group inquiry on the linked eCW payer route even when the card lacks an issuer label or birth date; only a payer response matching that group and subscriber identity clears the visit conflict, and all collection gates still apply. "
    "An exact patient-bound 2026 UHC NM-0006 LIFE1 card with matching Optum or UHC eCW member and payer labels may expose card_check.published_inn_specialist_copay_cents=5000 and published_oon_specialist_copay_cents=8500 with the UHC source even when OCR cannot read the printed name; a conflicting printed name or birth date rejects it. UnitedHealthcare is the card issuer and Optum Care is the LIFE1 administrator. For office CPT 99213 with unknown network tier, the UI shows both published copays and no amount to collect; appointment POS 11 can establish office setting when network POS is absent. The card does not change eCW payer order or establish eligibility. Stedi AAA 52 means provider-plan enrollment rejection, not inactive member coverage. "
    "An Original Medicare envelope AAA 41 with Stedi's U.S. originating IP-chain message returns eligibility_failure.kind=cms_us_ip_restriction. It means no payer benefits were returned; resolve the complete CMS network trace before another inquiry. A saved read can recover this reason from checksum-verified protected evidence without a new transaction. An eCW Part B record has no commercial network tier, and its policy sequence is shown separately from verified payer primacy. A matching saved CPT 99203 can collect a refundable 20% clinic-fee advance with an assumed met deductible under collection_guidance.basis=medicare_assumed_office_advance; encounter_summary.collect_today_cents must match. Known QMB protection and conflicting evidence block the advance, while eligibility and payer coordination remain unverified. A later successful patient-bound Part B check with a met deductible and 20% coinsurance can supersede the rejected-check assumption and collect a refundable primary-share advance under medicare_verified_office_advance for the same bounded office pattern. A BTX or Botox reason with one supported current or comparable historical injection procedure can select that CPT as a provisional model-assisted cost scenario. A bare BTX label without supporting clinical scope selects no procedure; drug units and separate E/M are never guessed. A sourced specialist office copay can appear as a refundable office-only amount to collect in the visit table at the full copay; unresolved BTX services and payer order keep collection_guidance.amount_cents null and final liability unresolved. "
    "A BCBSTX Botox booking asks for office injection benefits first. A sole suggested chemodenervation CPT with a scoped clinic fee and an unambiguous injection term can show botox_preview as a provisional amount, without selecting a billable CPT or authorizing collection. "
    "An uncoded PPO Medical injection preview with patient-bound in-network 0% injection coinsurance, no copay, and $0 remaining on the same medical family deductible and out-of-pocket limit can set a $0 check-in deferral. "
    "An uncoded POS 11 Botox Injection booking may instead use a current patient-bound in-network BCBSTX PPO Medical BY professional-injection daily copay with 0% BY coinsurance and positive same-plan individual and family out-of-pocket remaining balances as a refundable injection-only advance when the clinic approved collect_supported_advance. Verified payments reduce it. The scenario does not select a billable CPT or establish the final patient share; a distinct surgical benefit and processed claim control reconciliation and refunds. "
    "The billable CPT, insurer allowance and final claim share remain unresolved. A patient-bound in-network BCBSTX Preferred Provider Option Medical home Televisit with current 20% POS 10 office coinsurance, no office copay and no complete telehealth allowance can automatically return amount_cents=0 with claim_after_service for an unpriced office follow-up. This is a check-in instruction without staff confirmation; allowed amount and final patient share remain unresolved. Conflicting, stale or adverse evidence prevents the rule. An unedited saved home Televisit previously misclassified as a Botox injection is reprojected on read as an uncoded office follow-up, including one auto-selected provisional injection CPT from completed history, and can use retained matching office benefits. When earlier planning evidence establishes returning-patient status despite a missing eCW visit-type label, established office E/M choices are offered; explicit injection or clinician-selected CPT evidence is preserved, with no new payer call or case write."
    "A patient-bound October 2026 Original Medicare POS 11 four-lesion punch-biopsy preview may include medicare_biopsy_reference: CMS Houston fees and a $61.08–$88.56 conditional primary Part B share before supplementary payment, separately from the check-in collection amount. It does not establish the final patient bill or independently payable duplicate base code. For a current patient-bound NMCT Blue Access PPO specialist POS 11 office visit, distinct standard and Anthem Diamond copays with matched zero office deductible may support the lower copay as a refundable advance across unselected new-patient E/M alternatives under the approved clinic policy. The response labels it as a tier floor, retains the unknown final copay and CPT, and reduces it by verified prior payment. For a matched NMCT BCBSTX generic PPO specialist office booking with fully deductible priced E/M alternatives and approved clinic advance policy, the lowest priced anticipated scenario supplies a refundable arrival advance after verified payments. The billed CPT and final allowance remain open. "
))
async def previsit_estimate(value: _api.PrevisitInput, request: _api.Request, background_tasks: _api.BackgroundTasks = None) -> dict:
    """Estimate suggested or edited visit CPTs from current eligibility and clinic prices.
    A confirmed patient's card read overlaps the eCW appointment read, while the card comparison still precedes any new paid eligibility request.
    A visit 31 calendar days away is eligible for checking unless a later hold applies.
    Uses applicable saved eCW or Stedi benefits, verified network mappings and active clinic rate schedules. A disclosed clinic-price reference may support
    a provisional advance when no contracted allowance is available. The optional
    eCW saved-eligibility read reports an allowlisted OAuth reason code when its
    separate scope is rejected; a successful Stedi 271 remains valid benefit
    evidence. Missing eligibility or secondary-benefit coordination does not
    imply zero liability.
    Staff checks can select a cash quote for an empty eCW Coverage read. Scheduled checks use insurance discovery for missing policies and require explicit evidence for self-pay.
    Explicit dated eCW notes can guide collection or select cash outside the UHC exception; patient-entered healow comments are excluded. Notes do not establish payer eligibility.
    An exact EMG 4 Areas booking automatically quotes the active full arms-and-legs package with NCS alternatives or compatible documented NCS/EMG codes, without staff package selection. It replaces an earlier package choice and shows available planning CPTs directly; confirm four-limb scope before collection.
    Patient-bound card OCR fills only matching missing eCW fields. An exact HPI card match replaces an eCW PHCS or MultiPlan network label for payer routing. If only the
    member ID differs and eCW has one active policy, ClinicForce checks that policy independently.
    An exact payer confirmation records card_check.verified_policy_source=ecw.
    A uniquely supported alternate card uses discovery. An unresolved card discrepancy alone leaves the amount undetermined without editing eCW or repeating a pending request. A matching patient-specific pending upload may set card_check.reference_only for a conditional plan reference, never payer inquiry fields or collection. card_check.supplementary_plan may identify a separate Cigna Medicare Supplement card without changing the Original Medicare primary inquiry or confirming secondary benefits.
    card_check omits image bytes, reports ecw_no_matching_card_document, and may show a matched HPI card's printed specialist copay for office-only planning. A matched card office-visit pair is reported as card_check.office_visit_copay_pair without assigning a specialist amount or establishing active eligibility. A confirmed Cigna card with a matching nine-character base ID plus numeric person suffix may fill a missing eCW group without replacing the inquiry ID; card_check.cigna_card_reference contains printed office terms only. An exact Cigna STC 30 attribution exclusion does not negate separately active coverage; other exclusions still require review.
    An exact patient-bound 2026 UHC NM-0006 LIFE1 card and matching Optum/UHC eCW member and payer labels may expose card_check.published_inn_specialist_copay_cents=5000, published_oon_specialist_copay_cents=8500 and their UHC source URL when OCR cannot read the printed name; a conflicting printed name or birth date rejects it. For one proposed office CPT 99213 with unknown network tier, the UI shows both published copays and leaves collection undetermined pending coverage, provider enrollment, other-payer and QMB checks. UnitedHealthcare is the card issuer; Optum Care administers the LIFE1 route. The card does not alter eCW order, authorize a charge or supply a verified 271 benefit. Stedi AAA 52 identifies provider-plan enrollment rejection, not inactive member coverage.
    A CMS IP-chain access rejection returns cms_us_ip_restriction with no payer benefits. A narrowly matched saved Medicare/Blue Cross CPT 99203 visit may calculate a refundable 20% clinic-fee advance under a clinic-assumed met deductible; known QMB protection blocks it. A later complete Part B response with a met deductible and 20% coinsurance can return medicare_verified_office_advance and a matching encounter collect-today amount for the bounded visit. Correct the originating network trace before another payer check. payment_explanation gives one doctor-only sentence, a reason code, network
    tier, pricing basis, unpriced CPTs and an optional resolved-mismatch note.
    encounter_summary.coinsurance_rounded_per_line is true when individual CPT
    rounding prevents one accurate percentage-of-combined-base explanation.
    A supported fixed office copay is the visit-time collection amount; the
    complete estimated patient share may include later deductible and coinsurance.
    An inconsistent saved CPT coinsurance formula withholds a positive advance.
    A cash fallback names an exact product or clinic contract mapping blocker
    when that blocker prevented an insured amount. For UnitedHealthcare, an
    unresolved insured amount stays in insurance mode and gives a short reason.
    The evidence engine retains a null advance when inputs cannot support a
    charge and no documented check-in deferral applies.
    Staff-facing explanations identify the missing payer, provider, CPT or clinic-rate evidence and the next check; a network value without a matched product and provider says No provider-plan network match.
    Pending or indeterminate eligibility returns eligibility_request_state and a null amount. Unresolved booked card discrepancies hold $0 at check-in until insurance evidence supports another amount. For a completed Stedi visit check, identity.reconciliation_rule=stedi_payer_response binds the payer-returned patient name and member ID without comparing them with eCW registration or Coverage; an eCW difference alone does not block collection. Missing payer-returned identity cannot support a positive insured amount. Saved GET can reproject a prior identity review from a checksum-verified retained 271 without a payer request. Supported advances and approved payer policies still take precedence. For NMCT, potential_office_collection gives the Stedi STC 98 office copay separately from amount_cents, with QMB status and unpriced proposed services. It is conditional and makes no payer request.
    A scoped Blue Cross Clinical Library CPT price can appear in temporary_rate_reference for planning; participation and collection use their own evidence.
    For a matched, active NMCT Choice Plus office visit with CPT 95908 and 95886, an omitted service-date echo can still permit dated UHC Commercial and BCBSTX fallback fee references.
    Payer-order checks use reported coordination effective periods. Expired rows stay in the retained response and a qualifying saved estimate reprices without their collection blocker.
    UnitedHealthcare Medicare Advantage is checked through the UHC payer route;
    the separate Original Medicare integration is outside this workflow.
    benefits.oop_annual_cents reports only a unique individual plan-wide
    out-of-pocket maximum, separate from the remaining balance.
    benefits.oop_annual_conflict_ids and oop_remaining_conflict_ids retain
    same-scope payer row paths when those individual amounts conflict.
    insurance_diagnosis.pricingStatus is PARTIAL_AMOUNT when a known office
    copay is shown but a separately planned CPT remains unpriced.
    A single source-backed suggested CPT plan appears in selected_ids and
    the priced code list together. The doctor may edit it later; pending or
    unknown referral or authorization status does not by itself withhold an
    otherwise supported amount. Explicit denied or expired status still does. A generic EMG
    booking does not select a nerve-study count or muscle examination.
    An explicit unilateral cervical radiculopathy EMG can use a provisional
    five-to-six-study NCS and complete one-extremity needle-EMG scenario when
    no actual count or usable model proposal exists. No separate E/M is added
    without a documented distinct office visit.
    An uncoded new or established consultation leaves the E/M level unselected
    and prices its mutually exclusive code family as alternatives; a common
    supported office copay is collected once, never once per alternative.
    A single explicit office E/M CPT in the selected eCW Encounter.serviceType
    can supply one planned unit when no other visit-linked coded line exists.
    Out-of-network benefit terms are retained; a percentage without a verified
    payer allowed amount never becomes a dollar total. Self-pay uses recorded cash mode or the terminal coverage-recovery fallback
    and configured cash prices, without built-in clinic prices or plan-name
    benefit overrides. Earlier snapshots are unchanged.
    Missing policy/routing or failed identity checks start bounded background
    recovery through linked saved policies, card/OCR, uniquely routed eCW hints,
    discovery and, for eligible enrolled Original Medicare cases, MBI lookup.
    Applicable saved/discovered 271 benefits are reused before another request.
    A unique patient/address/active medical match continues automatically;
    multiple active policies never select a primary without evidence.
    For a matched active UHC member with reported overlapping coverage, a
    COB-supported route may send one separate Stedi COB check. The request uses
    the returned 271 member identity and only a current or past supported
    service date. A future appointment keeps the precise date blocker; reopening
    it on the visit date retries COB from a fresh saved 271 without another 270.
    A missing 271 birth date may use the corresponding matched
    eCW Coverage or Patient date, with its source retained. Its payer roles
    come only from medical other-payer rows and are evidence, not automatic policy ordering
    or proof of the secondary plan's payment. A mismatched identity, unsupported
    route or indeterminate prior COB submission never triggers a paid retry.
    Recovery may try up to two recorded prior addresses
    after completed no-match responses, never guessing identifiers or replaying
    an indeterminate submission. Pending results are read from /cases/{id}/previsit.
    recovery.coverage_status is VERIFIED, REVIEW_REQUIRED, or NOT_FOUND;
    NOT_FOUND describes a completed empty electronic search with no earlier
    active payer response, not uninsured. An earlier active 271 with an empty
    follow-up search remains REVIEW_REQUIRED until identity is reconciled.
    Returned policies rejected by identity filtering remain REVIEW_REQUIRED.
    Labeled appointment-note payer/member candidates are retained without a
    Coverage record; they never supply an inferred subscriber or eligibility.
    An eCW patient no-match/ambiguity returns HTTP 409 with code
    ecw_patient_selection_required before payer requests; staff must confirm
    a patient through the lookup workflow.
    Terminal and unavailable searches do not imply pending recovery. recovery.exhausted stays false until every applicable stage finishes; recovery.steps records outcomes and unavailable prerequisites.
    Completed recovery without usable coverage or a supported insured amount falls back to configured cash unless staff retained Insurance or the payer is UHC. Missing cash rates leave amount_cents null.
    Office estimates reconcile corroborated Cigna base/suffix identifiers, use the
    rendering provider specialty and visit setting, scope named TMJ exclusions to
    linked clinical context, and recognize provider-specific network evidence.
    identity.reconciliation_rule and benefits.excluded_service_evidence_ids retain
    the applied rules; appointment_context.rendering_provider.specialty_evidence
    identifies an optional public NPPES fallback. Unknown ledger values remain
    unknown, and missing cards or contract rates do not alone block a verified
    fixed office copay.
    A Cigna 271 that explicitly directs medical benefit questions to Allegiance
    can trigger separate administrator office and plan inquiries. Matched
    administrator terms retain their own source and group; a patient-bound
    twelve-character Cigna base ID can reconcile with its two-digit suffix.
    For NMCT POS 11 visits, clinic-attested Cigna participation on this route
    is labeled clinic_attested_cigna_tpa and yields to contrary provider evidence.
    Coverage source is benefit_source for returned eligibility, otherwise the
    eCW policy or discovery state. network_evidence includes document_id,
    document_label and locator only when the applied clinic network profile
    traces to the same practice's uploaded PDF contract. The document route
    requires a staff session and serves the original PDF.
    A current signed same-payer agreement may set network_source to
    clinic_group_agreement only with a member-network link and exact verified
    rendering, billing and office scope. A Texas BlueCard PPO link can combine
    a patient-bound distinct Blue home-plan verifier with the signed agreement's
    BlueCard clause and Blue Choice PPO attachment; network_evidence retains
    the clause page and home-plan evidence path. Product, provider and office
    mismatches leave the tier unresolved. A selected provisional CPT suggestion
    remains editable and is not final coding.
    Its decision distinguishes participating, nonparticipating, exclusion from
    the available agreement, and lack of applicable evidence. A separate
    agreement_exclusion retains the source-linked excluded agreement when
    another source establishes the provider tier.
    payer_source identifies eCW Coverage.payor, appointment notes, card OCR or
    verified Stedi discovery when that source is known. A stored clinic network
    candidate remains separate from patient-specific participation; a broad PPO
    description does not activate an exact contract product mapping. An explicit
    Stedi planNetwork name can resolve a generic PPO/HMO label only when it
    matches the dated provider contract and eligibility identity/date checks.
    insurance_diagnosis separately reports identity, eligibility and pricing status,
    raw/retained/verified candidate counts, enrollment state and specific blockers.
    A missing out-of-network payer allowance is separate from a missing
    in-network contract rate and an unsourced provider network label.
    A prior enrollment failure does not block a current active Stedi 271.
    eCW Coverage.subscriber references are resolved to patient-linked identities.
    Dated payer evidence can automatically reconcile a stale subscriber/relationship
    using the same full member ID and corroborating patient, address or policy
    evidence. A one-edit surname difference additionally requires matching DOB,
    first name, full member ID and address. benefits.policy_match records applied
    policy differences; original eCW evidence remains unchanged. There is no
    policy-reconciliation input form or write endpoint. Neither API is treated
    as a roster of all members enrolled in a plan.
    Protected recovery.candidates retain partial subscriber/dependent identities;
    absent subscriber DOB stays null and does not discard a dependent's policy.
    Library rules are prepared automatically before pricing. library_pricing
    retains source processing summaries and missing dependencies. Candidates
    expose identity_status, group_number and dated coverage_evidence separately.
    Multiple policy/payer suggestions are optional; choosing one for display
    does not submit eligibility or postpone terminal automatic cash fallback.
    requirement_evidence separately reports referral and authorization status,
    reason, source, workbook verification channel/contact and portal URL, and
    an applicable original contract PDF page. Referral referral_obtained and
    authorization pa_approval report member-specific clearance separately from
    the published requirement; legacy approval_status remains for older clients.
    A single BCBSTX PPO physician-office E/M CPT 99202-99205 or 99212-99215 may have Not required referral and authorization decisions under scoped clinic rules only with active, patient-bound, in-network visit coverage; inactive coverage or a conflicting exact payer signal does not inherit them.
    Official rule sources include URL, version, effective dates, verification date and applied product/CPT scope. Its procedures array reports
    the same conservative decision for each returned planned or conditional CPT; a visit with any
    established required selected procedure remains Required while other CPTs can lack
    a sourced rule. candidate_requirements reports each unselected suggested or recommended CPT
    separately and does not affect the selected-visit summary. An unselected
    E/M alternative may show a conditional exact-CPT rule; differing or missing
    alternatives do not become a visit-wide Yes or No. The current case identity
    takes precedence over older nested benefit identity before contract, matrix
    or payer rules establish an applicable answer. A generic payer label such as
    United Healthcare cannot match an exact-product rule. The Texas Choice Plus
    no-referral rule requires all specific product labels to identify Choice Plus.
    Source entries include an
    original Library document ID or an official manual/retained Stedi check URL
    when available. A link to a check that does not state a
    requirement is context, not a yes/no rule. encounter_summary separates
    collect_today_cents from the
    complete patient total and later balance; unavailable amounts remain null.
    Its complete component breakdown includes the coinsurance percentage and
    post-deductible base. allowed_cap_adjustment_cents reports the reduction to
    the payer allowed amount separately from oop_adjustment_cents, which reports
    the reduction under the applicable remaining out-of-pocket limit. The saved
    amount card itemizes these values only when they reconcile to collection.
    encounter_summary.integrity_error names a detectable mismatch between
    selected-CPT shares, their component amounts, and the saved collection after
    recorded payment; the unsafe positive advance is withheld in both collection
    guidance and encounter summary, with payment_explanation.reason_code set to
    calculation_conflict for a one-line staff action.
    Each price_range line reports a typed rate_resolution status and the exact candidate rows supplied to the calculator. Aetna database fees report allowed_basis=aetna_fee_schedule after category, visit-date and code matching, even when a patient-bound active payer response echoes another date;
    for a patient-bound, date-matched in-network Choice POS II new-patient office visit, the same sourced specialist copay and resolved Aetna fee across unselected E/M alternatives can return one refundable collection_guidance.amount_cents with collection_rule.mode=aetna_common_office_copay_advance; final CPT selection and claim allowance remain open.
    Cigna Commercial, Wellpoint Advantage, UHC Commercial, Humana Medicare, and MultiPlan PHCS database rows report allowed_basis=payer_fee_schedule. Missing codes remain unpriced; an allowed fee alone does not establish the patient's share.
    Exact plan and CPT research comes from the bundled three-sheet NMCT matrix
    or a valid current Clinical Library plan_matrix upload; research is labeled
    and never implies a successful portal check or authorization approval.
    A generic PPO/HMO description cannot defeat the unique scoped clinic
    contract. A current, explicit payer requirement for a selected CPT is Yes
    even when static research lacks the exact member product; absent payer
    indicators do not establish No.
    A second automatic Stedi inquiry can supply exact selected-CPT and
    place-of-service authorization terms for the same bound member. Its
    matched terms take precedence over broad matrix research.
    Conflicting or incomplete requirement evidence remains verification required.
    Card and policy reconciliation never supplies the negotiated rate.
    """
    session = await _api._session(request)
    return await previsit_for_session(value, session, request, background_tasks)
async def previsit_for_session(value: _api.PrevisitInput, session: dict, request: _api.Request,
                               background_tasks: _api.BackgroundTasks | None = None) -> dict:
    """Run the same previsit business logic for staff and scheduled jobs."""
    prior_cases = await saved_visit_cases(_api, session)
    review_service_date = saved_visit_review_date(prior_cases, value.appointment_id)
    appointment = await load_previsit_appointment(session, value, request, review_service_date)
    if isinstance(appointment, _api.JSONResponse):
        return appointment
    inputs, source, card_task, confirmed_patient_id = appointment
    codes = _api._previsit_codes(inputs)
    result: dict[str, _api.Any] = {"appointment_id": value.appointment_id, "service_date": inputs["service_date"],
        "payer": source.get("payer"), "plan": source.get("plan"), "visit_type": inputs.get("visit_type"),
        "reason": inputs.get("appointment_reason") or inputs.get("appointment_type") or inputs.get("reason"), "codes": codes, "benefits": None, "price_range": None,
        "suggestions": None, "issues": [], "checked_at": None,
        "ecw_saved_eligibility": {k: v for k, v in source['saved_eligibility'].items() if not k.startswith('_')}, "ecw_coverage_active": source.get('active_coverages', 0) > 0}
    coverage = _api._coverage_snapshot(inputs, source)
    async def incomplete_result(terminal_reason: str | None = None):
        if terminal_reason:
            for prior in prior_cases:
                if (prior.get('previsit_context', {}).get('source', {}).get('appointment_id') == value.appointment_id
                        and any(prior.get(key, {}).get('request_state') in {'pending', 'indeterminate'}
                                for key in ('previsit', 'previsit_discovery'))):
                    held = _api.deepcopy(prior)
                    held['previsit_discovery'] = {**held.get('previsit_discovery', {}),
                        'request_state': 'indeterminate', 'outcome': None, 'exhausted': False}
                    return _api._previsit_result(held, session['practice_id'])
        binding = _api._visit_context_token(inputs, source)
        case = await _api.run_in_threadpool(_api.store.create_case, session['patient_id'], '', binding,
            {'source_mode': 'commercial_previsit', 'previsit': {'request_state': 'not_requested'}},
            expected_intake_updated_at=session['intake']['updated_at'],
            workflow_slot='commercial-unresolved:' + binding, **_api._scope(session))
        result['check_id'] = case['id']
        result['benefits'] = _api._previsit_benefits({}, coverage, inputs['service_date'])
        await _api.run_in_threadpool(_api._finish_previsit, result, case, inputs, source, None, session, '')
        if terminal_reason:
            case['previsit_discovery'] = {'request_state': 'complete', 'outcome': 'not_available',
                'exhausted': True, 'reason_code': terminal_reason, 'stage': 'not_available',
                'steps': {'payer_checks': terminal_reason}, 'checked_at': _api._now()}
            if terminal_reason == 'stedi_unavailable' and _api.object_store.enabled():
                case['previsit_discovery']['identity_binding'] = _api._recovery_binding(inputs, source)
                await _api._recover_saved_policy(case, session, provider, allow_query=False)
        return _api._previsit_result(await _api.run_in_threadpool(_api._save, case, session, 'previsit-awaiting-coverage'), session['practice_id'])
    check_from = ((source.get('coverage_period') or {}).get('start') or '')[:10] or None
    if prior_cases:
        holds = [_api._insurance_check_from(row) for row in prior_cases
                 if row.get('previsit_context', {}).get('source', {}).get('appointment_id') == value.appointment_id
                 and _api._insurance_check_from(row)]
        if holds:
            check_from = max([*holds, *([check_from] if check_from else [])])
    inputs['_selected_service_types'] = inquiry_service_types(
        prior_cases, value.appointment_id, inputs, source, session['practice_id'])
    timing = _api._eligibility_timing(inputs['service_date'], check_from)
    if timing:
        if card_task:
            card_task.cancel()
        result['eligibility_timing'] = timing
        _api.collection_event('previsit_deferred', practice_id=session['practice_id'], intake_id=(session.get('intake') or {}).get('id'),
                         stage='eligibility', reason_code='outside_check_window')
        return await incomplete_result()
    billing_note = _api.ecw_billing.collection_note(source.get('appointment_fields') or [])
    no_ecw_coverage = _api.ecw_billing.cash_without_coverage(source)
    if (source.get('self_pay_recorded') or (billing_note or {}).get('kind') == 'self_pay'
            or no_ecw_coverage):
        if card_task:
            card_task.cancel()
        _api.collection_event('previsit_deferred', practice_id=session['practice_id'], intake_id=(session.get('intake') or {}).get('id'),
                         stage='eligibility', reason_code='no_ecw_coverage' if no_ecw_coverage else 'self_pay_recorded')
        return await incomplete_result()
    card = await load_visit_card(session, inputs, source, card_task, confirmed_patient_id)
    original_group = inputs.get('group_number')
    original_token = _api._visit_context_token(inputs, source)
    result['card_check'] = _api._compare_card_hints(card, inputs, source)
    support_saved_card_conflict(_api, prior_cases, card, result['card_check'], inputs, source)
    retain_saved_group_binding(_api, inputs, card, result['card_check'], prior_cases, original_token, original_group)
    setting, confirmed_at = telehealth_setting(_api, value, inputs, prior_cases, original_token)
    if setting:
        inputs['place_of_service'] = setting['place_of_service']
        inputs['telehealth_modality'] = setting['modality']
        result['telehealth'] = setting
        source['_telehealth_base_token'] = original_token
        source['_telehealth_confirmed_at'] = confirmed_at
    coverage = _api._coverage_snapshot(inputs, source)
    result['payer'] = source.get('payer')
    _api.collection_event('card_precheck', practice_id=session['practice_id'], intake_id=(session.get('intake') or {}).get('id'),
                     stage='before_eligibility', outcome=result['card_check']['status'], count=card.get('count', 0))
    rendering = source.get("rendering_provider") or {}
    billing = source.get("billing_provider") or {}
    rendering_npi = str(rendering.get("npi") or (inputs.get("rendering_provider") or {}).get("npi") or "")
    billing_npi = str(billing.get("npi") or "")
    organization_name = str(billing.get("name") or session.get("staff", {}).get("practice_name") or "")
    rendering_first, rendering_last = str(rendering.get("first_name") or ""), str(rendering.get("last_name") or "")
    provider = {"rendering_npi": rendering_npi, "rendering_first": rendering_first,
                "rendering_last": rendering_last, "billing_npi": billing_npi,
                "organization_name": organization_name}
    card_member_conflict_only = _unique_ecw_member_conflict(result['card_check'], coverage) and (
        not result['card_check'].get('alternative_supported') or result['card_check'].get('uhc_medicare_zero_suffix'))
    if card_member_conflict_only:
        result['issues'].append('Checking the unique eCW policy with UnitedHealthcare to verify the printed 00 suffix.' if result['card_check'].get('uhc_medicare_zero_suffix') else 'The card member ID differs from eCW; checking the unique eCW policy without using the card number.')
    if result['card_check']['status'] in {'conflict', 'multiple_cards'} and not (card_member_conflict_only or _prepare_independent_ecw_check(result, coverage, source, inputs['service_date'])):
        conflicting = result['card_check']['status'] == 'conflict'
        kind = 'card_conflict' if conflicting else 'multiple_cards'
        result.update(eligibility_error=kind, eligibility_failure={
            'kind': kind, 'title': 'Insurance policy verification' if conflicting else 'Multiple card sets on file',
            'detail': ('The card member ID, group, or insurer differs from the eCW policy.' if conflicting
                       else 'ClinicForce could not match one saved card set to the selected eCW policy.'),
            'action': ('ClinicForce will check the card with its unique supported payer route.' if conflicting and result['card_check'].get('alternative_supported') else
                       'ClinicForce is holding check-in collection while policy evidence is unresolved.'),
            'codes': [], 'attempted_at': _api._now()})
        result['issues'].append(result['eligibility_failure']['detail'])
        if conflicting and result['card_check'].get('alternative_supported'):
            return await _api._begin_coverage_discovery(result, session, inputs, source, provider, background_tasks,
                result['eligibility_failure']['detail'], refresh_benefits=value.refresh_benefits)
        return await incomplete_result()
    intake_policy = intake_coverage(coverage, session, source)
    saved_result = None
    if not setting and intake_policy == coverage:
        saved_result = await reuse_saved_eligibility(_api, result, session, inputs, source, coverage, prior_cases)
    if saved_result is not None:
        return saved_result
    if not ((_api.re.fullmatch(r"\d{10}", rendering_npi) and rendering_first and rendering_last) or
            (_api.re.fullmatch(r"\d{10}", billing_npi) and organization_name)):
        result["issues"].append("eCW did not return a matched provider name and NPI needed for the payer check.")
        _api.collection_event('previsit_deferred', practice_id=session['practice_id'], intake_id=(session.get('intake') or {}).get('id'),
                         stage='eligibility', reason_code='provider_identity_missing')
        return await incomplete_result('provider_identity_missing')
    api_key = _api.stedi_financial.credentials(session["practice_id"])
    if (_api.os.getenv("STEDI_EXECUTION_MODE", "off") != "commercial_pilot" or
        _api.os.getenv("STEDI_LIVE_ELIGIBILITY_ENABLED", "false").lower() != "true" or
        not api_key or not _api.object_store.enabled()):
        result["issues"].append("Live Stedi eligibility or protected response storage is not configured.")
        _api.collection_event('previsit_deferred', practice_id=session['practice_id'], intake_id=(session.get('intake') or {}).get('id'),
                         stage='eligibility', reason_code='stedi_unavailable')
        return await incomplete_result('stedi_unavailable')
    usable_coverage = (coverage['active_coverages'] >= 1 and coverage['coverage_id'] and
                       coverage['relationship'] and all(coverage.get(key) for key in ('subscriber_first', 'subscriber_last')))
    if not usable_coverage or not source.get('payer'):
        detail = ('eCW did not return one usable primary policy with member and policyholder details for this visit.'
                  if not usable_coverage else 'eCW did not return an insurer name for the selected policy.')
        return await _api._begin_coverage_discovery(result, session, inputs, source, provider, background_tasks, detail,
                                               refresh_benefits=value.refresh_benefits)
    payer_routes = []
    uhc_ecw_check = prepare_uhc_medicare_ecw_check(result['card_check'], coverage, source)
    try:
        payer = await _api.stedi_payers.search_payer(str(source["payer"]), source.get("payer_identifiers") or (['87726'] if uhc_ecw_check else []), api_key, plan=source.get("plan"), candidates=payer_routes)
    except (_api.httpx.HTTPError, ValueError):
        return await _api._begin_coverage_discovery(result, session, inputs, source, provider, background_tasks,
            'The payer directory is unavailable. Continuing with other automatic coverage sources.',
            refresh_benefits=value.refresh_benefits)
    if not payer:
        return await _api._begin_coverage_discovery(result, session, inputs, source, provider, background_tasks,
            'The eCW payer name and ID did not identify one Stedi route. ClinicForce is checking the same policy through insurance discovery.',
            refresh_benefits=value.refresh_benefits, payer_routes=payer_routes)
    payer_id = payer["stediId"]
    inquiry_coverage = (await telehealth_inquiry_coverage(_api, prior_cases, inputs, source,
        original_token, payer_id, coverage)) if setting else intake_policy
    requested_stc = _api._payer_previsit_service_types(payer_id, inputs)
    if payer_id == 'QDTRP' or payer_id == 'KMQTZ' and uhc_ecw_check and requested_stc == ['98', '30']:
        # Use one service type per BCBSTX inquiry and for the independent UHC office check.
        requested_stc = [code for code in requested_stc if code != '30'] or ['30']
    result['requested_service_types'] = requested_stc
    result["stedi_payer"] = {"name": payer.get("displayName"), "id": payer_id}
    try:
        inquiry_stc = requested_stc[0] if payer_id == 'QDTRP' else requested_stc
        inquiry_pos = None if _api.visit_estimate.telehealth_pos_unresolved(inputs) else inputs.get('place_of_service')
        body = _api.stedi_request_body({"stedi_payer_id": payer_id}, provider, inquiry_coverage, inputs["service_date"], inquiry_stc, allow_demographic=not inquiry_coverage.get('member_id'), place_of_service=inquiry_pos)
        basic_body = _api.stedi_request_body({"stedi_payer_id": payer_id}, provider, inquiry_coverage, inputs["service_date"], inquiry_stc,
                                        include_identity_hints=False, allow_demographic=not inquiry_coverage.get('member_id'),
                                        place_of_service=inquiry_pos)
    except _api.commercial.CommercialError as exc:
        result["issues"].append(str(exc))
        return await incomplete_result()
    binding_data = {"coverage": coverage, "payer": payer_id,
        "provider": provider, "service_date": inputs["service_date"]}
    if inquiry_coverage != coverage:
        binding_data['inquiry_coverage'] = inquiry_coverage
    if setting:
        binding_data['telehealth'] = result['telehealth']
    binding = _api.hashlib.sha256(_api.json.dumps(binding_data, sort_keys=True).encode()).hexdigest()
    slot = "commercial-previsit:" + _api.hashlib.sha256(f"{value.appointment_id}:{binding}".encode()).hexdigest()
    try:
        case = await _api.run_in_threadpool(_api.store.create_case, session["patient_id"], "", binding,
            {"source_mode": "commercial_previsit", "previsit": {"request_state": "not_requested"}},
            expected_intake_updated_at=session["intake"]["updated_at"], workflow_slot=slot, **_api._scope(session))
    except _api.store.StaffCaseConflict as exc:
        raise _api.HTTPException(409, str(exc)) from exc
    result["check_id"] = case["id"]
    if (case.get('previsit_context') or {}).get('context_token') == _api._visit_context_token(inputs, source):
        result['suggestions'] = case['previsit_context']['result'].get('suggestions')
    elif inputs.get("reason"):
        result["suggestions"] = await _api.run_in_threadpool(
            _api.cpt_suggester.suggest_preliminary_cpt_codes,
            str(inputs["reason"])[:8000] + f"\nPatient visit status from eCW: {inputs.get('visit_type') or 'unknown'}.",
            source.get("recent_completed_appointments"), policy=await _api.run_in_threadpool(cpt_policy.load_for_request, session['practice_id']))
    reused_result = await reuse_previsit_case(
        _api, case=case, result=result, inputs=inputs, source=source,
        session=session, coverage=coverage, provider=provider,
        background_tasks=background_tasks, requested_stc=requested_stc,
        payer_id=payer_id, refresh_benefits=value.refresh_benefits, api_key=api_key,
        body=body, basic_body=basic_body, payer=payer,
    )
    if reused_result is not None:
        return reused_result
    return await submit_previsit_eligibility(
        _api, payer=payer, provider=provider, api_key=api_key,
        session=session, case=case, result=result, coverage=coverage, inputs=inputs, source=source, background_tasks=background_tasks,
        requested_stc=requested_stc, body=body, basic_body=basic_body, refresh_benefits=value.refresh_benefits,
        card_candidate=_api.stedi_discovery.card_candidate(card.get('fields') or {}, inputs, source)
        if result['card_check']['status'] in {'matched', 'filled_missing'} else None,
    )
