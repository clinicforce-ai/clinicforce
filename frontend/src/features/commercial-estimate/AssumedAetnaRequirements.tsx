import { FileText } from 'lucide-react'

export default function AssumedAetnaRequirements() {
  return (
    <>
      {(['Referral', 'Prior authorization'] as const).map((title) => (
        <div className="is-reported" key={title}>
          <FileText size={20} aria-hidden="true" />
          <div className="requirement-content">
            {title}
            <strong>
              {title === 'Referral' ? 'No referral hold' : 'No authorization hold'} · clinic
              assumption
            </strong>
            <small>
              Clinic collection assumption for the planned video CPT; final claim rules still apply.
            </small>
          </div>
        </div>
      ))}
    </>
  )
}
