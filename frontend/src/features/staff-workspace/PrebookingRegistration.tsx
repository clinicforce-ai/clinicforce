import type { PrebookingEstimate } from '../../services/api/prebooking-eligibility'
import InsuranceCards from '../insurance-card/InsuranceCards'
import { identityAwaitingInquiry } from './prebookingHints'

export default function PrebookingRegistration({
  result,
  ecwIntakeId,
  ecwStatus,
  cardRefresh,
}: {
  result: PrebookingEstimate
  ecwIntakeId?: string | null
  ecwStatus?: 'loading' | 'found' | 'unavailable'
  cardRefresh?: number
}) {
  const address = result.patient_address
  const registration = result.patient_registration
  const locality = [address?.city, address?.state].filter(Boolean).join(', ')
  const localityAndPostal = [locality, address?.postal_code].filter(Boolean).join(' ')
  return (
    <div className="staff-panel prebooking-patient-details">
      <section className="prebooking-registration" aria-label="Patient registration details">
        <h2>Patient registration details</h2>
        {registration && result.patient_given_name && result.patient_family_name ? (
          <>
            <h3>
              {result.patient_family_name}, {result.patient_given_name}
            </h3>
            {address && (
              <address className="prebooking-patient-address">
                {address.line1 && <span>{address.line1}</span>}
                {address.line2 && <span>{address.line2}</span>}
                {localityAndPostal && <span>{localityAndPostal}</span>}
                {address.country && <span>{address.country}</span>}
              </address>
            )}
            <dl className="prebooking-registration-fields">
              <div>
                <dt>Date of birth</dt>
                <dd>{result.patient_birth_date}</dd>
              </div>
              <div>
                <dt>Gender</dt>
                <dd>{registration.gender || 'Not provided'}</dd>
              </div>
              <div>
                <dt>Relationship to subscriber</dt>
                <dd>{registration.relationship || 'Not provided'}</dd>
              </div>
              <div>
                <dt>Member ID</dt>
                <dd>{registration.member_id || 'Not provided'}</dd>
              </div>
              <div>
                <dt>Email</dt>
                <dd>{registration.email || 'Not provided by insurer'}</dd>
              </div>
            </dl>
            <p className="staff-small staff-muted">
              ClinicForce used these payer details for this decision.
            </p>
          </>
        ) : result.patient_given_name && result.patient_family_name ? (
          <>
            <h3>
              {result.patient_family_name}, {result.patient_given_name}
            </h3>
            <p>Patient name used for the check. Full payer registration details are unavailable.</p>
          </>
        ) : (
          <p>
            {result.collection.decision === 'self_pay'
              ? 'No insurer check was needed for this self-pay quote.'
              : identityAwaitingInquiry(result)
                ? 'ClinicForce could not find identity details in the available records. Eligibility has not been requested.'
                : 'The insurer did not return one patient matching this member ID and birth date. Registration details are unavailable.'}
          </p>
        )}
      </section>
      <section className="prebooking-card-result" aria-label="Insurance card preview">
        {ecwStatus === 'loading' && (
          <p role="status">Checking NMCT eCW for an existing insurance card…</p>
        )}
        {ecwIntakeId && (
          <InsuranceCards
            key={`${ecwIntakeId}:${cardRefresh || 0}`}
            intakeId={ecwIntakeId}
            background
            inline
          />
        )}
        {ecwStatus === 'unavailable' && (
          <p className="staff-small staff-muted">
            {identityAwaitingInquiry(result)
              ? 'No matching NMCT eCW card is available. The secure patient information link accepts details without a card.'
              : 'No matching NMCT eCW card is available. Staff can request a card from the caller below.'}
          </p>
        )}
      </section>
    </div>
  )
}
