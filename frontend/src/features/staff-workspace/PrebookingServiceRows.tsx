import type { PrebookingEstimate } from '../../services/api/prebooking-eligibility'
import { BenefitTerms } from './PrebookingAmount'
import { hasDistinctServiceBenefits } from './prebookingBenefitRows'
import {
  formatPrebookingMoney as money,
  isPrebookingRateReference,
  issueText,
} from './prebookingHints'

export default function PrebookingServiceRows({
  result,
  labels,
  summaryIssues,
}: {
  result: PrebookingEstimate
  labels: Map<string, string>
  summaryIssues: string[]
}) {
  return result.lines.length > 0 ? (
    <section aria-labelledby="prebooking-services-title">
      <h3 id="prebooking-services-title">Services included in this estimate</h3>
      <div className="prebooking-service-list">
        {result.lines.map((line) => {
          const lineIssues = [...new Set([...line.issues, ...line.conditions])].filter(
            (issue) => !summaryIssues.includes(issue),
          )
          return (
            <article className="prebooking-service-row" key={line.code}>
              <div className="prebooking-service-name">
                <strong>
                  {labels.get(line.code) ||
                    (line.role === 'visit' ? 'Office visit' : 'Possible procedure or test')}
                </strong>
                <span className="prebooking-code-reference">
                  CPT {line.code} × {line.units}
                </span>
              </div>
              <div>
                <span>
                  {isPrebookingRateReference(line.rate_basis) ? 'Reference fee' : 'Allowed cost'}
                </span>
                <strong>{money(line.allowed_cents)}</strong>
              </div>
              <div>
                <span>
                  {result.estimate_status === 'conditional'
                    ? 'Modeled patient share'
                    : 'Patient share'}
                </span>
                <strong>
                  {line.modeled_patient_min_cents != null && line.modeled_patient_max_cents != null
                    ? `${money(line.modeled_patient_min_cents)}–${money(line.modeled_patient_max_cents)}`
                    : money(line.patient_cents)}
                </strong>
              </div>
              <small className="prebooking-rate-source">
                {line.rate_source
                  ? `${isPrebookingRateReference(line.rate_basis) ? 'Estimation reference' : 'Rate source'}: ${line.rate_source}`
                  : 'No matched contract rate'}
              </small>
              {lineIssues.length > 0 && (
                <ul className="prebooking-line-issues">
                  {lineIssues.map((issue, index) => (
                    <li key={index}>{issueText(issue)}</li>
                  ))}
                </ul>
              )}
              {hasDistinctServiceBenefits(
                line.benefits,
                result.benefits,
                result.network_status,
              ) && (
                <details className="prebooking-line-benefits">
                  <summary>Service-specific benefits</summary>
                  <BenefitTerms
                    terms={line.benefits}
                    baseline={result.benefits}
                    network={result.network_status}
                  />
                </details>
              )}
            </article>
          )
        })}
      </div>
    </section>
  ) : null
}
