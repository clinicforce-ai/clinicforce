import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { ArrowLeft } from 'lucide-react'
import { ApiError } from '../../services/api/client'
import StaffPrebookingResult from './StaffPrebookingResult'
import StaffPrebookingPlan from './StaffPrebookingPlan'
import { correctedPlan, defaultSelection, withStudyCount } from './prebookingSelection'
import { visitTypeHint } from './prebookingHints'
import { answeredReason } from './prebookingReason'
import PrebookingIssueReport from './PrebookingIssueReport'
import PrebookingCardRequest from './PrebookingCardRequest'
import PrebookingRecovery from './PrebookingRecovery'
import PrebookingBillingProtection, {
  type PrebookingBillingCheck,
} from './PrebookingBillingProtection'
import { createStaffEcwLookup } from '../../services/api/staff-intake'
import type { StaffIntake } from '../../services/api/staff-contracts'
import {
  checkPrebookingEstimate,
  getPrebookingContexts,
  getPrebookingOptions,
  planPrebookingServices,
  type PrebookingDetails,
  type PrebookingEstimate,
  type PrebookingDiscovery,
  type PrebookingPlan,
} from '../../services/api/prebooking-eligibility'
type Payer = Awaited<ReturnType<typeof getPrebookingOptions>>['payers'][number]
type VisitType = 'new' | 'established' | 'unknown'
const empty: PrebookingDetails = {
  payer_id: '',
  given_name: '',
  family_name: '',
  birth_date: '',
  member_id: '',
}
export default function StaffPrebookingScreen({
  onBack,
  onOpenIssues,
  admin,
}: {
  onBack: () => void
  onOpenIssues: () => void
  practiceId: string
  admin: boolean
}) {
  const [payers, setPayers] = useState<Payer[]>([])
  const [insurer, setInsurer] = useState('')
  const [optionsState, setOptionsState] = useState<'idle' | 'loading' | 'ready' | 'failed'>('idle')
  const [contexts, setContexts] = useState<Array<{ id: string; label: string }>>([])
  const [contextId, setContextId] = useState('')
  const [busy, setBusy] = useState<'planning' | 'checking' | null>(null)
  const [error, setError] = useState('')
  const [form, setForm] = useState<PrebookingDetails>(empty)
  const [billingProtection, setBillingProtection] = useState<PrebookingBillingCheck | null>(null)
  const [reason, setReason] = useState('')
  const [visitType, setVisitType] = useState<VisitType>('new')
  const [plan, setPlan] = useState<PrebookingPlan | null>(null)
  const [selected, setSelected] = useState<Record<string, number>>({})
  const [studyCorrection, setStudyCorrection] = useState<number | null>(null)
  const [result, setResult] = useState<PrebookingEstimate | null>(null)
  const [ecwIntake, setEcwIntake] = useState<StaffIntake | null>(null)
  const [ecwStatus, setEcwStatus] = useState<'loading' | 'found' | 'unavailable'>('unavailable')
  const [cardRefresh, setCardRefresh] = useState(0)
  const [cardSession, setCardSession] = useState(0)
  const onCardReceived = useCallback(() => setCardRefresh((value) => value + 1), [])
  const today = new Date().toLocaleDateString('en-CA')
  useEffect(() => {
    let active = true
    if (
      !result?.patient_registration ||
      !result.patient_given_name ||
      !result.patient_family_name
    ) {
      return () => {
        active = false
      }
    }
    void createStaffEcwLookup({
      given_name: result.patient_given_name,
      middle_initial: '',
      family_name: result.patient_family_name,
      birth_date: result.patient_birth_date,
    })
      .then((match) => {
        if (!active) return
        if ('status' in match && match.status === 'selection_required') {
          setEcwStatus('unavailable')
        } else if ('id' in match) {
          setEcwIntake(match)
          setEcwStatus('found')
        }
      })
      .catch(() => {
        if (active) setEcwStatus('unavailable')
      })
    return () => {
      active = false
    }
  }, [result])
  function clearResult() {
    setCardSession((value) => value + 1)
    setResult(null)
    setEcwIntake(null)
    setEcwStatus('unavailable')
  }
  function showResult(estimate: PrebookingEstimate) {
    setCardSession((value) => value + 1)
    setEcwIntake(null)
    setEcwStatus(
      estimate.patient_registration && estimate.patient_given_name && estimate.patient_family_name
        ? 'loading'
        : 'unavailable',
    )
    setResult(estimate)
  }
  useEffect(() => {
    getPrebookingContexts()
      .then(({ contexts: choices }) => {
        setContexts(choices)
        setContextId(choices.length === 1 ? choices[0].id : '')
      })
      .catch(() => setContexts([]))
  }, [])
  useEffect(() => {
    if (insurer.trim().length < 2 || form.payer_id) return
    let active = true
    const timer = window.setTimeout(() => {
      getPrebookingOptions(insurer.trim())
        .then((value) => {
          if (active) {
            setPayers(value.payers)
            setOptionsState('ready')
          }
        })
        .catch(() => {
          if (active) {
            setOptionsState('failed')
          }
        })
    }, 300)
    return () => {
      active = false
      window.clearTimeout(timer)
    }
  }, [insurer, form.payer_id])
  function change(key: keyof PrebookingDetails, value: string) {
    setBillingProtection(null)
    setForm((current) => ({
      ...current,
      [key]: value,
      ...(key === 'payer_id' && !value ? { payer_eligibility_support: null } : {}),
    }))
    clearResult()
    setError('')
  }
  function changeReason(value: string) {
    setReason(value)
    setPlan(null)
    setSelected({})
    setStudyCorrection(null)
    clearResult()
  }
  function toggle(code: string, group?: PrebookingPlan['groups'][number]) {
    setSelected((current) => {
      const next = { ...current }
      if (code in next) delete next[code]
      else {
        if (group?.selection_mode === 'single')
          group.codes.forEach((item) => {
            delete next[item.code]
          })
        next[code] = 1
      }
      return next
    })
    clearResult()
  }
  async function check(event?: FormEvent<HTMLFormElement>, answer?: string) {
    event?.preventDefault()
    if (busy) return
    if (!answer && (!form.birth_date || !form.member_id.trim())) {
      setError('Enter the patient birth date and member ID.')
      return
    }
    if (!answer && !form.payer_id) {
      setError('Select an insurance company from the search results.')
      return
    }
    const answered = answeredReason(reason, answer, plan)
    const nextReason =
      studyCorrection === null
        ? answered
        : `${answered}\nFront desk confirmed ${studyCorrection} NCS studies are planned.`
    if (nextReason.length > 800) {
      setError('Shorten the visit description before adding this answer.')
      return
    }
    const useExistingPlan = Boolean(plan && !answer && studyCorrection === null)
    setBusy(useExistingPlan ? 'checking' : 'planning')
    clearResult()
    setError('')
    try {
      const planned = useExistingPlan ? plan! : await planPrebookingServices(nextReason, visitType)
      if (!useExistingPlan) {
        setReason(nextReason)
        setPlan(studyCorrection === null ? planned : correctedPlan(planned))
        setStudyCorrection(null)
      }
      const included = useExistingPlan ? selected : defaultSelection(planned)
      if (!Object.keys(included).length) {
        setError(
          planned.planning.question || 'Describe the planned visit before checking its price.',
        )
        return
      }
      if (!useExistingPlan) setSelected(included)
      if (!form.birth_date || !form.member_id.trim() || !form.payer_id) {
        setError(
          'Plan updated. Enter the birth date, member ID and selected insurer to check Stedi.',
        )
        return
      }
      setBusy('checking')
      const estimate = await checkPrebookingEstimate({
        ...form,
        billing_protection: billingProtection,
        insurer_text: insurer.trim(),
        reason: nextReason,
        visit_type: visitType,
        service_date: null,
        network_context_id: contextId || null,
        relationship: 'self',
        subscriber_given_name: '',
        subscriber_family_name: '',
        subscriber_birth_date: null,
        selected_services: Object.entries(included).map(([code, units]) => ({ code, units })),
        planning_source:
          studyCorrection === null ? planned.planning.source : 'front_desk_correction',
      })
      showResult(estimate)
    } catch (caught) {
      setError(
        caught instanceof ApiError && [0, 408].includes(caught.status)
          ? 'The request may have reached Stedi. Check Stedi activity before sending another inquiry.'
          : caught instanceof Error
            ? caught.message
            : 'The insurer check could not be completed.',
      )
    } finally {
      setBusy(null)
    }
  }
  async function checkRecovered({
    details,
    payerName,
    discovery,
  }: {
    details: PrebookingDetails
    payerName: string
    discovery?: PrebookingDiscovery
  }) {
    if (!plan || !Object.keys(selected).length)
      throw new Error('The visit plan is unavailable. Start a new check.')
    setBusy('checking')
    setError('')
    try {
      const estimate = await checkPrebookingEstimate({
        ...details,
        billing_protection: null,
        insurer_text: payerName,
        reason: reason.trim(),
        visit_type: visitType,
        service_date: null,
        network_context_id: contextId || null,
        relationship: discovery?.relationship === 'dependent' ? 'dependent' : 'self',
        subscriber_given_name: discovery?.subscriber_given_name || '',
        subscriber_family_name: discovery?.subscriber_family_name || '',
        subscriber_birth_date: discovery?.subscriber_birth_date || null,
        selected_services: Object.entries(selected).map(([code, units]) => ({ code, units })),
        planning_source: plan.planning.source,
      })
      setForm(details)
      setBillingProtection(null)
      setInsurer(payerName)
      showResult(estimate)
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : 'The corrected insurer check failed.')
      throw caught
    } finally {
      setBusy(null)
    }
  }
  return (
    <div className="staff-narrow">
      <button type="button" className="staff-text-button" onClick={onBack} disabled={Boolean(busy)}>
        <ArrowLeft size={18} /> Back to clinical patients
      </button>
      <header className="staff-header">
        <div>
          <div className="staff-eyebrow">Prospective patient</div>
          <h1>Check insurance before booking</h1>
          <p className="staff-muted">
            Enter the patient's birth date and member ID, then select the insurance company from the
            Stedi directory. The insurer's matched registration details appear above the estimate.
          </p>
        </div>
        <PrebookingIssueReport onOpenIssues={onOpenIssues} />
      </header>
      {error && (
        <p className="staff-alert staff-error" role="alert">
          {error}
        </p>
      )}
      <form className="staff-panel" onSubmit={(event) => void check(event)} autoComplete="off">
        <h2>Patient and insurance</h2>
        <div className="staff-two-columns">
          <label className="staff-field">
            <span>Patient's birth date *</span>
            <input
              type="date"
              value={form.birth_date}
              required
              min="1850-01-01"
              max={today}
              disabled={Boolean(busy)}
              onChange={(event) => change('birth_date', event.target.value)}
            />
          </label>
          <label className="staff-field">
            <span>Member ID *</span>
            <input
              value={form.member_id}
              required
              maxLength={80}
              disabled={Boolean(busy)}
              onChange={(event) => change('member_id', event.target.value)}
            />
            <small>Enter the complete ID from the insurance card.</small>
          </label>
          <div className="staff-field">
            <label htmlFor="prebooking-insurer">Insurance company *</label>
            <input
              id="prebooking-insurer"
              value={insurer}
              maxLength={200}
              disabled={Boolean(busy)}
              aria-describedby="prebooking-insurer-help"
              placeholder="Search Aetna, BCBS, Cigna…"
              onChange={(event) => {
                const value = event.target.value
                setInsurer(value)
                setPayers([])
                setOptionsState(value.trim().length >= 2 ? 'loading' : 'idle')
                change('payer_id', '')
              }}
            />
            {payers.length > 0 && !form.payer_id && (
              <div
                className="prebooking-payer-options"
                role="listbox"
                aria-label="Matching insurance companies"
              >
                {payers.map((payer) => (
                  <button
                    key={payer.id}
                    type="button"
                    role="option"
                    aria-selected={false}
                    disabled={Boolean(busy)}
                    onClick={() => {
                      setInsurer(`${payer.name} (${payer.id})`)
                      setPayers([])
                      setOptionsState('idle')
                      change('payer_id', payer.id)
                      setForm((current) => ({
                        ...current,
                        payer_eligibility_support: payer.eligibility_support ?? null,
                      }))
                    }}
                  >
                    {payer.name} ({payer.id})
                    {payer.eligibility_support === 'NOT_SUPPORTED'
                      ? ' · Stedi eligibility unavailable'
                      : ''}
                  </button>
                ))}
              </div>
            )}
            <small id="prebooking-insurer-help" aria-live="polite">
              {form.payer_id
                ? 'Insurer selected.'
                : optionsState === 'loading'
                  ? 'Searching insurance companies…'
                  : optionsState === 'ready' && !payers.length
                    ? 'No matching insurer found. Search the administrator shown on the card.'
                    : optionsState === 'failed'
                      ? 'Payer search is unavailable. Try again when the directory is available.'
                      : 'Select the insurer from the search results to check this member.'}
            </small>
            {/\b(?:phcs|multiplan)\b/i.test(insurer) && !/\bsbma\b/i.test(insurer) && (
              <small>
                PHCS and MultiPlan name a provider network. Search for the benefits administrator
                printed on the card, such as SBMA.
              </small>
            )}
          </div>
          <label className="staff-field">
            <span>Patient visit type (optional)</span>
            <select
              value={visitType}
              disabled={Boolean(busy)}
              onChange={(event) => {
                setVisitType(event.target.value as VisitType)
                changeReason(reason)
              }}
            >
              <option value="new">New to NMCT</option>
              <option value="established">Returning to NMCT</option>
            </select>
            <small>{visitTypeHint(visitType)}</small>
          </label>
        </div>
        <label className="staff-field">
          <span>Reason for visit (optional)</span>
          <textarea
            value={reason}
            rows={2}
            maxLength={800}
            disabled={Boolean(busy)}
            onChange={(event) => changeReason(event.target.value)}
            placeholder="Example: Headache consultation, or hand numbness with EMG planned"
          />
        </label>
        {admin && (
          <PrebookingBillingProtection
            value={billingProtection}
            disabled={Boolean(busy)}
            onChange={(value) => {
              setBillingProtection(value)
              clearResult()
            }}
          />
        )}
        {contexts.length === 1 && (
          <p className="staff-small staff-muted">
            {`Clinic provider and office used for pricing: ${contexts[0]?.label || 'None selected'}.`}
          </p>
        )}
        {plan && (
          <StaffPrebookingPlan
            plan={plan}
            selected={selected}
            busy={Boolean(busy)}
            onToggle={toggle}
            onUnits={(code, units) => {
              setSelected({ ...selected, [code]: units })
              clearResult()
            }}
            onStudyCount={(count) => {
              try {
                setSelected(withStudyCount(selected, count, plan))
                setStudyCorrection(count)
                clearResult()
                setError('')
              } catch (cause) {
                setError(
                  cause instanceof Error ? cause.message : 'Could not select the study count.',
                )
              }
            }}
            onAnswer={(answer) => void check(undefined, answer)}
          />
        )}
        <button className="staff-primary prebooking-submit" disabled={Boolean(busy)}>
          {busy === 'planning'
            ? 'Finding visit services…'
            : busy === 'checking'
              ? 'Checking with insurer…'
              : result
                ? 'Update estimate'
                : 'Check insurance and estimate visit'}
        </button>
        <p className="staff-small staff-muted">
          ClinicForce proposes services from the reason. Answer or adjust a known study count, then
          update to recheck Stedi. No patient or appointment is saved.
        </p>
      </form>
      {result && plan && (
        <StaffPrebookingResult
          result={result}
          plan={plan}
          ecwIntakeId={ecwIntake?.id}
          ecwStatus={ecwStatus}
          cardRefresh={cardRefresh}
        />
      )}
      {result && !result.patient_registration && result.check_ids.length > 0 && (
        <PrebookingRecovery
          key={result.check_ids.join(':')}
          result={result}
          details={form}
          payerName={insurer}
          networkContextId={contextId || null}
          onResolved={checkRecovered}
        />
      )}
      <PrebookingCardRequest
        key={cardSession}
        ecwIntakeId={ecwIntake?.id || null}
        ecwLoading={ecwStatus === 'loading'}
        suggestedEmail={result?.patient_registration?.email || ''}
        onCardReceived={onCardReceived}
      />
    </div>
  )
}
