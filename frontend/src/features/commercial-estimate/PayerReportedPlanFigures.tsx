import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import { money } from './format'
import { ambiguousCombinedZeroOop } from './commercialOopRows'
import { aetnaAssumedArrivalAmount } from './aetnaAssumedArrivalAmount'
import { dbsCodingIssue, validVisitLines } from './dbsCodingDisplay'

export default function PayerReportedPlanFigures({ result }: { result: PrevisitEstimate }) {
  const benefits = result.benefits!
  const reported = benefits.reported_options || []
  const oopRows = reported.filter((row) => row.kind === 'out_of_pocket')
  const telemedicineRow = (id?: string | null) =>
    !!id &&
    reported.some((row) => row.id === id && /telemedicine|telehealth/i.test(row.payer_note || ''))
  const combinedZeroNeedsReview = ambiguousCombinedZeroOop(result)
  const dbsIssue = dbsCodingIssue(result)
  const lines = validVisitLines(
    result,
    result.price_range?.mode === 'services' ? result.price_range.lines || [] : [],
  )
  const officeLines = lines.filter((line) => /^992(?:0[2-5]|1[2-5])$/.test(line.code))
  const officeCopays = officeLines.map((line) =>
    line.benefits?.active === true ? line.benefits.copay_cents : null,
  )
  const officeCopay =
    officeLines.length && officeCopays.every((value) => value != null && value === officeCopays[0])
      ? officeCopays[0]
      : null
  const officeCopayTelemedicine =
    officeLines.length > 0 && officeLines.every((line) => telemedicineRow(line.benefits?.copay_id))
  const coinsuranceGroups = new Map<string, string[]>()
  for (const line of lines) {
    const percent = line.benefits?.coinsurance_percent
    if (percent == null || !Number.isFinite(Number(percent))) continue
    const label = `${Number(percent).toLocaleString()}%${telemedicineRow(line.benefits?.coinsurance_id) ? ' · telemedicine source' : ''}`
    coinsuranceGroups.set(label, [...(coinsuranceGroups.get(label) || []), line.code])
  }
  const deductibleGroups = new Map<string, { scope: string; label: string; codes: string[] }>()
  for (const line of lines) {
    const terms = line.benefits
    if (!terms) continue
    const annual = terms.deductible_annual_cents ?? benefits.deductible_annual_cents
    const remaining = terms.deductible_remaining_cents ?? benefits.deductible_remaining_cents
    const label =
      terms.deductible_applies === false
        ? 'Does not apply'
        : `${remaining != null ? `${money(remaining)} remaining` : 'Remaining balance not returned'}${annual != null ? ` · ${money(annual)} annual` : ''}`
    const scope = terms.deductible_balance_scope === 'family_fallback' ? 'Family' : 'Individual'
    const key = `${scope}:${label}`
    deductibleGroups.set(key, {
      scope,
      label,
      codes: [...(deductibleGroups.get(key)?.codes || []), line.code],
    })
  }
  const providerTierEstablished =
    (benefits.network_status === 'in_network' &&
      [
        'clinic_library_contract',
        'clinic_group_agreement',
        'payer_participation_message',
        'clinic_attested_cigna_tpa',
        'clinic_attested_cigna_ppo',
        'clinic_attested_aetna_office',
      ].includes(benefits.network_source || '')) ||
    (benefits.network_status === 'out_of_network' &&
      [
        'payer_participation_message',
        'clinic_nonparticipation_rule',
        'clinic_contract_inventory',
      ].includes(benefits.network_source || ''))
  const conditionalOffice = !dbsIssue && result.collection_guidance?.potential_office_collection
  const aetnaAssumed = !dbsIssue && aetnaAssumedArrivalAmount(result) != null
  return (
    <section className="payer-reported-terms" aria-label="Payer-reported benefit terms">
      <h3>
        Payer-reported benefit terms
        {dbsIssue ? ' · plan reference only' : conditionalOffice ? ' · conditional' : ''}
      </h3>
      {dbsIssue && (
        <p>
          Procedure-specific benefits and pricing are still pending. The plan figures below are
          references and do not establish a charge for this visit.
        </p>
      )}
      {conditionalOffice && (
        <p>
          These are the payer’s returned figures, not an approved charge. Resolve the checks above
          before collecting; the current check-in amount is{' '}
          {money(result.collection_guidance?.amount_cents || 0)}.
        </p>
      )}
      {aetnaAssumed ? (
        <p>
          The clinic uses the returned specialist telemedicine terms and treats Aetna as in network
          for this check-in advance. The payer has not reported the provider tier.
        </p>
      ) : (
        !providerTierEstablished &&
        benefits.original_medicare !== true && (
          <p>
            Match this plan and rendering provider’s network tier before using these figures for
            collection.
          </p>
        )
      )}
      <dl className="arrival-money-picture" aria-label="Payer-reported benefit terms">
        {aetnaAssumed && (
          <div>
            <dt>Specialist telemedicine copay · clinic assumption</dt>
            <dd>{money(result.collection_guidance!.assumed_copay_cents!)}</dd>
          </div>
        )}
        {!dbsIssue &&
          !aetnaAssumed &&
          (officeLines.length ? officeCopay != null : benefits.copay_cents != null) && (
            <div>
              <dt>
                {officeCopayTelemedicine
                  ? 'Telemedicine specialist copay'
                  : officeLines.length
                    ? 'Office visit copay'
                    : 'Copay'}
              </dt>
              <dd>{money(officeLines.length ? officeCopay! : benefits.copay_cents!)}</dd>
            </div>
          )}
        {[...deductibleGroups].map(([key, group]) => (
          <div key={key}>
            <dt>
              {group.scope} deductible · {group.codes.map((code) => `CPT ${code}`).join(', ')}
            </dt>
            <dd>{group.label}</dd>
          </div>
        ))}
        {!deductibleGroups.size &&
          (benefits.deductible_annual_cents != null ||
            benefits.deductible_remaining_cents != null) && (
            <div>
              <dt>Individual deductible{dbsIssue ? ' · plan reference' : ''}</dt>
              <dd>
                {benefits.deductible_remaining_cents != null
                  ? `${money(benefits.deductible_remaining_cents)} remaining`
                  : 'Remaining balance not returned'}
                {benefits.deductible_annual_cents != null &&
                  ` · ${money(benefits.deductible_annual_cents)} annual`}
                {dbsIssue && ' · DBS applicability unresolved'}
              </dd>
            </div>
          )}
        {aetnaAssumed ? (
          <div>
            <dt>Specialist telemedicine coinsurance · clinic assumption</dt>
            <dd>{result.collection_guidance!.assumed_coinsurance_percent}%</dd>
          </div>
        ) : coinsuranceGroups.size > 0 ? (
          [...coinsuranceGroups].map(([percent, codes]) => (
            <div key={percent}>
              <dt>Coinsurance · {codes.map((code) => `CPT ${code}`).join(', ')}</dt>
              <dd>{percent}</dd>
            </div>
          ))
        ) : !dbsIssue &&
          benefits.coinsurance_percent != null &&
          Number.isFinite(Number(benefits.coinsurance_percent)) ? (
          <div>
            <dt>Coinsurance</dt>
            <dd>{Number(benefits.coinsurance_percent).toLocaleString()}%</dd>
          </div>
        ) : null}
        {combinedZeroNeedsReview && (
          <div>
            <dt>Individual out-of-pocket limit</dt>
            <dd>Confirm combined $0 rows with payer</dd>
          </div>
        )}
        {!combinedZeroNeedsReview && benefits.oop_remaining_cents != null && (
          <div>
            <dt>Individual out-of-pocket remaining{dbsIssue ? ' · plan reference' : ''}</dt>
            <dd>{money(benefits.oop_remaining_cents)}</dd>
          </div>
        )}
        {benefits.oop_remaining_cents == null && !!benefits.oop_remaining_conflict_ids?.length && (
          <div>
            <dt>Individual out-of-pocket remaining</dt>
            <dd>Payer rows conflict</dd>
          </div>
        )}
        {!combinedZeroNeedsReview && benefits.oop_annual_cents != null && (
          <div>
            <dt>Individual out-of-pocket maximum{dbsIssue ? ' · plan reference' : ''}</dt>
            <dd>{money(benefits.oop_annual_cents)}</dd>
          </div>
        )}
        {benefits.oop_annual_cents == null && !!benefits.oop_annual_conflict_ids?.length && (
          <div>
            <dt>Individual out-of-pocket maximum</dt>
            <dd>Payer rows conflict</dd>
          </div>
        )}
      </dl>
      {!!oopRows.length && (
        <details>
          <summary>Out-of-pocket source rows and plan association</summary>
          <p>
            Each payer row stays separate. A medical candidate is not a confirmed limit for today’s
            charges; an unassigned row is excluded from medical pricing when another coverage
            product appears in the response.
          </p>
          <ul>
            {oopRows.map((row, index) => (
              <li key={row.id || index}>
                {row.plan_association === 'medical_candidate'
                  ? 'Medical candidate'
                  : row.plan_association === 'supplementary'
                    ? 'Supplementary coverage'
                    : row.plan_association === 'medical'
                      ? 'Medical coverage'
                      : 'Unassigned'}{' '}
                · {row.amount_cents != null ? money(row.amount_cents) : 'amount unavailable'} ·{' '}
                {row.time_period || 'period not returned'} ·{' '}
                {row.insurance_type || 'insurance type not returned'} ·{' '}
                {row.network || 'network not returned'} · STC{' '}
                {row.service_type_code || 'not returned'}
                {row.plan_name && ` · ${row.plan_name}`}
                {row.payer_note && ` · ${row.payer_note}`}
                <small>
                  Response row: {row.id || 'not retained'}
                  {row.effective_dates &&
                    Object.entries(row.effective_dates).map(
                      ([field, value]) => ` · ${field}: ${value}`,
                    )}
                </small>
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  )
}
