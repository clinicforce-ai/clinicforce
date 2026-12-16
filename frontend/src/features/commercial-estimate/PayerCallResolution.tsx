import type { PrevisitEstimate } from '../../services/api/commercial-estimator'

export default function PayerCallResolution({ result }: { result: PrevisitEstimate }) {
  const resolution = result.payer_call_resolution
  if (!resolution) return null
  const contact = resolution.contact
  return (
    <details className="summary-assumptions" aria-label="Payer call plan">
      <summary>Last resort: call {resolution.payer} about this visit</summary>
      <p>
        ClinicForce cannot set an insured collection amount yet. Missing:{' '}
        {resolution.missing.join(', ')}.
      </p>
      <p>
        Provider Services:{' '}
        {contact.phone ? (
          <a href={`tel:${contact.phone}`}>{contact.phone}</a>
        ) : (
          'number unavailable'
        )}
        .{' '}
        {contact.source_url ? (
          <a href={contact.source_url} target="_blank" rel="noopener noreferrer">
            {contact.source_label}
          </a>
        ) : (
          contact.source_label
        )}
        . Check the member card for a newer or product-specific number.
      </p>
      <ol>
        {resolution.questions.map((question) => (
          <li key={question}>{question}</li>
        ))}
      </ol>
      <p>Record the payer’s answer and reference, then rerun the estimate before collection.</p>
    </details>
  )
}
