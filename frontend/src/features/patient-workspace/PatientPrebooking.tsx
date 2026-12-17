import { useRef, useState, type FormEvent } from 'react'
import { ApiError, json, request } from '../../services/api/client'
import '../staff-workspace/StaffWorkspace.css'

type Decision = {
  clinic: string
  amount_cents: number
  decision: 'insured' | 'partial' | 'deposit' | 'self_pay' | 'deferred'
  message: string
  question?: string
  question_kind?: 'visit' | 'card' | 'payment'
  self_pay_items?: Array<{
    code: string
    label?: string | null
    units: number
    amount_cents: number
  }>
  good_faith_estimate?: {
    patient: string
    birth_date: string
    issued_on: string
    service_date: string
    visit: string
    organization: string
    npi: string
    tin: string
    phone: string
    address: string
  } | null
}

const money = (cents: number) =>
  new Intl.NumberFormat('en-US', {
    style: 'currency',
    currency: 'USD',
  }).format(cents / 100)

export default function PatientPrebooking({ clinicNpi }: { clinicNpi: string }) {
  const running = useRef(false)
  const [busy, setBusy] = useState(false)
  const [insurance, setInsurance] = useState(true)
  const [npi, setNpi] = useState(clinicNpi)
  const [insurer, setInsurer] = useState('')
  const [memberId, setMemberId] = useState('')
  const [readingCard, setReadingCard] = useState(false)
  const [dependent, setDependent] = useState(false)
  const [reason, setReason] = useState('')
  const [answer, setAnswer] = useState('')
  const [result, setResult] = useState<Decision | null>(null)
  const [error, setError] = useState('')
  const [signIn, setSignIn] = useState(false)

  async function readCard(files: FileList | null) {
    if (!files?.length || readingCard) return
    const upload = new FormData()
    for (const file of files) upload.append('files', file)
    setReadingCard(true)
    setError('')
    try {
      const card = await request<{ insurer: string; member_id: string }>(
        '/api/patient/prebooking/read-card',
        { method: 'POST', body: upload },
      )
      if (card.insurer) setInsurer(card.insurer)
      if (card.member_id) setMemberId(card.member_id)
      setResult(null)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'ClinicForce could not read this card.')
    } finally {
      setReadingCard(false)
    }
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (running.current) return
    const fields = new FormData(event.currentTarget)
    const field = (key: string) => String(fields.get(key) || '').trim()
    const visitReason = [reason.trim(), answer.trim()].filter(Boolean).join('\n')
    if (visitReason.length > 800) {
      setError('Shorten the visit description and your reply to 800 characters total.')
      return
    }
    running.current = true
    setBusy(true)
    setError('')
    setSignIn(false)
    try {
      const decision = await request<Decision>(
        '/api/patient/prebooking/check',
        json({
          clinic_npi: field('clinic_npi'),
          reason: visitReason,
          visit_type: field('visit_type'),
          service_date: field('service_date'),
          payment_preference: insurance ? 'insurance' : 'self_pay',
          public_coverage: field('public_coverage') || 'unsure',
          insurer: field('insurer'),
          member_id: field('member_id'),
          relationship: insurance && dependent ? 'dependent' : 'self',
          subscriber_given_name: field('subscriber_given_name'),
          subscriber_family_name: field('subscriber_family_name'),
          subscriber_birth_date: field('subscriber_birth_date') || null,
        }),
        { timeoutMs: 60_000 },
      )
      setReason(visitReason)
      setAnswer('')
      setResult(decision)
    } catch (cause) {
      setSignIn(cause instanceof ApiError && cause.status === 401)
      setResult(null)
      setError(
        cause instanceof Error ? cause.message : 'ClinicForce could not complete this check.',
      )
    } finally {
      running.current = false
      setBusy(false)
    }
  }

  return (
    <section className="staff-narrow" aria-label="ClinicForce pre-booking">
      <header className="staff-header">
        <h1>Check your visit cost before booking</h1>
      </header>
      <form
        className="staff-panel print:hidden"
        onSubmit={(event) => void submit(event)}
        autoComplete="off"
      >
        <fieldset disabled={busy || readingCard}>
          <div className="staff-two-columns">
            <label className="staff-field">
              Clinic NPI
              <input
                name="clinic_npi"
                inputMode="numeric"
                pattern="[0-9]{10}"
                maxLength={10}
                value={npi}
                onChange={(event) => setNpi(event.target.value)}
                required
              />
            </label>
            <label className="staff-field">
              Expected visit date
              <input
                name="service_date"
                type="date"
                min={new Date().toLocaleDateString('en-CA')}
                required
              />
            </label>
            <label className="staff-field">
              Have you visited this clinic?
              <select name="visit_type" defaultValue="unknown">
                <option value="unknown">I’m not sure</option>
                <option value="new">No</option>
                <option value="established">Yes</option>
              </select>
            </label>
            <label className="staff-field">
              How will you pay?
              <select
                value={insurance ? 'insurance' : 'self_pay'}
                onChange={(event) => {
                  setResult(null)
                  setInsurance(event.target.value === 'insurance')
                }}
              >
                <option value="insurance">Use insurance</option>
                <option value="self_pay">Request a self-pay estimate</option>
              </select>
            </label>
            {!insurance && (
              <label className="staff-field">
                Do you have government health coverage?
                <select name="public_coverage" defaultValue="unsure">
                  <option value="unsure">I’m not sure</option>
                  <option value="yes">Yes</option>
                  <option value="no">No</option>
                </select>
              </label>
            )}
            {insurance && (
              <>
                <label className="staff-field">
                  Insurance company
                  <input
                    name="insurer"
                    value={insurer}
                    maxLength={200}
                    onChange={(event) => setInsurer(event.target.value)}
                  />
                </label>
                <label className="staff-field">
                  Member ID
                  <input
                    name="member_id"
                    value={memberId}
                    maxLength={80}
                    onChange={(event) => setMemberId(event.target.value)}
                  />
                </label>
                <label className="staff-field">
                  Are you the policyholder?
                  <select
                    value={dependent ? 'dependent' : 'self'}
                    onChange={(event) => setDependent(event.target.value === 'dependent')}
                  >
                    <option value="self">Yes</option>
                    <option value="dependent">No, I’m a dependent</option>
                  </select>
                </label>
                {dependent && (
                  <>
                    <label className="staff-field">
                      Policyholder first name
                      <input name="subscriber_given_name" maxLength={100} />
                    </label>
                    <label className="staff-field">
                      Policyholder last name
                      <input name="subscriber_family_name" maxLength={100} />
                    </label>
                    <label className="staff-field">
                      Policyholder birth date, if known
                      <input name="subscriber_birth_date" type="date" />
                    </label>
                  </>
                )}
              </>
            )}
          </div>
          {insurance && (
            <label className="staff-field">
              {readingCard ? 'Reading card…' : 'Read details from an insurance card'}
              <input
                type="file"
                accept="image/png,image/jpeg,application/pdf"
                multiple
                onChange={(event) => void readCard(event.target.files)}
              />
            </label>
          )}
          {insurance && /^\d{10}$/.test(npi) && (
            <p>
              <a href={`/?clinic=${npi}`}>Send a copy of your insurance card to the clinic</a>
            </p>
          )}
          <label className="staff-field">
            What kind of visit or test are you planning?
            <textarea
              value={reason}
              maxLength={800}
              rows={3}
              onChange={(event) => setReason(event.target.value)}
            />
          </label>
          {result?.question && (!result.question_kind || result.question_kind === 'visit') && (
            <label className="staff-field">
              <span>ClinicForce asks: {result.question}</span>
              <textarea
                value={answer}
                maxLength={500}
                rows={2}
                onChange={(event) => setAnswer(event.target.value)}
              />
            </label>
          )}
          {result?.question && result.question_kind && result.question_kind !== 'visit' && (
            <p role="status">{result.question}</p>
          )}
          <button className="staff-primary">
            {busy ? 'Checking…' : result ? 'Update estimate' : 'Get estimate'}
          </button>
        </fieldset>
      </form>
      {error && (
        <p role="alert" className="staff-alert staff-error">
          {error}
          {signIn && (
            <>
              {' '}
              <a href="/?patient">Open patient sign-in</a>
            </>
          )}
        </p>
      )}
      {result && (
        <section className="staff-panel" aria-live="polite">
          <h2>{result.good_faith_estimate ? 'Good Faith Estimate' : result.clinic}</h2>
          {result.good_faith_estimate && (
            <div>
              <p>
                {result.good_faith_estimate.patient} · Date of birth{' '}
                {result.good_faith_estimate.birth_date}
              </p>
              <p>
                Issued {result.good_faith_estimate.issued_on} · Expected visit{' '}
                {result.good_faith_estimate.service_date}
              </p>
              <p>{result.good_faith_estimate.visit}</p>
              <p>
                {result.good_faith_estimate.organization} · {result.good_faith_estimate.address}
              </p>
              <p>
                Clinic phone {result.good_faith_estimate.phone} · NPI{' '}
                {result.good_faith_estimate.npi} · TIN {result.good_faith_estimate.tin}
              </p>
            </div>
          )}
          <p>
            Upfront amount <strong>{money(result.amount_cents)}</strong>
          </p>
          <p>{result.message}</p>
          {!!result.self_pay_items?.length && (
            <ul>
              {result.self_pay_items.map((item) => (
                <li key={item.code}>
                  {item.label || 'Service'} ({item.code}) × {item.units}: {money(item.amount_cents)}
                </li>
              ))}
            </ul>
          )}
          {result.good_faith_estimate && (
            <div>
              <p>
                This estimate reflects the clinic services expected for this visit when it was
                prepared. Unexpected services can add charges. You can request a separate estimate
                from providers who bill you separately. You are free to choose whether to receive
                these services.
              </p>
              <p>
                Keep a copy. If the clinic bills at least $400 above this estimate, you may be able
                to dispute the charges through the federal patient-provider dispute process.
                Disputing a bill does not affect your right to care.
              </p>
              <p>
                <a href="https://www.cms.gov/initiatives/your-patient-rights/medical-bill-rights">
                  Learn about medical bill rights
                </a>
              </p>
            </div>
          )}
          {result.decision === 'self_pay' && (
            <button
              type="button"
              className="staff-text-button print:hidden"
              onClick={() => window.print()}
            >
              Print estimate
            </button>
          )}
        </section>
      )}
    </section>
  )
}
