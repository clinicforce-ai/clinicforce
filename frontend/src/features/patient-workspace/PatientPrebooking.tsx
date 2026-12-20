import { useRef, useState, type FormEvent } from 'react'
import { ApiError, request } from '../../services/api/client'
import {
  prebookingCheck,
  prebookingPhases,
  type CollectionDecision,
  type EligibilityVerification,
  type PrebookingPhase,
} from '../../services/api/prebooking-eligibility'
import PrebookingAmount from '../staff-workspace/PrebookingAmount'
import { usePrebookingRecovery } from '../staff-workspace/usePrebookingRecovery'
import PrebookingRecoveryStatus from '../staff-workspace/PrebookingRecoveryStatus'
import '../staff-workspace/StaffWorkspace.css'

type Decision = {
  recovery_job_id?: string | null
  recovery_pending?: boolean
  clinic: string
  amount_cents: number | null
  decision: CollectionDecision
  estimated_patient_responsibility_cents?: number | null
  eligibility_verification?: EligibilityVerification
  message: string
  question?: string
  question_kind?: 'visit' | 'card'
  payer_contact?: { name?: string | null; phone?: string | null; questions: string[] } | null
}

export default function PatientPrebooking({ clinicNpi }: { clinicNpi: string }) {
  const running = useRef(false)
  const [busy, setBusy] = useState(false)
  const [phase, setPhase] = useState<PrebookingPhase>('searching_records')
  const [npi, setNpi] = useState(clinicNpi)
  const [insurer, setInsurer] = useState('')
  const [memberId, setMemberId] = useState('')
  const [readingCard, setReadingCard] = useState(false)
  const [reason, setReason] = useState('')
  const [answer, setAnswer] = useState('')
  const [result, setResult] = useState<Decision | null>(null)
  const recoveryPending = Boolean(result?.recovery_pending)
  const recovery = usePrebookingRecovery(
    recoveryPending ? result?.recovery_job_id : null,
    true,
    setResult,
    setPhase,
  )
  const estimateUnavailable = result?.decision === 'unavailable'
  const completedResult = recoveryPending || estimateUnavailable ? null : result
  const [error, setError] = useState('')
  const [signIn, setSignIn] = useState(false)

  async function readCard(files: FileList | null) {
    if (!files?.length || readingCard) return
    const upload = new FormData()
    for (const file of files) upload.append('files', file)
    setReadingCard(true)
    setError('')
    setSignIn(false)
    try {
      const card = await request<{ insurer: string; member_id: string }>(
        '/api/patient/prebooking/read-card',
        { method: 'POST', body: upload },
      )
      if (card.insurer) setInsurer(card.insurer)
      if (card.member_id) setMemberId(card.member_id)
      setResult(null)
    } catch (cause) {
      setSignIn(cause instanceof ApiError && cause.status === 401)
      setError(cause instanceof Error ? cause.message : 'ClinicForce could not read this card.')
    } finally {
      setReadingCard(false)
    }
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (running.current || recoveryPending) return
    const fields = new FormData(event.currentTarget)
    const field = (key: string) => String(fields.get(key) || '').trim()
    const visitReason = [reason.trim(), answer.trim()].filter(Boolean).join('\n')
    if (visitReason.length > 800) {
      setError('Shorten the visit description and your reply to 800 characters total.')
      return
    }
    running.current = true
    setPhase('searching_records')
    setBusy(true)
    setError('')
    setSignIn(false)
    setResult(null)
    try {
      const decision = await prebookingCheck<Decision>(
        '/api/patient/prebooking/check',
        {
          clinic_npi: field('clinic_npi'),
          reason: visitReason,
          visit_type: field('visit_type'),
          insurer: field('insurer'),
          member_id: field('member_id'),
          ...(field('service_date') ? { service_date: field('service_date') } : {}),
        },
        setPhase,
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
      {completedResult && (
        <PrebookingAmount
          amount={completedResult.amount_cents}
          message={completedResult.message}
          decision={completedResult.decision}
          responsibility={completedResult.estimated_patient_responsibility_cents}
          eligibility={completedResult.eligibility_verification}
        />
      )}
      {completedResult?.payer_contact && (
        <section className="staff-panel" aria-label="Insurance follow-up">
          <h2>Insurance follow-up</h2>
          <p>
            Share these questions with the clinic.
            {completedResult.payer_contact.phone && (
              <>
                {' '}
                Provider services for {completedResult.payer_contact.name || 'your insurer'} can be
                reached at{' '}
                <a href={`tel:${completedResult.payer_contact.phone}`}>
                  {completedResult.payer_contact.phone}
                </a>
                .
              </>
            )}
          </p>
          <ul>
            {completedResult.payer_contact.questions.map((question) => (
              <li key={question}>{question}</li>
            ))}
          </ul>
        </section>
      )}
      {busy && <p role="status">{prebookingPhases[phase]}</p>}
      {recoveryPending && (
        <PrebookingRecoveryStatus
          phase={phase}
          error={recovery.error}
          retry={recovery.retry}
          onClose={() => {
            setResult(null)
            setError('Contact the clinic before repeating this estimate.')
          }}
        />
      )}
      {estimateUnavailable && (
        <p role="alert" className="staff-alert staff-error">
          {result?.message}
        </p>
      )}
      <form
        className="staff-panel print:hidden"
        onSubmit={(event) => void submit(event)}
        autoComplete="off"
      >
        <fieldset disabled={busy || readingCard || recoveryPending}>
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
              Have you visited this clinic?
              <select name="visit_type" defaultValue="unknown">
                <option value="unknown">I’m not sure</option>
                <option value="new">No</option>
                <option value="established">Yes</option>
              </select>
            </label>
            <label className="staff-field">
              Insurance company
              <input
                name="insurer"
                placeholder="Enter your insurer or Self-pay"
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
              Planned visit date (optional)
              <input name="service_date" type="date" />
            </label>
          </div>
          <label className="staff-field">
            {readingCard ? 'Reading card…' : 'Read details from an insurance card'}
            <input
              type="file"
              accept="image/png,image/jpeg,application/pdf"
              multiple
              onChange={(event) => void readCard(event.target.files)}
            />
          </label>
          {/^\d{10}$/.test(npi) && (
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
          {completedResult?.question &&
            (!completedResult.question_kind || completedResult.question_kind === 'visit') && (
              <label className="staff-field">
                <span>ClinicForce asks: {completedResult.question}</span>
                <textarea
                  value={answer}
                  maxLength={500}
                  rows={2}
                  onChange={(event) => setAnswer(event.target.value)}
                />
              </label>
            )}
          {completedResult?.question &&
            completedResult.question_kind &&
            completedResult.question_kind !== 'visit' && (
              <p role="status">{completedResult.question}</p>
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
              <a href="/?patient" target="_blank" rel="noopener noreferrer">
                Open patient sign-in
              </a>
            </>
          )}
        </p>
      )}
    </section>
  )
}
