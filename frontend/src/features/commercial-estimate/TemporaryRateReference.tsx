import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import { money } from './format'
import CignaPriceResolution from './CignaPriceResolution'
import PayerCallResolution from './PayerCallResolution'

export default function TemporaryRateReference({ result }: { result: PrevisitEstimate }) {
  const reference = result.temporary_rate_reference
  const hidden =
    (!reference?.lines.length && !reference?.alternatives?.length) ||
    (/\bhumana\b/i.test(result.payer || '') && /blue cross/i.test(reference.source || ''))
  return (
    <>
      {!hidden && reference && (
        <details className="summary-assumptions">
          <summary>Temporary CPT price reference</summary>
          <p>{reference.message}</p>
          <dl>
            {reference.lines.map((line) => (
              <div key={line.code}>
                <dt>CPT {line.code}</dt>
                <dd>{money(line.unit_reference_cents)} per unit</dd>
              </div>
            ))}
          </dl>
          {!!reference.alternatives?.length && (
            <>
              <p>Other office visit levels · select the documented CPT before pricing the visit:</p>
              <dl>
                {reference.alternatives.map((line) => (
                  <div key={line.code}>
                    <dt>CPT {line.code}</dt>
                    <dd>{money(line.unit_reference_cents)} per unit · BCBSTX fee reference</dd>
                  </div>
                ))}
              </dl>
            </>
          )}
        </details>
      )}
      <CignaPriceResolution result={result} />
      <PayerCallResolution result={result} />
    </>
  )
}
