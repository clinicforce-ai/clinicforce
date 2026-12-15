import { useEffect, useState, type FormEvent } from 'react'
import { ArrowLeft } from 'lucide-react'
import { ApiError } from '../../services/api/client'
import StaffPrebookingResult from './StaffPrebookingResult'
import StaffPrebookingPlan from './StaffPrebookingPlan'
import StaffPrebookingOtherDetails from './StaffPrebookingOtherDetails'
import { visitTypeHint } from './prebookingHints'
import PrebookingIssueReport from './PrebookingIssueReport'
import {
  checkPrebookingEstimate,
  discoverPrebookingInsurance,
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
  const [error, setError] = useState('')
  const [form, setForm] = useState<PrebookingDetails>(empty)
  const [reason, setReason] = useState('New patient evaluation')
  const [visitType, setVisitType] = useState<VisitType>('new')
  const [serviceDate, setServiceDate] = useState('')
  const [relationship, setRelationship] = useState<'self' | 'dependent'>('self')
  const [subscriber, setSubscriber] = useState({ given: '', family: '', birth: '' })
  const [plan, setPlan] = useState<PrebookingPlan | null>(null)
  const [selected, setSelected] = useState<Record<string, number>>({})
  const [result, setResult] = useState<PrebookingEstimate | null>(null)
  const today = new Date().toLocaleDateString('en-CA')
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
    setResult(null)
    setError('')
  }
  function changeReason(value: string) {
    setReason(value)
    setPlan(null)
    setSelected({})
    setResult(null)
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
    setResult(null)
  }
  async function check(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    if (!form.birth_date || !form.member_id.trim()) {
      setError('Enter the patient birth date and member ID.')
      return
    }
    if (Boolean(form.given_name.trim()) !== Boolean(form.family_name.trim())) {
      setError('Enter both patient name fields or leave both blank.')
      return
    }
    if (!form.payer_id && (!form.given_name.trim() || !form.family_name.trim())) {
      setError('Select the insurance company or enter the patient first and last name to find it.')
      return
    }
    setBusy(plan ? 'checking' : 'planning')
    setResult(null)
    setError('')
    try {
      const planned = plan || (await planPrebookingServices(reason.trim(), visitType))
      if (!plan) setPlan(planned)
      const included = plan
        ? selected
        : Object.fromEntries(
            planned.groups.flatMap((group) =>
              group.codes
                .filter((candidate) => candidate.selected_by_default)
                .map(({ code }) => [code, 1]),
            ),
          )
      if (!Object.keys(included).length) {
        setError(
          'An office visit estimate could not be prepared. Try again or change the visit type.',
        )
        return
      }
      if (!plan) setSelected(included)
      setBusy('checking')
      let resolved = form
      let resolvedInsurer = insurer.trim()
      let resolvedRelationship = relationship
      let resolvedSubscriber = subscriber
      if (!form.payer_id) {
        let discoveryId: string | null = null
        let discovery = await discoverPrebookingInsurance({
          given_name: form.given_name.trim(),
          family_name: form.family_name.trim(),
          birth_date: form.birth_date,
          member_id: form.member_id.trim(),
          service_date: serviceDate || null,
          network_context_id: contextId || null,
        })
        for (let attempt = 0; discovery.status === 'pending' && attempt < 8; attempt++) {
          discoveryId = discovery.discovery_id || null
          if (!discoveryId) break
          await new Promise((done) => window.setTimeout(done, 1500))
          discovery = await discoverPrebookingInsurance({
            given_name: form.given_name.trim(),
            family_name: form.family_name.trim(),
            birth_date: form.birth_date,
            member_id: form.member_id.trim(),
            service_date: serviceDate || null,
            network_context_id: contextId || null,
            discovery_id: discoveryId,
          })
        }
        if (discovery.status === 'matched' && discovery.payer_id && discovery.member_id) {
          resolved = {
            ...form,
            payer_id: discovery.payer_id,
            payer_eligibility_support: discovery.payer_eligibility_support || null,
            member_id: discovery.member_id,
          }
          resolvedInsurer = discovery.payer_name || discovery.payer_id
          resolvedRelationship = discovery.relationship || 'self'
          resolvedSubscriber = {
            given: discovery.subscriber_given_name || '',
            family: discovery.subscriber_family_name || '',
            birth: discovery.subscriber_birth_date || '',
          }
          setForm(resolved)
          setInsurer(`${resolvedInsurer} (${discovery.payer_id})`)
          setRelationship(resolvedRelationship)
          setSubscriber(resolvedSubscriber)
        } else {
          setError(`${discovery.message} Only a refundable clinic deposit can be estimated.`)
          resolved = { ...form, payer_id: '', payer_eligibility_support: null }
          resolvedInsurer = ''
          resolvedRelationship = 'self'
          resolvedSubscriber = { given: '', family: '', birth: '' }
        }
      }
      if (
        resolvedRelationship === 'dependent' &&
        (!resolvedSubscriber.given || !resolvedSubscriber.family)
      ) {
        setError('Stedi did not return the policyholder name for this dependent.')
        return
      }
      const estimate = await checkPrebookingEstimate({
        ...resolved,
        insurer_text: resolvedInsurer,
        reason: reason.trim(),
        visit_type: visitType,
        service_date: serviceDate || null,
        network_context_id: contextId || null,
        relationship: resolvedRelationship,
        subscriber_given_name: resolvedSubscriber.given,
        subscriber_family_name: resolvedSubscriber.family,
        subscriber_birth_date: resolvedSubscriber.birth || null,
        selected_services: Object.entries(included).map(([code, units]) => ({ code, units })),
      })
      setResult(estimate)
      if (
        !resolved.given_name.trim() &&
        !resolved.family_name.trim() &&
        estimate.coverage.status === 'active_today' &&
        estimate.patient_given_name &&
        estimate.patient_family_name
      ) {
        setForm((current) => ({
          ...current,
          given_name: estimate.patient_given_name,
          family_name: estimate.patient_family_name,
        }))
      }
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
            Enter the patient's birth date and member ID. Select the insurer or enter the patient's
            first and last name so ClinicForce can find it, then estimate the planned visit.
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
            <label htmlFor="prebooking-insurer">Insurance company (optional with full name)</label>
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
                    ? 'No matching insurer found. Enter the patient first and last name to search with Stedi discovery.'
                    : optionsState === 'failed'
                      ? 'Payer search is unavailable. Enter the patient first and last name to search with Stedi discovery.'
                      : 'Select an insurer from this list, or enter both patient names to discover it.'}
            </small>
            {/\b(?:phcs|multiplan)\b/i.test(insurer) && !/\bsbma\b/i.test(insurer) && (
              <small>
                PHCS and MultiPlan name a provider network. Search for the benefits administrator
                printed on the card, such as SBMA.
              </small>
            )}
          </div>
          <label className="staff-field">
            <span>
              Patient's first name{!form.payer_id || relationship === 'dependent' ? ' *' : ''}
            </span>
            <input
              value={form.given_name}
              required={
                !form.payer_id || relationship === 'dependent' || Boolean(form.family_name.trim())
              }
              maxLength={100}
              disabled={Boolean(busy)}
              onChange={(event) => change('given_name', event.target.value)}
            />
          </label>
          <label className="staff-field">
            <span>
              Patient's last name{!form.payer_id || relationship === 'dependent' ? ' *' : ''}
            </span>
            <input
              value={form.family_name}
              required={
                !form.payer_id || relationship === 'dependent' || Boolean(form.given_name.trim())
              }
              maxLength={100}
              disabled={Boolean(busy)}
              onChange={(event) => change('family_name', event.target.value)}
            />
            <small>Use the name on the insurance card when available.</small>
          </label>
          <label className="staff-field">
            <span>Office visit type</span>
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
          <span>Reason for visit *</span>
          <textarea
            value={reason}
            required
            rows={2}
            maxLength={800}
            disabled={Boolean(busy)}
            onChange={(event) => changeReason(event.target.value)}
            placeholder="Example: Headache consultation, or hand numbness with EMG planned"
          />
        </label>
        {contexts.length > 1 && (
          <label className="staff-field">
            <span>Clinic provider and office (optional)</span>
            <select
              value={contextId}
              disabled={Boolean(busy)}
              onChange={(event) => {
                setContextId(event.target.value)
                setResult(null)
                setError('')
              }}
            >
              <option value="">Choose the provider and office for this visit</option>
              {contexts.map((context) => (
                <option key={context.id} value={context.id}>
                  {context.label}
                </option>
              ))}
            </select>
            <small>
              Benefits can differ by provider. Use the office where the visit would occur.
            </small>
          </label>
        )}
        <StaffPrebookingOtherDetails
          relationship={relationship}
          subscriber={subscriber}
          serviceDate={serviceDate}
          busy={Boolean(busy)}
          today={today}
          onRelationshipChange={(value) => {
            setRelationship(value)
            setResult(null)
          }}
          onSubscriberChange={(key, value) => {
            setSubscriber((current) => ({ ...current, [key]: value }))
            setResult(null)
          }}
          onServiceDateChange={(value) => {
            setServiceDate(value)
            setResult(null)
          }}
        />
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
              setResult(null)
            }}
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
          The estimate uses the selected office visit and any added services. ClinicForce does not
          save this check or create a patient record.
        </p>
      </form>
      {result && plan && <StaffPrebookingResult result={result} plan={plan} />}
    </div>
  )
}
