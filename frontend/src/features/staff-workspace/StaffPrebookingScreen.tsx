import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { ArrowLeft } from 'lucide-react'
import { ApiError } from '../../services/api/client'
import StaffPrebookingPlan from './StaffPrebookingPlan'
import { correctedPlan, defaultSelection, withStudyCount } from './prebookingSelection'
import { visitTypeHint } from './prebookingHints'
import { answeredReason } from './prebookingReason'
import PrebookingIssueReport from './PrebookingIssueReport'
import PrebookingPatientFields from './PrebookingPatientFields'
import PrebookingInsurerField from './PrebookingInsurerField'
import PrebookingOutcome from './PrebookingOutcome'
import { checkEstimate } from './prebookingCheck'
import { createStaffEcwLookup } from '../../services/api/staff-intake'
import type { StaffIntake } from '../../services/api/staff-contracts'
import {
  getPrebookingContexts,
  getPrebookingOptions,
  planPrebookingServices,
  type PrebookingDetails,
  type PrebookingEstimate,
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
  const checkRunning = useRef(false)
  const [error, setError] = useState('')
  const [form, setForm] = useState<PrebookingDetails>(empty)
  const [serviceDate, setServiceDate] = useState(() => new Date().toLocaleDateString('en-CA'))
  const [paymentPreference, setPaymentPreference] = useState<'insurance' | 'self_pay'>('insurance')
  const [relationship, setRelationship] = useState<'self' | 'dependent'>('self')
  const [subscriberFirst, setSubscriberFirst] = useState('')
  const [subscriberLast, setSubscriberLast] = useState('')
  const [subscriberBirth, setSubscriberBirth] = useState('')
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
    if (checkRunning.current) return
    if (!answer && (!form.birth_date || !form.given_name.trim() || !form.family_name.trim())) {
      setError('Enter the patient name and birth date from the insurance card.')
      return
    }
    if (
      !answer &&
      relationship === 'dependent' &&
      (!subscriberFirst.trim() || !subscriberLast.trim())
    ) {
      setError('Enter the policyholder name for a dependent.')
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
      if (!form.birth_date || !form.given_name.trim() || !form.family_name.trim()) {
        setError('Plan updated. Enter the patient name and birth date to check coverage.')
        return
      }
      setBusy('checking')
      const estimate = await checkEstimate(
        {
          form,
          payerName: insurer.trim(),
          relationship,
          subscriberFirst: subscriberFirst.trim(),
          subscriberLast: subscriberLast.trim(),
          subscriberBirth: subscriberBirth || null,
        },
        {
          reason: nextReason,
          visitType,
          serviceDate,
          paymentPreference,
          contextId: contextId || null,
          selected: included,
          planningSource:
            studyCorrection === null ? planned.planning.source : 'front_desk_correction',
        },
      )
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
            Enter the patient's insurance-card name, birth date, planned visit and insurer.
            ClinicForce decides the amount to collect before booking.
          </p>
        </div>
        <div>
          <a className="staff-text-button" href="/?prebooking">
            Patient self-service
          </a>
          <PrebookingIssueReport onOpenIssues={onOpenIssues} />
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
            serviceDate={serviceDate}
            relationship={relationship}
            subscriberFirst={subscriberFirst}
            subscriberLast={subscriberLast}
            subscriberBirth={subscriberBirth}
            busy={Boolean(busy)}
            onPatientChange={change}
            onServiceDate={(value) => {
              setServiceDate(value)
              clearResult()
            }}
            onRelationship={(value) => {
              setRelationship(value)
              clearResult()
            }}
            onSubscriberFirst={(value) => {
              setSubscriberFirst(value)
              clearResult()
            }}
            onSubscriberLast={(value) => {
              setSubscriberLast(value)
              clearResult()
            }}
            onSubscriberBirth={(value) => {
              setSubscriberBirth(value)
              clearResult()
            }}
          />
          <PrebookingInsurerField
            insurer={insurer}
            payerId={form.payer_id}
            payers={payers}
            optionsState={optionsState}
            busy={Boolean(busy)}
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
          <label className="staff-field">
            <span>Patient's payment choice</span>
            <select
              value={paymentPreference}
              disabled={Boolean(busy)}
              onChange={(event) => {
                setPaymentPreference(event.target.value === 'self_pay' ? 'self_pay' : 'insurance')
                clearResult()
              }}
            >
              <option value="insurance">Use insurance</option>
              <option value="self_pay">Patient requests self-pay</option>
            </select>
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
      <PrebookingOutcome
        result={result}
        plan={plan}
        ecwIntake={ecwIntake}
        ecwStatus={ecwStatus}
        cardRefresh={cardRefresh}
        cardSession={cardSession}
        onCardReceived={onCardReceived}
      />
    </div>
  )
}
