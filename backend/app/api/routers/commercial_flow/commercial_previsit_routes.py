"""Commercial previsit routes workflow."""
from __future__ import annotations
import base64
from app.api.routers import commercial_estimator as _api
from app.insurance import cpt_policy
from .commercial_previsit_protection import saved_projection
from .commercial_previsit_reuse import SAVED_RESPONSE_UNAVAILABLE, saved_benefits_for_review

@_api.router.get('/cases/{case_id}/previsit', description='Read and reprice the saved insured visit from retained payer evidence and current clinic fees without a new eligibility request. For a UHC Medicare Advantage office visit missing the response date, a matched original office request and retained CMS protection clearance can support a single refundable specialist copay even when the remaining medical limit is unavailable. A contradictory date or unverified protection cannot establish this advance. A saved AAA 72 member ID rejection takes priority over empty discovery unless later evidence resolves the policy. One verified Cigna OAP office Botox injection without a confirmed injection copay can defer collection at $0. After Cigna AAA 72, completed patient-matched discovery with one expired Cigna policy and only inactive alternatives can return EXPIRED and practice_cash_price less verified payments unless Insurance was selected. An eligible insured visit with unresolved full pricing can return visit_fee_estimate with the per-CPT fee source, coinsurance, applicable out-of-pocket reduction, verified payments and remaining conditional share. The EMG alias is emg_fee_estimate. Collection guidance reports the amount due separately. When a payer copay determines collection, collection_guidance.copay_type identifies the applicable benefit, such as Specialist office visit. An unedited generic EMG alternative-only estimate can project a single editable provisional testing bundle and request automatic LLM replanning on the next visit-check POST. Terminal NMCT booked insured estimates without a supported advance return zero claim-after-service collection. For one eligible NMCT Aetna office E/M, an in-network STC 98 employee-only specialist benefit at POS 11 supports a provisional copay when the payer identifies the patient as the subscriber. Saved reads verify older subscriber scope against the retained 271 and identity binding. The advance retains the payer date, applies fee and benefit caps, and deducts verified payments. The signed BlueCard family office deposit supports resolved scoped BCBSTX fallback fees with explicit deductible applicability and an individual out-of-pocket cap. A scoped Choice Plus diagnostic-only visit can calculate a zero arrival amount from explicitly zero diagnostic cost sharing after corroborating the zero additional-coverage benefit limitations. For eligible HSA Aetna Choice POS II family-tier E/M alternatives, a dated medical family balance and office coinsurance support the lowest proposed clinic fee share as a refundable advance, less verified payments; prior-date evidence gives a conditional range and $0 advance. A unique applicable positive booked visit copay with a positive remaining out-of-pocket balance sets the visit advance to the full copay once. The allowance, separate copay maximum and recorded payments do not reduce the visit amount. zero or missing copays use the existing pricing calculation. Verified UHC Medicare Advantage specialist office benefits use explicitly scoped BY rows and defer collection to the claim at $0 while QMB protection is unresolved. A rejected malformed MBI on a booked single active eCW Part B record with exhausted empty automatic recovery retains unverified insurance and returns a $0 claim-after-service arrival decision. A booked NMCT insured visit with completed active patient-bound in-network eligibility and no selected or priced CPT can return a zero check-in advance under claim_after_service / clinic_zero_arrival_default. CPT candidates remain provisional and final patient liability follows the claim. Booked card discrepancies are checked against the original verified payer evidence. A sole confirmed eCW policy can clear the mismatch for the visit; an unresolved discrepancy alone leaves the amount undetermined. A booked Medicare Advantage visit can use an exact retained CMS HETS receipt or explicit plan QMB evidence without another eligibility submission. A confirmed non-QMB finding permits the usual copay calculation. A verified UMR Choice Plus office result retains its guarded UHC Commercial fee mapping only while the protected payer response, patient-bound group, provider, date and current clinic roster still match. A missing commercial insurer CPT fee uses a matching scoped BCBSTX Clinical Library fee as a labeled provisional calculation basis; when neither fee exists, the response names the CPT and insurer schedule needing an entry. A scoped Blue Cross clinic fee shown only as a provisional reference replaces a duplicate fee-entry prompt with a product and BlueCard allowance confirmation. A card member-ID discrepancy remains visible but does not by itself block the approved exact-match BlueCard office refundable deposit. A saved exact-product BlueCard visit reapplies a current signed Clinical Library contract before considering a shared-word product roster. A positive in-network individual deductible remaining defaults to applying to each CPT only when payer applicability is unstated; explicit exceptions and conditional benefits take precedence and the assumption is labeled. For a complete Stedi response, the estimate uses the payer-returned patient, member, group and subscriber values without comparing them with eCW; a checksum-verified saved response can refresh a prior identity review. For exact patient-bound 2026 FEP Blue Focus diagnostic CPT 95908 or 95886, the published Preferred 30% after-deductible term can resolve matching payer diagnostic rows only with scoped Blue Choice PPO participation; fallback fees are provisional. A saved single-CPT office price may refresh its matched clinic rate and use the full-individual-deductible invariant for a refundable advance when approved collection policy and other guards pass; the calculation leaves the disputed coinsurance percentage unresolved. A saved Blue Access PPO specialist office result can reapply the guarded lower specialist tier copay as a refundable advance when the original 271, clinic network evidence and approved collection policy still match; the billed CPT and final copay remain open. A saved matched BCBSTX generic PPO specialist office booking can reapply the lowest fully deductible priced E/M alternative as a refundable advance under the approved clinic policy, reduced by verified payments. Collection remains subject to applicable payer benefits and billing protections. A saved unresolved insured visit also returns payer_call_resolution with missing visit inputs, a payer-specific question list, and a safely sourced provider phone when available; the call plan never sets a collection amount. The exact 2026 Texas UHC Dual Complete QMB office rule can still project $0 for a qualifying CPT 99203 or 99213 without an allowance.')
async def saved_previsit(case_id: str, request: _api.Request) -> dict:
    """Read saved recovery without submitting or retrying a paid transaction.

    recovery.coverage_status is VERIFIED, REVIEW_REQUIRED, NOT_FOUND, or EXPIRED. After Cigna AAA 72, matched expired coverage and only inactive alternatives can return EXPIRED and practice_cash_price less verified payments unless Insurance was selected.
    NOT_FOUND means a completed search returned no policies and no earlier
    active payer response was retained. A retained active response with an
    empty follow-up search is REVIEW_REQUIRED, never an uninsured conclusion.
    recovery.state separately reports pending/indeterminate transport state.
    Coverage verification does not imply that a price is available.
    A checksum-verified saved CMS IP-chain AAA 41 rejection can refresh eligibility_failure.kind to cms_us_ip_restriction without another 270; coverage and insured amount remain unverified. A narrowly matched Medicare/Blue Cross CPT 99203 can return a refundable 20% clinic-assumed met-deductible advance in collection_guidance.amount_cents and matching encounter_summary.collect_today_cents; known QMB protection or conflicting evidence blocks it. A later complete patient-bound Part B response with a met deductible and 20% coinsurance can return medicare_verified_office_advance for the same Medicare-first/Blue Cross-second CPT 99203 office pattern, with independent visit-summary validation; known QMB, Medicare-secondary, conflicting evidence and no-collection instructions block it. evidence_resolution reports each field's source findings and precise
    remaining action after the shared estimator evaluates saved evidence.
    Saved reads project NMCT insurer, routine office CPT and Stedi copay rules including collection_guidance.copay_type. An intact protected 2026 FEP Blue Standard response can refresh a Preferred $40 office copay and deductible waiver under current clinic policy without a payer call or write. Older Humana Medicare-risk HMO saves recover the product category from the checksum-verified response before current database CPT repricing and collection. plan_details.stedi.response_payer_name records the organization that answered the protected eligibility response; it does not identify a plan product.
    benefits.reported_secondary_payer names one dated, patient-bound medical
    271 secondary payer; it does not verify Medicare entitlement or claim order.
    An uncoded saved Cigna BTX visit can rebind its selected policy from the hash-verified protected 271 without a new payer call. Fresh saved Cigna responses are reparsed without treating an exact
    "Attribution Status - Not applicable" STC 30 exclusion as inactive coverage.
    Card-printed tiered office copays remain reference-only until visit coverage, network, service and collection checks pass.
    aetna_office_planning shows conditional Commercial specialist shares within seven days, or the separate patient copay and Aetna plan remainder for a matched Value Plus PPO response one day early. A saved hash-verified Aetna self-policy response may refresh a previously unresolved identity on read. A saved hash-verified UHC self-policy office response can similarly return identity.status warning with reconciliation_rule uhc_middle_name_variant when Stedi's first name plus middle initial corresponds to eCW's two given names and member, birth date, surname and policy anchors match; the source differences remain visible. A telemedicine-only coinsurance row does not establish in-person office coinsurance. For one established Choice POS II in-person office CPT with patient-bound benefits, $0 remaining deductible, one linked $0 remaining individual in-network medical out-of-pocket balance, and an approved clinic Aetna fee, collection_rule.mode aetna_office_individual_oop_deferral returns $0 at check-in even for an exact one-day payer date echo. aetna_office_planning.gross_coinsurance_cents exposes the fee-times-coinsurance illustration; coinsurance_scope identifies a telemedicine-only row, which is not described as an in-person office rate. The medical cap drives the zero collection decision, and the UI shows the illustrative adjustment and modeled payer share. The fee is a clinic reference and final claim liability may differ. A scoped 2026 clinic attestation can label the exact product, group, rendering provider and office setting in network with network_source clinic_attested_aetna_office; it is not a payer participation statement. For one exact Aetna Medicare (V01) ESA PPO office E/M visit, a confirmed patient-bound $0 remaining individual out-of-pocket balance returns $0 at check-in even when the payer service-date echo differs; the date warning and claim-after-service status remain visible. Other prior-date planning remains conditional and not collectible. For a single Aetna commercial POS 10 video CPT 99213 with active patient-bound benefits, a recent payer date echo, one POS 02 specialist telemedicine coinsurance row and zero copay, linked zero remaining medical deductible and positive remaining individual out-of-pocket balance, and a clinic Aetna fee, collection_rule.mode aetna_clinic_assumed_televisit gives an estimated check-in advance. It assumes the returned telemedicine term, unknown network tier and routine requirements apply; it caps rounded coinsurance by the reported remaining out-of-pocket balance and subtracts recorded payments. Explicit adverse evidence or a conflicting source prevents the rule. This is a clinic assumption, not a payer-confirmed allowance or final claim liability.
    A saved Cigna OAP specialist video visit can reapply the current member-bound
    payer office copay with zero office deductible and coinsurance without a new
    Stedi call; a readable matched card must agree with the payer copay.
    An unresolved Cigna POS 10 visit returns scoped clinic and cash references plus a provider call checklist in cigna_price_resolution; these do not set the amount or send a payer request.
    A matched UHC HealthSelect MA PPO group 13546 virtual visit or exact POS 11
    office 99213 plus punch biopsy 11104 proposal can show a $0 arrival amount
    from matched zero payer copay/coinsurance and the published no-deductible rule.
    Office biopsy requires separate office and surgical payer benefit rows; billed codes, biopsy authorization, payer order, and final claim stay open.
    Flat Stedi 271 ZZ industry codes are interpreted as benefit places of
    service; appointment_context.place_of_service reports the planned setting.
    Older saved NMCT Cigna office checks with no copay are read-only reprojected
    from their hash-verified protected 271 before collection is recalculated.
    An NMCT Cigna specialist office response can return one POS 11
    copay as a refundable advance with basis cigna_refundable_office_copay
    while the provider network remains unknown. The advance is separate from
    final patient liability and is reconciled and refunded after the claim.
    NMCT (practice_id primary) uses a current Clinical Library insurer contract
    for its HMO, PPO and Medicare Advantage products' in-network tier.
    A current patient-bound Cigna PPO office visit can use NMCT’s dated clinic attestation when Stedi, visit and clinic rendering NPIs agree. Its network_source is clinic_attested_cigna_ppo, not payer confirmation; saved reads recheck the hash-verified response. Other Cigna products without participation evidence remain network unknown; other payer paths can use scoped clinic rules.
    Old clinic-derived out-of-network prices are cleared for recalculation.
    Other practices still use dated group-network contracts; absent Blue
    agreements can select clinic_no_blue_contract. Network tier alone does not
    establish a collectible amount.
    If the protected raw payer response cannot be reopened, same-context saved
    benefit terms may remain with benefits.historical_only and a source error;
    they cannot authorize an insured collection. A changed policy context does
    not inherit them.

    Parseable candidates include protected member/subscriber/dependent details,
    nullable subscriber DOB, source and verification reason_codes. Only this
    authenticated patient/practice scope may read them. A completed legacy
    response may be reparsed and its diagnosis saved, without payer submission
    or automatic adoption. Historical snapshots are unchanged.

    insurance_diagnosis separates raw/retained/verified response counts from
    activePolicyCount, the distinct active medical-policy identity count.
    Copies of one policy with conflicting applicable evidence return
    same_policy_evidence_conflict for review, without asserting COB.
    The diagnosis also separates
    identityStatus, eligibilityStatus, pricingStatus, reasonCodes, states,
    pricingReasons and enrollment status. identityStatus is PAYER_RESPONSE_MISSING
    before a dated payer benefit response exists. reasonCodes distinguishes an unverified
    provider network from an in-network contract-rate gap and an out-of-network
    payer-allowance gap. A prior enrollment failure is retained for audit but
    is not a current blocker after a current active Stedi 271. An active,
    patient-bound 271 stays verified after inconclusive discovery; its recovery
    status is separate. Active payer benefits and a conflict between active
    coverage and a service-specific restriction stay in insurance review,
    including older automatic cash saves, unless staff explicitly chose cash.
    A complete Stedi response can refresh a prior identity review from its
    checksum-verified protected 271; this saved read never submits a payer transaction. Scheduled checks run two calendar days before the visit. An empty eCW policy search triggers insurance discovery and does not confirm self-pay. A BCBSTX AAA 62 next-month office rejection may show a $0 check-in hold until the visit month; it confirms no benefits or provider tier. A saved single-CPT office price may refresh its matched clinic rate and use the full-individual-deductible invariant for a refundable advance when the approved collection policy and other guards pass; this does not assert a payer-returned 0% coinsurance. Other missing
    collection inputs return guidance with a null
    amount, status action_required and basis missing_collection_inputs; the reason
    names the next staff action. For NMCT, amount_cents=0 for an unsupported charge; potential_office_collection can show a conditional sourced Stedi office copay with caps and exact identity, QMB or unpriced-service blockers. A supported diagnostic per-visit copay without an
    approved positive-advance policy returns diagnostic_copay_reference_cents
    for UI display while amount_cents stays null. An administrator-approved
    policy can set a $0 claim-first advance without waiving later liability. For an eligible NMCT Aetna office visit, a selected in-network STC 98 employee-only specialist benefit at POS 11 can support a provisional office copay when the Stedi subscriber is the patient. Older responses require matching identity and a verified saved 271 to recover that scope. The collection rule retains the payer response date and caps the advance by applicable limits and fees before subtracting verified payments.
    Saved reads use current policy. Active, patient-bound Original Medicare EMG
    with unmodified NCS alternatives and no selected CPT leaves final coding,
    allowance and liability unresolved.
    TRS-ActiveCare HD CPT 99203 can use the scoped fee for a refundable deposit
    when the active member response omits remaining balances and copay.
    The approved Excellus Blue PPO Signature Deductible 3 office rule uses an
    independently matched eCW policy, current Stedi individual benefits, and
    the scoped fee for a refundable deposit despite a card OCR member-ID conflict.
    collection_rule.mode is bluecard_individual_office_refundable_deposit; card review and claim reconciliation remain required.
    For one NMCT Texas Blue PPO POS 11 office E/M and/or selected 95908/95886
    diagnostic pair with matched clinic pricing, family remaining deductible/OOP,
    and 20% coinsurance on each CPT but no individual balances, saved reads may
    return an automatic deductible-first refundable quote with collection_rule.mode
    blue_ppo_family_deductible_quote. Payments are subtracted; no staff lookup is
    needed, and the processed claim controls final share. For a booked SF HDHP HERITAGE specialist office E/M, the explicit payer family deductible default and same-plan individual OOP cap enable the same calculation when no specialist exception applies and the approved clinic advance policy permits it.
    An unlinked payer-reported zero individual out-of-pocket balance sets
    collection_guidance.unconfirmed_zero_oop and withholds a positive advance.
    A linked, applicable zero balance can return basis out_of_pocket_limit
    and a $0 covered office-visit collection.
    A separate year-to-date paid amount remains visible as payer evidence but
    cannot block a sourced zero remaining individual balance merely because
    its medical-plan association is unresolved. Saved reads recheck the
    protected 271 checksum before clearing a legacy year-to-date blocker.
    A patient-bound office E/M response reporting Original Medicare Part B as secondary returns a $0 check-in advance under cms_msp_part_b_deferral,
    while preserving its copay and leaving final liability to the claims.
    A checksum-verified Original Medicare 271 is reparsed and repriced from current fee evidence on saved reads. A matched general Part B zero remaining deductible row is retained for a DBS service scope even when the 271 has no DBS-specific deductible row. For one October–December 2026 Houston POS 11 visit with eCW-scheduled 99214 and 95970, Medicare first and another active policy second, the CMS public one-unit fee references and returned 20% coinsurance produce a refundable $31.51 primary-share advance before verified payments. This is not final liability; a supplemental claim may pay the primary coinsurance and excess collection must be refunded. Other Medicare visits retain their own collection rules. Pending eligibility has no numeric collection amount.
    A patient-bound 2026 UHC group 16615 saved plan can project the published
    G.E.H.A High PSHB Medicare Advantage zero office benefit on read, without
    a new eligibility call or a change to the historical saved snapshot. For
    one covered in-network office E/M line with matching zero payer terms and
    no conflicting evidence, collection_guidance uses basis
    published_geha_pshb_zero_office and amount_cents 0; the missing 271
    deductible/out-of-pocket rows remain missing member-specific evidence.
    Aetna Advantage and commercial allowed fees for unmodified selected CPTs
    come from the clinic-wide aetna_fee_schedule database table when the payer
    and one medical product identify the category. The rate is an allowed fee,
    not a patient share or permission to collect. temporary_rate_reference
    remains a separate planning source for other supported payers. A patient-bound active Aetna Commercial video CPT 99213 visit can report the appointment-date clinic fee as a reference and defer check-in collection to $0 when one linked in-network medical individual out-of-pocket remainder is zero, even if the payer echoes another date. This does not establish current benefits or the final telehealth allowance.
    The NMCT Cigna PPO single-CPT 99203 refundable office quote may equal the matched clinic fee less prior payments when same-plan deductible and out-of-pocket balances exceed the fee and the 20% office benefit has no copay; it is not a Cigna allowance or final liability.
    For a Cigna office E/M visit, temporary_rate_reference.alternatives lists matching BCBSTX fee rows
    for available, unselected levels in the same E/M family. These are separate
    planning scenarios and are excluded from the selected visit total.
    When Cigna explicitly reports family-only medical accumulators with an
    unambiguous general coinsurance term, cigna_office_fee_scenarios applies
    deductible then coinsurance to each fee reference and caps the conditional
    share at the remaining family out-of-pocket balance. It does not alter
    collection_guidance or authorize charging without Cigna's estimate.
    For an active patient-bound UHC D-SNP office visit with a $0 copay, $0
    remaining individual deductible and a payer-reported coinsurance rate,
    fee_proxy_estimate may show one new-patient E/M planning scenario. A
    selected CPT 99202-99205 uses its scoped BCBSTX fee or the dated published
    BCBSTX fee; without a selected CPT, 99203 is labeled an unselected pricing
    scenario. The proxy applies coinsurance and the reported individual OOP
    remaining balance. It is a pre-Medicaid planning share, not the UHC
    allowance or an instruction to collect; the table holds check-in at $0
    while member-specific dual cost-sharing protection is unresolved.
    A booked NMCT insured visit with completed active patient-bound in-network eligibility and no selected or priced CPT can return a zero advance (claim_after_service / clinic_zero_arrival_default). The saved read preserves provisional CPT candidates; final claim liability remains unresolved. Supported numeric advances and adverse evidence retain their existing decisions. A matched in-network UHC Choice Plus hand-EMG scenario may propose editable
    CPT 95908 and 95886 and expose a provisional BCBSTX fee proxy. It applies
    the returned individual deductible before coinsurance, then the reported
    remaining out-of-pocket cap; the UHC allowance remains unknown. Referral
    and authorization decisions are shown per CPT with current official sources. A diagnostic-only Choice Plus estimate with a waived deductible and explicitly zero diagnostic copay and coinsurance can calculate a zero patient share when the per-visit zero additional-coverage limitations are corroborated and all remaining calculation gates pass. A separate positive office-encounter copay can establish a refundable visit advance under the clinic policy. Zero or absent copays retain the ordinary fee and benefit calculation.
    A legacy two-code Aetna diagnostic planning reference that multiplies a
    per-test copay is not shown as an NMCT visit collection amount. A current
    visit-scoped reference must explicitly identify one copay for the visit;
    saved scenarios are recalculated on read.
    botox_preview shows a sole priced BCBSTX injection candidate as a conditional
    planning amount; it never selects a billable CPT or authorizes collection.
    An uncoded PPO Medical Botox injection preview with patient-bound in-network 0%
    injection coinsurance, no copay and $0 remaining on the same medical family's
    deductible and out-of-pocket limit can defer check-in at $0; final claim share remains unresolved.
    For Cigna, separate exact-CPT
    Stedi inquiries may supply authorization and financial terms. When every
    selected line has compatible terms, fee_proxy_estimate shows a provisional
    BCBS-priced share; an absent copay is treated as $0 in that calculation.
    For a single in-network Cigna OAP office E/M CPT, an explicit family-only
    payer statement permits exact-CPT family accumulator terms in that proxy.
    Diagnosis-qualified exact-CPT terms are excluded from unrelated visits;
    unqualified plan-wide family accumulators and matching general coinsurance
    can instead show an explicitly assumed office-deductible planning scenario.
    reported_options.diagnosis_scoped marks payer rows with diagnosis limits.
    Without the governed clinic Cigna quote, the amount to collect is $0 at arrival when no fixed copay is reported;
    final liability remains open until a Cigna estimate or processed claim. The clinic Cigna quote reads active manual Cigna rates before matching BCBS Texas fees for other clinician-selected CPTs, applies the individual deductible before coinsurance and the out-of-pocket cap, and subtracts verified payments. One matched unassigned general STC 30 deductible/out-of-pocket pair can support a disclosed provisional balance; a confirmed dizziness 99203 plus 95992 plan does not use preventive-only office deductible waivers. The clinic-directed refundable amount is not a Cigna Cost of Care Estimator result; missing codes or benefits withhold a full collection quote.
    Saved reads can re-read the protected exact-CPT 271 for this family-only
    term when the stored patient, date, network and CPT scope still match.
    For an in-network Cigna Open Access Plus office visit with selected EMG/NCS
    codes, a separate matched STC 73 inquiry can support one diagnostic
    specialist copay plus diagnostic 0% coinsurance on matching BCBS reference
    fees. Without those terms, the general 0% office-copay scenario remains.
    The UI displays the formula and marks collection pending until Cigna's
    Explanation of Estimate is available; fee_proxy_estimate is not a Cigna allowance.
    The UHC group-plan proxy keeps its separate
    administrator-approved opt-in and member billing-protection clearance.
    For a verified 2026 TRS-Care LPPO group 15725 visit, selecting a separate
    established follow-up CPT 99213 may add the published $10 specialist copay
    to the diagnostic fee proxy when the member deductible is exhausted.
    benefits.reported_options[].places_of_service retains the payer's place-of-service
    codes for scoped benefit display; a reported office copay is not a collection decision.
    reference_benefits and reference_subscriber, when present, come from one
    administrator-attached same-visit Stedi check. The subscriber is displayed
    with a masked member ID in the UI and its benefit rows take display
    precedence over mismatched eCW values. This does not change collection_guidance.
    At NMCT, a payer reference alone does not establish the clinic contract tier;
    the payer-returned date and appointment-date coverage qualification remain visible.
    availity_visit_reference, when present, is a dated administrator-uploaded
    Availity Essentials eligibility PDF matched to patient, birth date,
    requesting provider NPI and visit date. It supplies a separate specialist
    office planning table. It does not replace eCW/Stedi eligibility, establish
    QMB status, or change collection_guidance.
    ecw_eligibility_reference, when present, is an administrator-uploaded eCW
    eligibility printout for the same saved visit. Its patient header and
    report date are checked, and the administrator confirms member, birth date,
    payer and provider. The office individual and family out-of-pocket figures
    can fill missing display rows as dated EHR reference evidence. They never
    change the Stedi calculation or collection_guidance.
    benefits.oop_annual_cents is a unique plan-wide individual maximum when
    the payer returned one; it is distinct from oop_remaining_cents.
    Conflicting individual annual or remaining OOP rows leave that amount null
    and retain their payer paths in the corresponding *_conflict_ids field.
    combined_emg_plan, when present, is a noncollectible planning calculation
    for a separately planned established-patient office visit plus priced
    EMG/NCS lines. It adds one sourced office copay to diagnostic coinsurance
    while disclosing missing remaining deductible and out-of-pocket balances.
    coordination, when present, is a safe summary of a separate Stedi COB
    check, including fixed field names missing at preflight and any eCW birth
    date source used when the 271 omitted it. Payer names and roles remain
    unassigned to discovered policies until
    exact evidence supports the mapping. Saved GET never submits COB.
    payment_explanation is recalculated from the saved result and remains one
    plain sentence with the network/pricing basis and any unresolved CPTs. It
    also returns structured plan, network decision, contract source, selected
    services, allowed-rate provenance, arithmetic and collection-policy fields.
    Dated Aetna Choice POS II office CPT 99213 may show a refundable MPPO fee-reference deposit, never a calculated patient share.
    encounter_summary retains per-CPT rounding and withholds a saved positive
    advance if a CPT's stated coinsurance rate and base contradict its amount.
    Saved NMCT Cash established televisits use the active single E/M consultation cash price less recorded payments. A results-review appointment with completed same-clinic office history can preview CPT 99213 without an insured POS. Saved insured amounts are withheld if the linked clinic contract, scoped
    plan/provider configuration, or active selected CPT rate changed; staff
    must rerun against current configuration. The exact 2026 Texas UHC Dual Complete QMB office rule can still project $0 for a qualifying CPT 99203 or 99213 without an allowance.
    published_requirements_version identifies the current published payer rules
    and stored CPT requirement rows. Saved reads re-evaluate referral and
    authorization when these, Clinical Library sources, or network evidence change.
    selected_ids includes source-backed provisional CPTs as well as reviewed
    CPTs; service_selection_status distinguishes preview from approval. The
    selected IDs and priced code list refer to the same service scenario.
    emg_option.calculation_version identifies the full patient-cost method.
    Older or newly invalid scenarios retain the testing request but return null
    numeric totals until staff recalculates with current visit evidence.
    """
    session = await _api._session(request)
    case = await _api.run_in_threadpool(_api.store.get_case, case_id, session['patient_id'], session['share_manifest_id'], **_api._scope(session))
    if not case or case.get('source_mode') != 'commercial_previsit' or not case.get('previsit_context'):
        raise _api.HTTPException(404, 'Saved visit estimate not found.')
    recovery = case.get('previsit_discovery') or {}
    if (recovery.get('request_state') == 'complete' and recovery.get('outcome') in {'review_needed', 'no_match'}
            and recovery.get('raw_object_key') and recovery.get('candidate_version') != 5):
        await _api._reconcile_saved_discovery(case, session)
    return await saved_projection(case, session['practice_id'])

@_api.router.get('/cases/{case_id}/payer-response')
async def saved_payer_response(case_id: str, request: _api.Request):
    """Return protected payer evidence, including linked service replies when present."""
    session = await _api._session(request)
    case = await _api.run_in_threadpool(_api.store.get_case, case_id, session['patient_id'], session['share_manifest_id'], **_api._scope(session))
    if (not case or case.get('source_mode') != 'commercial_previsit'
            or case.get('previsit', {}).get('request_state') not in {'complete', 'partial', 'indeterminate', 'rejected'}
            or (case.get('previsit', {}).get('request_state') == 'indeterminate'
                and not case.get('previsit', {}).get('requested_service_types'))
            or not case.get('previsit_raw_object_key')):
        raise _api.HTTPException(404, 'No completed payer response is available for this visit.')
    try:
        payload = _api.json.loads(await _api.run_in_threadpool(_api.object_store.get_object_bytes, case['previsit_raw_object_key']))
    except Exception as exc:
        raise _api.HTTPException(502, 'The saved payer response could not be loaded.') from exc
    return _api._response({'source': 'Stedi', 'response': payload})

@_api.router.get('/cases/{case_id}/historical-replay-bundle')
async def historical_replay_bundle(case_id: str, request: _api.Request) -> dict:
    """Export a read-only protected replay bundle for a scoped administrator.

    This route makes no payer request and never updates the saved estimate. The
    response contains PHI and raw payer evidence, including linked service
    inquiries when present; keep it in protected local
    storage and do not place it in repository notes or test fixtures. Current
    Library records are returned with dates for the replay's historical cutoff;
    missing historical versions cannot be reconstructed by this export. The
    replay reports when a saved clinic agreement cannot be reconstructed, so
    its unknown network tier is not mistaken for the saved network decision.
    """
    session = await _api._session(request)
    if (session.get('staff') or {}).get('role') != 'admin':
        raise _api.HTTPException(403, 'An administrator is required to export protected replay evidence.')
    case = await _api.run_in_threadpool(_api.store.get_case, case_id, session['patient_id'],
        session['share_manifest_id'], **_api._scope(session))
    if (not case or case.get('source_mode') != 'commercial_previsit'
            or not case.get('previsit_raw_object_key') or not case.get('previsit_context')):
        raise _api.HTTPException(404, 'No linked saved previsit response is available.')
    try:
        raw = await _api.run_in_threadpool(_api.object_store.get_object_bytes,
                                           case['previsit_raw_object_key'])
        _api.json.loads(raw)
    except Exception as exc:
        raise _api.HTTPException(502, 'The protected saved payer response could not be loaded.') from exc
    digest = _api.hashlib.sha256(raw).hexdigest()
    if case.get('previsit_raw_sha256') and case['previsit_raw_sha256'] != digest:
        raise _api.HTTPException(409, 'The saved payer response bytes differ from the recorded digest.')
    context = case['previsit_context']
    payer_id = str(context.get('payer_id') or '')
    connections = await _api.run_in_threadpool(_api.commercial_store.list_connections,
                                                session['practice_id'])
    matches = [row for row in connections if row.get('stedi_payer_id') == payer_id]
    payer = matches[0] if len(matches) == 1 else {}
    payer_name = str(payer.get('display_name') or (context.get('result') or {}).get('payer') or '')
    metadata = await _api.run_in_threadpool(_api.staff_store.list_library, session['practice_id'])
    documents = []
    for row in metadata:
        same_payer = (_api.insurance_identity.normalized(row.get('payer')) ==
                      _api.insurance_identity.normalized(payer_name))
        same_uhc = (_api.commercial.is_united_healthcare_payer({'payer': row.get('payer')})
                    and _api.commercial.is_united_healthcare_payer({'payer': payer_name}))
        if row.get('kind') == 'contract' and (same_payer or same_uhc):
            document = await _api.run_in_threadpool(_api.staff_store.get_library,
                                                     row['id'], session['practice_id'])
            if document:
                documents.append(document)
    saved_result = context.get('result') or {}
    selected = set((case.get('visit_review') or {}).get('selected_ids') or
                   saved_result.get('selected_ids') or [])
    selected_lines = [row for row in saved_result.get('codes') or [] if row.get('id') in selected]
    documented = bool(selected) and len(selected_lines) == len(selected) and all(
        row.get('code') and type(row.get('units')) is int for row in selected_lines)
    return {'case_reference': case_id, 'intake_id': case.get('intake_id') or session.get('intake_id'),
            'case': case, 'raw_reference': case['previsit_raw_object_key'],
            'raw_response_b64': base64.b64encode(raw).decode(), 'retrieved_raw_sha256': digest,
            'source_digest_recorded': bool(case.get('previsit_raw_sha256')),
            'documents': documents,
            'payer_route': payer or {'display_name': payer_name, 'stedi_payer_id': payer_id, 'rules': {}},
            'payer_route_unique': len(matches) == 1,
            'practice_id': session['practice_id'],
            'service_date': (context.get('inputs') or {}).get('service_date'),
            'selection': {'origin': 'documented', 'lines': selected_lines} if documented else None,
            'selection_status': 'documented' if documented else 'requires_historical_cpt_evidence'}

@_api.router.post('/cases/{case_id}/payer-route')
async def select_payer_route(case_id: str, value: _api.PayerRouteInput, request: _api.Request,
                            background_tasks: _api.BackgroundTasks) -> dict:
    """Select a saved directory suggestion and run eligibility with known identity.

    Selection is not coverage verification. Stale, arbitrary and already-pending
    selections are rejected before any payer transaction. No eCW data is changed.
    """
    session = await _api._session(request)
    case = await _api.run_in_threadpool(_api.store.get_case, case_id, session['patient_id'], session['share_manifest_id'], **_api._scope(session))
    if not case or case.get('source_mode') != 'commercial_previsit' or not case.get('previsit_context'):
        raise _api.HTTPException(404, 'Saved visit estimate not found.')
    context = case['previsit_context']
    if case.get('revision', 0) != value.revision or context['context_token'] != value.context_token:
        raise _api.HTTPException(409, 'This estimate changed. Reopen it before selecting a payer route.')
    recovery = case.get('previsit_discovery') or {}
    if _api.stedi_discovery.public_status(recovery)['state'] not in {'complete', 'rejected'} or recovery.get('outcome') == 'recovered':
        raise _api.HTTPException(409, 'Wait for the existing recovery request before selecting a payer route.')
    payer = next((row for row in recovery.get('payer_routes', []) if row['stediId'] == value.route_id), None)
    if not payer:
        raise _api.HTTPException(422, 'Select one of the payer routes returned for this policy.')
    inputs, source = context['inputs'], context['source']
    rendering, billing = source.get('rendering_provider') or {}, source.get('billing_provider') or {}
    provider = {'rendering_npi': str(rendering.get('npi') or (inputs.get('rendering_provider') or {}).get('npi') or ''),
        'rendering_first': str(rendering.get('first_name') or ''), 'rendering_last': str(rendering.get('last_name') or ''),
        'billing_npi': str(billing.get('npi') or ''),
        'organization_name': str(billing.get('name') or session.get('staff', {}).get('practice_name') or '')}
    recovery.update(request_state='pending', outcome='review_needed', stage='eligibility',
        selected_route_id=value.route_id, selection_error=None, started_at=_api._now())
    case = await _api.run_in_threadpool(_api._save, case, session, 'stedi-payer-route-selected')
    _api._recovery_event(case, session, 'payer_routing', 'selected', reason=payer.get('match_basis', 'name_or_alias'))
    background_tasks.add_task(_api._recheck_discovery_candidate, case, session, provider, selected_route=payer)
    return _api._previsit_result(case, session['practice_id'])

@_api.router.post('/cases/{case_id}/coverage-candidate')
async def select_coverage_candidate(case_id: str, value: _api.CoverageCandidateInput, request: _api.Request,
                                    background_tasks: _api.BackgroundTasks) -> dict:
    """Select a returned policy for a follow-up payer check.

    The saved recovery result distinguishes payer error, returned identity mismatch,
    missing service-date medical coverage and an indeterminate submitted check.
    A mismatched response stays protected as evidence without assigning its
    member balances to this patient.
    """
    session = await _api._session(request)
    case = await _api.run_in_threadpool(_api.store.get_case, case_id, session['patient_id'], session['share_manifest_id'], **_api._scope(session))
    if not case or case.get('source_mode') != 'commercial_previsit' or not case.get('previsit_context'):
        raise _api.HTTPException(404, 'Saved visit estimate not found.')
    if case.get('revision', 0) != value.revision or case['previsit_context'].get('context_token') != value.context_token:
        raise _api.HTTPException(409, 'This estimate changed in another session. Reopen it before selecting coverage.')
    discovery = case.get('previsit_discovery') or {}
    if discovery.get('request_state') != 'complete' or discovery.get('outcome') != 'review_needed':
        raise _api.HTTPException(409, 'There is no coverage candidate ready to select.')
    if not any(row.get('id') == value.candidate_id for row in discovery.get('candidates', [])):
        raise _api.HTTPException(422, 'Select a coverage option returned for this patient.')
    source, inputs = case['previsit_context']['source'], case['previsit_context']['inputs']
    # Staff may reconcile a different/new policy. Its patient identity and active
    # service-date coverage are still revalidated against the payer response.
    rendering, billing = source.get('rendering_provider') or {}, source.get('billing_provider') or {}
    provider = {'rendering_npi': str(rendering.get('npi') or (inputs.get('rendering_provider') or {}).get('npi') or ''),
                'rendering_first': str(rendering.get('first_name') or ''), 'rendering_last': str(rendering.get('last_name') or ''),
                'billing_npi': str(billing.get('npi') or ''),
                'organization_name': str(billing.get('name') or session.get('staff', {}).get('practice_name') or '')}
    discovery.update(request_state='pending', stage='eligibility', selected_candidate_id=value.candidate_id,
                     selected_candidate_source_ids=[value.candidate_id],
                     selection_error=None, checked_at=_api._now())
    case = await _api.run_in_threadpool(_api._save, case, session, 'stedi-discovery-candidate-selected')
    background_tasks.add_task(_api._recheck_discovery_candidate, case, session, provider)
    return _api._previsit_result(case, session['practice_id'])

async def _begin_coverage_discovery(result: dict, session: dict, inputs: dict, source: dict, provider: dict,
                                    background_tasks: _api.BackgroundTasks | None, detail: str, *, refresh_benefits: bool = False,
                                    payer_routes: list[dict] | None = None) -> dict:
    """Save a no-policy appointment as a recoverable Stedi discovery case."""
    coverage = _api._coverage_snapshot(inputs, source)
    binding = _api.hashlib.sha256(_api.json.dumps({'patient': inputs.get('patient'), 'appointment': source.get('appointment_id'),
        'provider': provider, 'service_date': inputs.get('service_date')}, sort_keys=True).encode()).hexdigest()
    card_conflict = bool((result.get('card_check') or {}).get('alternative_supported') and
                         (result.get('card_check') or {}).get('status') == 'conflict')
    slot = 'commercial-previsit-recovery:' + _api.hashlib.sha256(
        f"{source.get('appointment_id')}:{binding}:{(result.get('card_check') or {}).get('alternative_fingerprint') if card_conflict else ''}".encode()).hexdigest()
    try:
        case = await _api.run_in_threadpool(_api.store.create_case, session['patient_id'], '', binding,
            {'source_mode': 'commercial_previsit', 'previsit': {'request_state': 'not_requested'}},
            expected_intake_updated_at=session['intake']['updated_at'], workflow_slot=slot, **_api._scope(session))
    except _api.store.StaffCaseConflict as exc:
        raise _api.HTTPException(409, str(exc)) from exc
    result['check_id'] = case['id']
    if (case.get('previsit_context') or {}).get('context_token') == _api._visit_context_token(inputs, source):
        result['suggestions'] = case['previsit_context']['result'].get('suggestions')
    elif inputs.get('reason'):
        result['suggestions'] = await _api.run_in_threadpool(_api.cpt_suggester.suggest_preliminary_cpt_codes,
            str(inputs['reason'])[:8000] + f"\nPatient visit status from eCW: {inputs.get('visit_type') or 'unknown'}.",
            source.get('recent_completed_appointments'), policy=await _api.run_in_threadpool(cpt_policy.load_for_request, session['practice_id']))
    saved = case.get('previsit') or {}
    if case.get('previsit_discovery', {}).get('request_state') in {'pending', 'indeterminate'}:
        return await _api._start_previsit_recovery(case, session, provider, background_tasks)
    if not refresh_benefits and saved.get('request_state') == 'complete' and case.get('previsit_context'):
        try:
            fresh = _api.datetime.fromisoformat(saved['checked_at']) + _api.timedelta(hours=24) > _api.datetime.now(_api.timezone.utc)
        except (KeyError, TypeError, ValueError):
            fresh = False
        # Reopening completed recovery never submits a payer request. Reprice
        # current evidence; stale/unreadable evidence cannot authorize insurance.
        old_context = case['previsit_context']
        raw_key = case.get('previsit_raw_object_key')
        payload = None
        if fresh and raw_key:
            try:
                payload = _api.json.loads(await _api.run_in_threadpool(_api.object_store.get_object_bytes, raw_key))
            except Exception:
                payload = None
        result = _api.deepcopy(old_context['result'])
        same_context = old_context.get('context_token') == _api._visit_context_token(inputs, source)
        if payload:
            result['benefits'] = _api._case_benefits(payload, inputs, source, case)
        else:
            result['benefits'] = (saved_benefits_for_review(old_context['result'].get('benefits'))
                                  if same_context else None) or _api._previsit_benefits({}, coverage, inputs['service_date'])
        if not payload:
            result.setdefault('issues', []).append(SAVED_RESPONSE_UNAVAILABLE if same_context else
                'The saved payer response belongs to earlier visit or policy details. Rerun the payer check for this visit.')
        pricing_source = case.get('previsit_discovery', {}).get('pricing_source')
        await _api.run_in_threadpool(_api._finish_previsit, result, case, inputs, source, payload, session,
                                old_context.get('payer_id') or '', pricing_source=pricing_source)
        case.update(await _api.run_in_threadpool(_api._save, case, session, 'previsit-library-recalculated'))
        _api._recovery_event(case, session, 'discovery_cache', 'reused', reason='saved_result')
        if payload and (result['benefits'].get('has_secondary') or
                        (case.get('previsit_discovery') or {}).get('reason_code') == 'multiple_active_policies'):
            await _api._check_previsit_cob(case, session, provider)
        return _api._previsit_result(case, session['practice_id'])
    discovery_ready = bool(_api.stedi_discovery.request_body(inputs, provider))
    routing_failure = bool(source.get('payer') and coverage.get('member_id'))
    if routing_failure and not discovery_ready:
        missing = _api.stedi_discovery.missing_request_fields(inputs, provider)
        detail = ('The eCW payer name and ID did not identify one Stedi route. Insurance discovery could not start '
                  'because the request lacks ' + ', '.join(missing) + '.')
    if not card_conflict:
        result.update(eligibility_error='payer_routing_unresolved' if routing_failure else 'coverage_identity_missing', eligibility_failure={
            'kind': 'payer_routing_unresolved' if routing_failure else 'coverage_identity_missing',
            'title': 'Insurance payer needs recovery' if routing_failure else 'eCW coverage needs recovery', 'detail': detail,
            'action': ('ClinicForce is reading accessible insurance cards and searching Stedi. A unique active patient match continues automatically to service-specific eligibility.'
                       if routing_failure and discovery_ready else
                       'Correct the listed patient or provider fields in eCW or clinic provider setup, then rerun insurance discovery.' if routing_failure else
                       'ClinicForce is reading accessible insurance cards and searching Stedi. A unique active patient match continues automatically to service-specific eligibility.'),
            'codes': [], 'attempted_at': _api._now()})
    result['benefits'] = _api._previsit_benefits({}, coverage, inputs['service_date'])
    await _api.run_in_threadpool(_api._finish_previsit, result, case, inputs, source, None, session, '')
    recovery = case.get('previsit_discovery') or {}
    try:
        reusable = (not refresh_benefits and recovery.get('request_state') == 'complete'
                    and recovery.get('identity_binding') == _api._recovery_binding(inputs, source)
                    and _api.datetime.fromisoformat(recovery['checked_at']) + _api.timedelta(hours=24) > _api.datetime.now(_api.timezone.utc))
    except (KeyError, TypeError, ValueError):
        reusable = False
    if reusable:
        _api._recovery_event(case, session, 'discovery_cache', 'reused', reason='completed_search')
        case = await _api.run_in_threadpool(_api._save, case, session, 'previsit-discovery-reused')
        return await _api._start_previsit_recovery(case, session, provider, background_tasks)
    case['previsit'] = {'request_state': 'rejected'}
    case['previsit_discovery'] = {'recovery_requested': discovery_ready,
                                  'request_state': 'not_requested' if discovery_ready else 'complete',
                                  'identity_binding': _api._recovery_binding(inputs, source),
                                  'stage': 'not_started' if discovery_ready else 'not_available',
                                  'reason_code': 'payer_route_unresolved' if discovery_ready else 'discovery_input_missing'}
    if card_conflict:
        case['previsit_discovery'].update(card_conflict=True,
            card_fingerprint=result['card_check']['alternative_fingerprint'],
            reason_code='card_alternative_check')
    if payer_routes:
        case['previsit_discovery'].update(payer_routes=payer_routes, route_source='ecw')
    if not discovery_ready:
        case['previsit_discovery'].update(outcome='not_available', exhausted=True, checked_at=_api._now(), selection_error=detail)
    case = await _api.run_in_threadpool(_api._save, case, session, 'previsit-coverage-recovery-requested')
    return await _api._start_previsit_recovery(case, session, provider, background_tasks)
