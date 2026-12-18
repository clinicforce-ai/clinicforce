import { payerLookupHint } from './prebookingHints'

export default function PrebookingUnavailable({
  insurer,
  error,
  payerNotListed,
  optionsFailed,
}: {
  insurer: string
  error: string
  payerNotListed: boolean
  optionsFailed: boolean
}) {
  const medicareEnrollmentError = /medicare|cms/i.test(insurer) && /enroll|attest/i.test(error)
  return (
    <div className="prebooking-cost-card is-patient" role="status">
      <span>Amount to collect at visit</span>
      <strong>Undetermined</strong>
      <small>
        <strong>Why:</strong>{' '}
        {medicareEnrollmentError
          ? 'The selected clinic NPI does not have a live CMS HETS eligibility route in Stedi; this is not a finding that the member lacks Part A or Part B.'
          : payerNotListed
            ? 'No electronic eligibility route was found for this insurer.'
            : optionsFailed
              ? 'The Stedi payer directory did not respond.'
              : 'The payer check did not return a usable result.'}{' '}
        <strong>Do:</strong>{' '}
        {payerNotListed
          ? payerLookupHint(insurer)
          : medicareEnrollmentError
            ? 'Activate CMS HETS eligibility enrollment for the selected rendering NPI in Stedi, then rerun this Part B check.'
            : 'Review Stedi activity for this request before retrying. If it did not complete, use the verified payer contact or the current card’s provider-services number for the same member and planned service.'}{' '}
        <strong>Check:</strong>{' '}
        {medicareEnrollmentError
          ? 'CMS HETS enrollment status LIVE for the requesting NPI; then Part B eligibility, Part B deductible remaining, QMB or secondary coverage, and the dated Medicare allowed amount for the selected CPT.'
          : 'Active coverage on the proposed date; selected CPT or STC benefit, provider network tier, specialist copay or coinsurance, individual and family deductible and out-of-pocket remaining, and the applicable allowed amount.'}
      </small>
    </div>
  )
}
