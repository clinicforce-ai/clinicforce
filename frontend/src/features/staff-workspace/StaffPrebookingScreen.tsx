import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { ArrowLeft } from 'lucide-react'
import { ApiError } from '../../services/api/client'
import StaffPrebookingPlan from './StaffPrebookingPlan'
import {
  correctedPlan,
  defaultSelection,
  reconciledPlan,
  withStudyCount,
} from './prebookingSelection'
import { visitTypeHint } from './prebookingHints'
import { answeredReason } from './prebookingReason'
import PrebookingIssueReport from './PrebookingIssueReport'
import PrebookingPatientFields from './PrebookingPatientFields'
import PrebookingInsurerField from './PrebookingInsurerField'
import PrebookingOutcome from './PrebookingOutcome'
import PrebookingMedicareCoverage from './PrebookingMedicareCoverage'
import PrebookingBookingReadiness from './PrebookingBookingReadiness'
import { checkEstimate } from './prebookingCheck'
import { usePrebookingEcwLookup } from './usePrebookingEcwLookup'
import { usePrebookingRecovery } from './usePrebookingRecovery'
import PrebookingRecoveryStatus from './PrebookingRecoveryStatus'
import type { StaffIntake } from '../../services/api/staff-contracts'
import {
  getPrebookingContexts,
  getPrebookingOptions,
  planPrebookingServices,
  prebookingPhases,
  type PrebookingPhase,
  type PrebookingEstimateIdentity,
  type PrebookingEstimate,
  type PrebookingPlan,
} from '../../services/api/prebooking-eligibility'
type Payer = Awaited<ReturnType<typeof getPrebookingOptions>>['payers'][number]
type VisitType = 'new' | 'established' | 'unknown'
const empty: PrebookingEstimateIdentity = {
  payer_id: '',
  birth_date: '',
  member_id: '',
}
export default function StaffPrebookingScreen({
  onBack,
  onOpenIssues,
}: {
  onBack: () => void
  onOpenIssues: () => void
  practiceId: string
}) {
  const [payers, setPayers] = useState<Payer[]>([])
  const [insurer, setInsurer] = useState('')
  const [optionsState, setOptionsState] = useState<'idle' | 'loading' | 'ready' | 'failed'>('idle')
  const [contexts, setContexts] = useState<Array<{ id: string; label: string }>>([])
  const [contextId, setContextId] = useState('')
  const [busy, setBusy] = useState<'planning' | 'checking' | null>(null)
  const [phase, setPhase] = useState<PrebookingPhase>('searching_records')
  const checkRunning = useRef(false)
  const planningContinuation = useRef<{ id: string; date: string } | null>(null)
  const [error, setError] = useState('')
  const [form, setForm] = useState<PrebookingEstimateIdentity>(empty)
  const [reason, setReason] = useState('')
  const [serviceDate, setServiceDate] = useState('')
  const [visitType, setVisitType] = useState<VisitType>('new')
  const [autoCorrectionFrom, setAutoCorrectionFrom] = useState<VisitType | null>(null)
  const [officeEdited, setOfficeEdited] = useState(false)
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
  usePrebookingEcwLookup(result?.recovery_pending ? null : result, setEcwIntake, setEcwStatus)
  function clearResult() {
    setCardSession((value) => value + 1)
    setResult(null)
    setEcwIntake(null)
    setEcwStatus('unavailable')
  }
  const showResult = useCallback((estimate: PrebookingEstimate) => {
    if (!estimate.recovery_pending) {
      planningContinuation.current = estimate.planning_resume_job_id
        ? { id: estimate.planning_resume_job_id, date: estimate.checked_on }
        : null
    }
    setCardSession((value) => value + 1)
    setEcwIntake(null)
    setEcwStatus(
      estimate.patient_registration && estimate.patient_given_name && estimate.patient_family_name
        ? 'loading'
        : 'unavailable',
    )
    if (!estimate.recovery_pending && estimate.collection.decision !== 'unavailable') {
      const payerId = estimate.payer_route_id
      const memberId = estimate.patient_registration?.member_id
      if (
        (estimate.eligibility_verification === 'verified_active' ||
          estimate.eligibility_verification === 'verified_inactive') &&
        payerId &&
        memberId &&
        !estimate.planning_question
      ) {
        setInsurer(estimate.payer)
        setForm((current) => ({
          ...current,
          payer_id: payerId,
          member_id: memberId,
          payer_eligibility_support: null,
        }))
      }
      const scope = estimate.visit_classification
      if (scope) {
        if (scope.effective !== 'unknown') setVisitType(scope.effective)
        setSelected(
          Object.fromEntries(scope.selected_services.map(({ code, units }) => [code, units])),
        )
        setPlan((current) => (current ? reconciledPlan(current, scope) : current))
        if (scope.correction) setAutoCorrectionFrom(scope.requested)
      }
    }
    if (estimate.planning_question) {
      setPlan((current) =>
        current
          ? { ...current, planning: { ...current.planning, question: estimate.planning_question! } }
          : current,
      )
    }
    setResult(estimate)
  }, [])
  const recoveryPending = Boolean(result?.recovery_pending)
  const recovery = usePrebookingRecovery(
    recoveryPending ? result?.recovery_job_id : null,
    false,
    showResult,
    setPhase,
  )
  const estimateUnavailable =
    result?.collection.decision === 'unavailable' &&
    result.collection.basis !== 'eligibility_unresolved'
  const completedResult = recoveryPending || estimateUnavailable ? null : result
  const formLocked = Boolean(busy) || recoveryPending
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
  function change(key: keyof PrebookingEstimateIdentity, value: string) {
    planningContinuation.current = null
    setForm((current) => ({
      ...current,
      [key]: value,
      ...(key === 'payer_id' && !value ? { payer_eligibility_support: null } : {}),
    }))
    if ((key === 'member_id' || key === 'birth_date') && autoCorrectionFrom) {
      setVisitType(autoCorrectionFrom)
      setAutoCorrectionFrom(null)
      setPlan(null)
      setSelected({})
      setOfficeEdited(false)
    }
    clearResult()
    setError('')
  }
  function changeReason(value: string) {
    setReason(value)
    setPlan(null)
    setSelected({})
    setStudyCorrection(null)
    setOfficeEdited(false)
    clearResult()
  }
  function toggle(code: string, group?: PrebookingPlan['groups'][number]) {
    if (/^992(?:0[2-5]|1[2-5])$/.test(code)) setOfficeEdited(true)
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
    if (checkRunning.current || recoveryPending) return
    if (!answer && !form.birth_date) {
      setError("Enter the patient's birth date.")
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
    checkRunning.current = true
    setPhase('searching_records')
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
      if (!useExistingPlan) setSelected(included)
      if (!form.birth_date) {
        setError('Plan updated. Enter the patient’s birth date to check coverage.')
        return
      }
      setBusy('checking')
      const estimate = await checkEstimate(
        form,
        insurer.trim(),
        {
          reason: nextReason,
          visitType,
          contextId: contextId || null,
          serviceDate: serviceDate || planningContinuation.current?.date || '',
          planningResumeJobId: planningContinuation.current?.id,
          selected: included,
          planningSource:
            studyCorrection !== null || (officeEdited && useExistingPlan)
              ? 'front_desk_correction'
              : planned.planning.source,
        },
        setPhase,
      )
      showResult(estimate)
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 409) planningContinuation.current = null
      setError(
        caught instanceof ApiError && [0, 408].includes(caught.status)
          ? 'The request may have reached Stedi. Check Stedi activity before sending another inquiry.'
          : caught instanceof Error
            ? caught.message
            : 'The insurer check could not be completed.',
      )
    } finally {
      checkRunning.current = false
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
            Enter the patient's birth date, planned visit and available insurance details.
          </p>
        </div>
      </header>
      {error && (
        <p className="staff-alert staff-error" role="alert">
          {error}
        </p>
      )}
      <form className="staff-panel" onSubmit={(event) => void check(event)} autoComplete="off">
        <h2>Patient and insurance</h2>
        <div className="staff-two-columns">
          <PrebookingPatientFields
            form={form}
            today={today}
            busy={formLocked}
            onPatientChange={change}
          />
          <PrebookingInsurerField
            insurer={insurer}
            payerId={form.payer_id}
            payers={payers}
            optionsState={optionsState}
            busy={formLocked}
            onText={(value) => {
              setInsurer(value)
              setPayers([])
              setOptionsState(value.trim().length >= 2 ? 'loading' : 'idle')
              change('payer_id', '')
            }}
            onSelect={(payer) => {
              setInsurer(`${payer.name} (${payer.id})`)
              setPayers([])
              setOptionsState('idle')
              change('payer_id', payer.id)
              setForm((current) => ({
                ...current,
                payer_eligibility_support: payer.eligibility_support ?? null,
              }))
            }}
          />
          <label className="staff-field">
            <span>Patient visit type (optional)</span>
            <select
              value={visitType}
              disabled={formLocked}
              onChange={(event) => {
                setVisitType(event.target.value as VisitType)
                setAutoCorrectionFrom(null)
                changeReason(reason)
              }}
            >
              <option value="new">New to NMCT</option>
              <option value="established">Returning to NMCT</option>
            </select>
            <small>
              {autoCorrectionFrom
                ? 'Changed to Returning to NMCT because eCW shows a prior completed office visit with this clinician within three years.'
                : visitTypeHint(visitType)}
            </small>
          </label>
        </div>
        <label className="staff-field">
          <span>Reason for visit (optional)</span>
          <textarea
            value={reason}
            rows={2}
            maxLength={800}
            disabled={formLocked}
            onChange={(event) => changeReason(event.target.value)}
            placeholder="Example: Headache consultation, or hand numbness with EMG planned"
          />
        </label>
        <label className="staff-field">
          Planned visit date (optional)
          <input
            type="date"
            min={today}
            value={serviceDate}
            disabled={formLocked}
            onChange={(event) => {
              planningContinuation.current = null
              setServiceDate(event.target.value)
              if (autoCorrectionFrom) {
                setVisitType(autoCorrectionFrom)
                setAutoCorrectionFrom(null)
                setPlan(null)
                setSelected({})
                setOfficeEdited(false)
              }
              clearResult()
            }}
          />
        </label>
        {contexts.length === 1 && (
          <p className="staff-small staff-muted">
            {`Clinic provider and office used for pricing: ${contexts[0]?.label || 'None selected'}.`}
          </p>
        )}
        {plan && (
          <StaffPrebookingPlan
            plan={plan}
            selected={selected}
            busy={formLocked}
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
        <button className="staff-primary prebooking-submit" disabled={formLocked}>
          {busy === 'planning'
            ? 'Finding visit services…'
            : busy === 'checking'
              ? 'Checking with insurer…'
              : recoveryPending
                ? 'Estimate in progress…'
                : result
                  ? 'Update estimate'
                  : 'Check insurance and estimate visit'}
        </button>
        <p className="staff-small staff-muted">
          ClinicForce proposes services from the reason. Answer or adjust a known study count, then
          update to recheck Stedi. No patient or appointment is saved.
        </p>
      </form>
      {busy && (
        <p role="status">
          {busy === 'planning' ? 'Preparing planned services…' : prebookingPhases[phase]}
        </p>
      )}
      {recoveryPending && (
        <PrebookingRecoveryStatus
          phase={phase}
          error={recovery.error}
          retry={recovery.retry}
          onClose={() => {
            clearResult()
            setError('Review Stedi activity before starting another check for this patient.')
          }}
        />
      )}
      {estimateUnavailable && (
        <p role="alert" className="staff-alert staff-error">
          {result?.collection.reason}
        </p>
      )}
      {!recoveryPending && !estimateUnavailable && (
        <PrebookingOutcome
          result={completedResult}
          plan={plan}
          ecwIntake={ecwIntake}
          ecwStatus={ecwStatus}
          cardRefresh={cardRefresh}
          cardSession={cardSession}
          onCardReceived={onCardReceived}
          onEstimate={showResult}
          safety={
            <>
              {completedResult?.medicare_scheduling && (
                <PrebookingMedicareCoverage
                  key={cardSession}
                  coverage={completedResult.medicare_scheduling}
                  onConfirmed={() => {
                    setResult((current) =>
                      current?.medicare_scheduling?.confirmation_token &&
                      current.medicare_scheduling.confirmation_token ===
                        completedResult.medicare_scheduling?.confirmation_token
                        ? {
                            ...current,
                            medicare_scheduling: {
                              ...current.medicare_scheduling,
                              status: 'verified',
                            },
                          }
                        : current,
                    )
                  }}
                />
              )}
              {completedResult && <PrebookingBookingReadiness result={completedResult} />}
            </>
          }
        />
      )}
      <section className="staff-panel" aria-label="Pre-booking support">
        <a className="staff-text-button" href="/?prebooking">
          Patient self-service
        </a>
        <PrebookingIssueReport onOpenIssues={onOpenIssues} />
      </section>
    </div>
  )
}
