import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import { money } from './format'

const missingText: Record<string, string> = {
  PLANNED_CPT_MISSING: 'No single planned CPT is available from the visit.',
  PLANNED_CPT_PROVISIONAL:
    'The planned CPT is provisional until the clinician confirms the service.',
  PROVIDER_NETWORK_UNVERIFIED:
    'This provider’s network tier for the member’s product is unverified.',
  POS10_RATE_MISSING:
    'No clinic Cigna contract row explicitly scoped to home video POS 10 matches this CPT.',
  POS10_RATE_CONFLICT: 'The clinic has conflicting POS 10 rates for this CPT.',
  CLINIC_RATE_CONFLICT: 'The clinic rate records conflict.',
  CLINIC_RATE_LOOKUP_FAILED: 'The clinic rate lookup failed and needs review.',
  CASH_PRICE_MISSING: 'No unambiguous clinic cash price matches this CPT.',
  CASH_PRICE_CONFLICT: 'The clinic cash schedule has conflicting prices for this CPT.',
  CASH_PRICE_LOOKUP_FAILED: 'The clinic cash schedule could not be read.',
  VISIT_COST_SHARE_MISSING:
    'Stedi has no applicable patient-share term for this provider’s video visit.',
}

export default function CignaPriceResolution({ result }: { result: PrevisitEstimate }) {
  const resolution = result.cigna_price_resolution
  if (!resolution) return null
  return (
    <section className="financial-breakdown" aria-label="Cigna price resolution">
      <h3>Why this Cigna visit has no insured collection amount</h3>
      <p>
        {resolution.planned_cpt
          ? `Planned CPT ${resolution.planned_cpt}. `
          : 'A single planned CPT is still needed. '}
        The clinic price sources and Stedi benefit terms answer different parts of the estimate.
      </p>
      <ul>
        <li>
          Cigna clinic rate for home video POS 10:{' '}
          <strong>
            {resolution.telehealth_rate_cents == null
              ? 'not matched'
              : money(resolution.telehealth_rate_cents)}
          </strong>
        </li>
        {resolution.payer_category_fee_cents != null && (
          <li>
            Clinic Cigna commercial fee schedule: {money(resolution.payer_category_fee_cents)}. This
            category fee does not state a POS 10 contract term in the source row.
          </li>
        )}
        {resolution.office_reference_cents != null && (
          <li>
            Clinic Cigna office POS 11 reference: {money(resolution.office_reference_cents)}. This
            does not establish the POS 10 allowance.
          </li>
        )}
        {resolution.cash_reference_cents != null && (
          <li>
            Clinic cash schedule reference: {money(resolution.cash_reference_cents)}. Video visit
            applicability is not stated in that schedule; this is not the insured amount to collect.
          </li>
        )}
      </ul>
      <p>{resolution.missing.map((item) => missingText[item] || item).join(' ')}</p>
      <details>
        <summary>Last resort: call Cigna for the missing visit terms</summary>
        <p>
          Cigna Provider Services:{' '}
          <a href={`tel:${resolution.contact.phone}`}>{resolution.contact.phone}</a>{' '}
          <a href={resolution.contact.source_url} target="_blank" rel="noopener noreferrer">
            (Cigna source)
          </a>
          . Use the provider number on this member’s card if it differs.
        </p>
        <ol>
          {resolution.contact.questions.map((question) => (
            <li key={question}>{question}</li>
          ))}
        </ol>
      </details>
    </section>
  )
}
