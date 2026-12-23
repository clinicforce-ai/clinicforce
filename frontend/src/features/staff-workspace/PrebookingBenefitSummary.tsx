import type { PrebookingEstimate, PrebookingTerms } from '../../services/api/prebooking-eligibility'
import { visitBenefitRows } from './prebookingBenefitRows'

function ExcludedServiceBenefit({ terms, code }: { terms: PrebookingTerms; code?: string }) {
  const sources = (terms.prospective_public_plan_rule?.sources ?? [])
    .flatMap<{ url?: string; page?: number; sha256?: string }>((source) =>
      source.variant_sources?.length ? source.variant_sources : [source],
    )
    .filter((source) => source.url?.startsWith('https://'))
  return (
    <div>
      <p role="note">
        {code ? `CPT ${code}: ` : ''}The official plan excludes this routine out-of-network service.
        No applicable copay, coinsurance or deductible is calculated for the excluded service.
      </p>
      {sources.length > 0 && (
        <ul>
          {sources.map((source) => (
            <li key={`${source.url}:${source.page}`}>
              <a href={source.url} target="_blank" rel="noreferrer">
                Official plan document{source.page ? ` · Page ${source.page}` : ''}
              </a>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

export default function PrebookingBenefitSummary({ result }: { result: PrebookingEstimate }) {
  const rows = visitBenefitRows(result)
  const excluded = result.lines.filter((line) => line.benefits.service_noncovered_public)
  const summaryExcluded = !result.lines.length && result.benefits?.service_noncovered_public
  if (!rows.length && !excluded.length && !summaryExcluded) return null
  return (
    <section className="prebooking-benefit-section" aria-labelledby="prebooking-benefit-title">
      <h3 id="prebooking-benefit-title">Payer benefit terms for this visit</h3>
      {rows.length > 0 && !summaryExcluded && (
        <dl className="prebooking-benefits">
          {rows.map(({ label, value }) => (
            <div key={label}>
              <dt>{label}</dt>
              <dd>{value}</dd>
            </div>
          ))}
        </dl>
      )}
      {excluded.map((line) => (
        <ExcludedServiceBenefit key={line.code} terms={line.benefits} code={line.code} />
      ))}
      {summaryExcluded && result.benefits && <ExcludedServiceBenefit terms={result.benefits} />}
    </section>
  )
}
